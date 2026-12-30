"""Reuse the Yosys stage of synthesis (sv2v frontend) when none of its inputs changed.

Behind the ``synth-yosys-reuse`` Feature Flag. The **Yosys reuse key** is the
:func:`~booley.flows.synth.openroad_reuse.openroad_reuse_key` encoding over the
inputs below; it is compared with the Target's ``yosys_reuse`` slot, the last
run whose Yosys stage and structure check completed. On a match the stage
outputs are restored and neither ``synth.ys`` nor ``structure.ys`` runs.

Input closure. An input not proven irrelevant is keyed; one that cannot be keyed
soundly declines reuse (:func:`collect_yosys_inputs` returns ``None``). Keyed,
in order:

1. ``sv2v_output`` (``sv2v_converted.v``): the only RTL Yosys reads.
2. ``script`` (``synth.ys``) and ``structure_script`` (``structure.ys``): the
   recipe, the top, the parameters and the paths.
3. ``tristate_map`` (``tristate_map.v``), when present; the scripts already say
   whether they map with it.
4. ``liberty`` contents: an absolute path only, and none that reads another file.
5. ``invocation``: both Yosys commands.
6. ``yosys_identity``, ``image_identity``, ``booley_version``, ``cpu_identity``
   (:func:`yosys_identity`), plus ``yosys-abc_identity`` (Yosys runs the
   ``yosys-abc`` beside it) and ``yosys_share`` (``techmap.v`` and the cell
   libraries, installed from source, so the dpkg inventory does not cover them).
7. ``environment``: ``PATH``, ``HOME``, ``LANG``, ``LANGUAGE``,
   ``GLIBC_TUNABLES`` and the prefixes ``LD_``, ``LC_``, ``TCL``, ``YOSYS``,
   ``ABC``, ``OMP_`` (the image installs libgomp) and ``PYTHON``. A set
   ``LD_PRELOAD``/``LD_AUDIT`` declines (unhashed code).

Declined: another frontend (it reads the sources in place), an expert
``abc_script`` (ABC commands can read files the key does not cover) and an
``sv2v_converted.v`` with ``$readmem`` (a memory file Yosys would read). sv2v
expands includes before it writes its output, so no ``include`` scan is needed.

``hierarchy -libdir ./`` makes Yosys probe ``./<module>.v``, ``.sv`` and ``.il``
for a module the design leaves undefined, so every HDL file at the top of the
build dir is a possible input. It is closed without a scan: before Yosys runs,
the Flow deletes every HDL file it or Yosys writes there by name
(``_clear_stage_artifacts``) and only Booley writes into the build dir; a new
HDL output must join that list. When ``synth.ys``
runs, the only HDL files there are ``sv2v_converted.v`` and ``tristate_map.v``,
both keyed. When ``structure.ys`` runs, Yosys's own ``synth_<top>.v``,
``sta_<top>.v`` and ``effective_params_<top>.il`` also exist, and derive from
keyed inputs.

Not keyed: ``TMPDIR`` (a fresh random directory per run; ABC uses it for scratch
files only); the absolute build dir (script paths are cwd-relative and a slot
belongs to one Target in one checkout); the synthesis mode (it is not in the
scripts, so a logical run fills the slot a physical run reuses); the thread
count (the Flow passes none to Yosys, and varying it changes no output).

ABC reads files that no script names, relative to its working directory (the
build dir) or ``$HOME``: ``<library>.skip`` (``yosys-abc -s`` reads it and a
present one changes the netlist) and ``abc.rc``/``.abc.rc`` (read by the
``yosys-abc -c read_lib`` that fills the scl cache). Any of them declines reuse
(:func:`_abc_file_reason`); only Booley writes the build dir, so a hit there
is rare, but ``$HOME`` is the user's.

Record 6 is computed once per run; the other records are re-read after Yosys
so a change that outlasts the run stores nothing (one made and undone within
the run is not seen, as for OpenROAD).
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

from booley.core.file_hash import file_sha256
from booley.flows import yosys_frontend
from booley.flows.synth import openroad_reuse
from booley.flows.synth.backends import pipeline
from booley.flows.synth.backends.yosys import core as syn_core
from booley.flows.synth.backends.yosys import structure, tristate

logger = logging.getLogger(__name__)

FLAG = "synth-yosys-reuse"

# fmt: off
_ENV_EXACT = frozenset({"PATH", "HOME", "LANG", "LANGUAGE", "GLIBC_TUNABLES"})
_ENV_PREFIXES = ("LD_", "LC_", "TCL", "YOSYS", "ABC", "OMP_", "PYTHON")
# fmt: on


def yosys_identity() -> tuple[tuple[str, str], ...] | None:
    """Yosys, ``yosys-abc`` and Yosys's share directory, then the Sandbox; ``None`` declines."""
    identity = openroad_reuse.sandbox_identity("yosys", "-V")
    found = shutil.which("yosys")
    if identity is None or found is None:
        return None
    binary_dir = Path(found).resolve().parent
    # ``-s`` keeps a user ``.abc.rc`` out of this probe; Yosys's ``read_lib`` call reads
    # startup files, which ``_abc_file_reason`` declines on.
    abc = openroad_reuse.tool_identity(str(binary_dir / "yosys-abc"), "-s", "-c", "quit")
    share = _share_record(binary_dir)
    if abc is None or share is None:
        return None
    return (*identity, ("yosys-abc_identity", abc), ("yosys_share", share))


def _share_record(binary_dir: Path) -> str | None:
    """Sorted ``relative path sha256`` lines of Yosys's share directory.

    Chosen as Yosys does: ``<bindir>/share/``, then ``<bindir>/../share/yosys/``.
    """
    share = next(
        (d for d in (binary_dir / "share", binary_dir.parent / "share" / "yosys") if d.is_dir()),
        None,
    )
    if share is None:
        logger.info("Yosys reuse declined: no share directory beside %s", binary_dir)
        return None
    try:
        if any(path.is_symlink() and path.is_dir() for path in share.rglob("*")):
            logger.info("Yosys reuse declined: %s holds a linked directory", share)
            return None  # rglob does not descend into it
        return "\n".join(
            sorted(
                f"{path.relative_to(share).as_posix()} {file_sha256(path)}"
                for path in share.rglob("*")
                if not path.is_dir()  # a dangling link is read, and raises
            )
        )
    except OSError as exc:
        logger.info("Yosys reuse declined: cannot hash %s: %s", share, exc)
        return None


def identity_of(inputs: openroad_reuse.OpenRoadInputs) -> tuple[tuple[str, str], ...]:
    """The records :func:`yosys_identity` contributed to *inputs*."""
    return inputs.texts[1:-1]


def collect_yosys_inputs(
    plan: pipeline.SynthPlan, identity: tuple[tuple[str, str], ...] | None = None
) -> openroad_reuse.OpenRoadInputs | None:
    """Gather the closure for one configured plan; ``None`` declines reuse.

    The cheap declines run first, so a run that declines never hashes the
    binaries and the share tree. *identity* is a :func:`yosys_identity` already
    computed for this run.
    """
    spec = plan.spec
    sv2v_output = plan.build_dir / yosys_frontend.SV2V_OUTPUT_NAME
    reason = _decline_reason(plan, sv2v_output)
    environment = openroad_reuse.environment_record(_ENV_EXACT, _ENV_PREFIXES)
    if reason is None and environment is None:
        reason = "a preload library is set, or PATH has a relative entry"
    if reason is not None:
        logger.info("Yosys reuse declined: %s", reason)
        return None
    identity = identity or yosys_identity()
    if identity is None or environment is None:
        return None
    tristate_map = plan.build_dir / tristate.TRISTATE_MAP_NAME
    files = (
        ("sv2v_output", sv2v_output),
        ("script", plan.build_dir / "synth.ys"),
        ("structure_script", plan.build_dir / structure.STRUCTURE_SCRIPT),
        *((("tristate_map", tristate_map),) if tristate_map.is_file() else ()),
        ("liberty", spec.liberty),
    )
    invocation = "\0".join(pipeline.YOSYS_ARGV) + "\n" + "\0".join(structure.STRUCTURE_ARGV)
    texts = (("invocation", invocation), *identity, ("environment", environment))
    return openroad_reuse.OpenRoadInputs(files=files, texts=texts)


def _decline_reason(plan: pipeline.SynthPlan, sv2v_output: Path) -> str | None:
    """Why Yosys's inputs cannot be keyed soundly, or ``None``."""
    spec = plan.spec
    if spec.frontend != "sv2v":
        return f"the {spec.frontend} frontend reads the sources in place"
    if not spec.liberty.is_absolute():
        return f"liberty path {spec.liberty} is relative"
    if spec.abc_script is not None:
        return "an expert abc_script can read files the key does not cover"
    try:
        readmem = b"$readmem" in sv2v_output.read_bytes()
    except OSError as exc:
        return f"{sv2v_output} is unreadable: {exc}"
    if readmem:
        return "the design reads a memory initialization file"
    return _abc_file_reason(plan.build_dir) or openroad_reuse.liberty_decline_reason(spec.liberty)


def _abc_file_reason(build_dir: Path) -> str | None:
    """Why a file ABC reads on its own exists, or ``None``."""
    home = os.environ.get("HOME")
    if home is not None and (not Path(home).is_absolute() or ":" in home):
        # ABC searches "<HOME>/.abc.rc" as a ``:``-separated path list, from the
        # build dir when an entry is relative, and from ``/`` when HOME is empty.
        return f"HOME {home!r} is empty, relative or a path list, so ABC may look outside the key"
    candidates = [*build_dir.glob("*.skip")]
    for folder in (build_dir, *((Path(home),) if home else ())):
        candidates += [folder / ".abc.rc", folder / "abc.rc"]
    present = next((path for path in candidates if path.exists()), None)
    return None if present is None else f"{present} is a file ABC reads implicitly"


def yosys_outputs(build_dir: Path, design: str) -> list[str]:
    """The *build_dir*-relative files Yosys's slot stores, in stored order.

    Every required output and the structure report, then each optional file the
    run left. A stage that completed wrote the first group; storing a missing
    one raises ``OSError``, which the caller logs.
    """
    required = [name for name, _ in pipeline.required_outputs(design, "yosys")]
    optional = [
        f"sta_{design}.v",
        f"log_abc_{design}.txt",
        syn_core.effective_params_filename(design),
        tristate.tristate_ports_filename(design),
        structure.STRUCTURE_LOG,
    ]
    present = [name for name in optional if (build_dir / name).is_file()]
    return [*required, structure.structure_report_name(design), *present]
