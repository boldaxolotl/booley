"""Reuse the OpenROAD stage of physical synthesis when none of its inputs changed.

Yosys runs, or is reused (see ``yosys_reuse``). Then the **OpenROAD reuse key**
(SHA-256 over every input that can change OpenROAD's result) is compared with
the Target's **reuse slot**, the last run whose OpenROAD stage completed; on a
match its outputs are reused.

Input closure. An input not proven irrelevant is keyed; one that cannot be
keyed soundly declines reuse (``collect_openroad_inputs`` returns ``None``).
Keyed, in order:

1. ``netlist``: ``sta_<top>.v`` raw bytes, never normalized.
2. ``script``: ``run_openroad.tcl``.
3. ``invocation``: the OpenROAD command, without the thread option.
4. ``tech_lef``, ``stdcell_lef``, ``wire_rc``, ``liberty`` contents. A relative
   path declines (OpenROAD resolves it in the build dir); so does a liberty
   with ``include_file`` (it reads an unkeyed file).
5. ``sdc[i]``: the SDC copies configure stages in the build dir; OpenROAD reads
   those, so a Project SDC edit during the run cannot reach it. Only SDCs
   accepted by ``sdc_grammar.tcl_decline_reason`` are copied (and keyed);
   an SDC left in place declines, as does a wire-RC outside the grammar. For keyed files
   outside Booley's build dir (e.g. a writable ``PRJ_LIB_DIR``) ``pre ==
   post`` is the only guard against an edit made and undone during one run.
6. ``openroad_identity``: resolved path, ``-version``, SHA-256 of the binary and
   of each library ``ldd`` resolves; a non-ELF ``openroad`` declines.
   ``dlopen``ed code (Tcl packages, Qt plugins) installed with dpkg is covered by
   the inventory in record 7; code added to the image by other means is not keyed.
7. ``image_identity``: the image's ``BOOLEY_*`` build values and dpkg inventory;
   outside a Sandbox, or when the payload fingerprint or version is empty or
   ``unknown``, reuse declines.
8. ``booley_version``: version, revision, payload fingerprint.
9. ``cpu_identity``: first CPU's vendor, model, flags (shared checkouts).
10. ``environment``: names OpenROAD, Tcl, the loader, libc, Qt, Kokkos or
    OpenMP read. ``PYTHON*`` is keyed although the shipped build is
    ``-Python``. A set ``LD_PRELOAD``/``LD_AUDIT`` declines (unhashed code).

11. ``frontend``: what read the RTL. Two frontends can write the same netlist,
    but a result is never reused across them.

Records 6-9 identify the stage's tool and are computed once per run
(:func:`sandbox_identity`); 1-5 and 10 are re-read after OpenROAD so a change
during the run stores nothing. Record 11 comes from the spec.

Not keyed: thread count (spike #2467: same output at 1-16 threads, no seed;
the Flow inserts it into the command it runs, so neither the keyed invocation
nor the keyed environment holds it);
the absolute build dir (all script paths are cwd-relative); Yosys inputs (in
the netlist); ``HOME`` (init file only, skipped by ``-no_init``); and the
executor's ``TMPDIR``/``TMP``/``TEMP``, ``PYTHONPYCACHEPREFIX``,
``PYTEST_ADDOPTS`` and execution id, none of which OpenROAD reads.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from booley.core.atomic_files import atomic_write_json
from booley.core.directories import make_directories
from booley.core.file_hash import file_sha256
from booley.flows.synth.backends import pipeline
from booley.flows.synth.backends.openroad import sdc_grammar
from booley.flows.synth.backends.openroad import timing as openroad_timing
from booley.runtime.build_metadata import current_build_metadata

logger = logging.getLogger(__name__)

_SUBPROCESS_TIMEOUT_S = 10
_SLOT_SCHEMA = 1
_MANIFEST = "slot.json"

# fmt: off
_ENV_EXACT = frozenset({
    "PATH", "PRJ_LIB_DIR", "LANG", "LANGUAGE", "GLIBC_TUNABLES", "REPORTS_DIR",
    "BUILD_WORKSPACE_DIRECTORY", "ENABLE_GPU", "ENABLE_EXTRA_DPL",
})
_ENV_PREFIXES = (
    "LD_", "LC_", "TCL", "TK_", "RSZ_", "GPL_", "KOKKOS_", "OMP_", "QT_", "OPENROAD", "OR_",
    "PYTHON",
)
_IMAGE_ENV = (
    "BOOLEY_PAYLOAD_FINGERPRINT", "BOOLEY_SOURCE_REVISION", "BOOLEY_VERSION",
    "BOOLEY_SANDBOX_FLAVOR",
)
# fmt: on
_DPKG_STATUS = Path("/var/lib/dpkg/status")


@dataclass(frozen=True)
class OpenRoadInputs:
    """Every input that can change OpenROAD's result, in key order."""

    files: tuple[tuple[str, Path], ...]
    texts: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Producer:
    """The run whose stage outputs a slot holds."""

    run_id: str
    started_at: str  # UTC RFC 3339 with Z


@dataclass(frozen=True)
class SlotEntry:
    """A published slot: its producer and the generation directory holding its files."""

    producer: Producer
    generation: Path
    files: tuple[str, ...]


def openroad_reuse_key(inputs: OpenRoadInputs | None) -> str | None:
    """SHA-256 over a length-delimited encoding of *inputs*; ``None`` when unprovable."""
    if inputs is None:
        return None
    digest = hashlib.sha256()

    def record(role: str, value: bytes) -> None:
        name = role.encode()
        digest.update(len(name).to_bytes(8, "big") + name)
        digest.update(len(value).to_bytes(8, "big") + value)

    try:
        for role, path in inputs.files:
            record(role, path.read_bytes())
    except OSError:
        return None
    for role, text in inputs.texts:
        record(role, text.encode())
    return digest.hexdigest()


def collect_openroad_inputs(
    plan: pipeline.SynthPlan, identity: tuple[tuple[str, str], ...] | None
) -> OpenRoadInputs | None:
    """Gather the closure for one configured physical plan; ``None`` declines reuse.

    *identity* is :func:`sandbox_identity`, computed once per run.
    """
    if identity is None:
        return None
    spec = plan.spec
    pdk = openroad_timing.openroad_pdk_paths()
    pdk_files = (
        ("tech_lef", pdk.tech_lef),
        ("stdcell_lef", pdk.stdcell_lef),
        ("wire_rc", pdk.layer_rc),
        ("liberty", spec.liberty),
    )
    sdc_files = tuple((f"sdc[{i}]", path) for i, path in enumerate(spec.timing.sdc))
    environment = environment_record(_ENV_EXACT, _ENV_PREFIXES)
    # Only an SDC configure copied (grammar-accepted then) is read from a private copy.
    staged = plan.build_dir / "sdc"
    reason = _decline_reason(pdk_files, sdc_files) or next(
        (f"{role} {path} was not staged" for role, path in sdc_files if path.parent != staged),
        None,
    )
    if reason is not None or environment is None:
        reason = reason or "a preload library is set, or PATH has a relative entry"
        logger.info("OpenROAD reuse declined: %s", reason)
        return None
    files = (
        ("netlist", plan.build_dir / f"sta_{spec.design_name}.v"),
        ("script", plan.build_dir / "run_openroad.tcl"),
        *pdk_files,
        *sdc_files,
    )
    texts = (
        ("invocation", "\0".join(pipeline.OPENROAD_ARGV)),
        *identity,
        ("environment", environment),
        ("frontend", spec.frontend),
    )
    return OpenRoadInputs(files=files, texts=texts)


def _decline_reason(
    pdk_files: tuple[tuple[str, Path], ...], sdc_files: tuple[tuple[str, Path], ...]
) -> str | None:
    """Why a file input cannot be keyed soundly, or ``None``."""
    for role, path in pdk_files + sdc_files:
        if not path.is_absolute():
            # OpenROAD resolves it in the build dir, Booley in its own cwd.
            return f"{role} path {path} is relative"
    wire_rc = next(path for role, path in pdk_files if role == "wire_rc")
    liberty = next(path for role, path in pdk_files if role == "liberty")
    return _tcl_files_decline_reason((("wire_rc", wire_rc), *sdc_files)) or (
        liberty_decline_reason(liberty)
    )


def sandbox_identity(tool: str, version_flag: str) -> tuple[tuple[str, str], ...] | None:
    """Records 6-9: *tool*'s build, Sandbox image, Booley build, CPU; ``None`` declines.

    *tool* is a binary name on ``PATH`` or a path; *version_flag* makes it print
    its version. The first record's role is ``<tool name>_identity``.
    """
    image = _image_identity()
    identity = tool_identity(tool, version_flag) if image is not None else None
    if image is None or identity is None:
        return None
    build = current_build_metadata()
    return (
        (f"{Path(tool).name}_identity", identity),
        ("image_identity", image),
        ("booley_version", f"{build.version}\n{build.revision}\n{build.payload_fingerprint}"),
        ("cpu_identity", _cpu_identity()),
    )


def _tcl_files_decline_reason(files: tuple[tuple[str, Path], ...]) -> str | None:
    for role, path in files:
        try:
            reason = sdc_grammar.tcl_decline_reason(path.read_bytes())
        except OSError as exc:
            return f"{role} {path} is unreadable: {exc}"
        if reason is not None:
            return f"{role} {path} {reason}"
    return None


def liberty_decline_reason(liberty: Path) -> str | None:
    try:
        content = liberty.read_bytes()
    except OSError as exc:
        return f"liberty {liberty} is unreadable: {exc}"
    # A gzip liberty (read transparently) would hide include_file from this check.
    if content.startswith(b"\x1f\x8b") or b"include_file" in content:
        return f"liberty {liberty} is compressed or uses include_file"
    return None


def environment_record(exact: frozenset[str], prefixes: tuple[str, ...]) -> str | None:
    """Sorted ``NAME=value`` lines of the environment names in *exact* or starting with *prefixes*.

    ``None`` declines.

    Preloaded libraries name code the key would not hash.
    """
    preload = Path("/etc/ld.so.preload")
    if os.environ.get("LD_PRELOAD") or os.environ.get("LD_AUDIT") or preload.exists():
        return None
    # A relative (or empty) PATH entry resolves from Booley's cwd, not the build dir.
    if any(
        not Path(entry).is_absolute() for entry in os.environ.get("PATH", "").split(os.pathsep)
    ):
        return None
    names = sorted(name for name in os.environ if name in exact or name.startswith(prefixes))
    return "\n".join(f"{name}={os.environ[name]}" for name in names)


def tool_identity(tool: str, *version_args: str) -> str | None:
    """Resolved binary, the output of ``tool *version_args`` and digests of it and its libraries."""
    found = shutil.which(tool)
    if found is None:
        logger.info("Reuse declined: %s is not on PATH", tool)
        return None
    binary = Path(found).resolve()
    try:
        if binary.read_bytes()[:4] != b"\x7fELF":
            logger.info("Reuse declined: %s is not an ELF binary", binary)
            return None
        version = _run([found, *version_args])
        libraries = _ldd_paths(_run(["ldd", str(binary)]))
        lines = [str(binary), version, file_sha256(binary)]
        lines += [f"{path} {file_sha256(path)}" for path in libraries]
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("Reuse declined: cannot identify %s: %s", tool, exc)
        return None
    return "\n".join(lines)


def _run(argv: list[str]) -> str:
    return subprocess.run(
        argv, capture_output=True, text=True, check=True, timeout=_SUBPROCESS_TIMEOUT_S
    ).stdout


def _ldd_paths(output: str) -> list[Path]:
    """Resolved library paths from ``ldd`` output; raises on an unresolved library."""
    paths: list[Path] = []
    for line in output.splitlines():
        mapped = "=>" in line
        target = line.split("=>", 1)[-1].strip()
        if mapped and not target.startswith("/"):
            # "not found", or a relative LD_LIBRARY_PATH entry ldd resolved from its cwd.
            raise OSError(f"library not resolved to an absolute path: {line.strip()}")
        if target.startswith("/"):  # the vdso has no file
            paths.append(Path(target.split(" (", 1)[0]).resolve())
    return paths


def _image_identity() -> str | None:
    """Sandbox image build values plus the package inventory.

    ``None`` outside a Sandbox or when its payload fingerprint or version is unknown.
    """
    identifying = (
        os.environ.get(name, "") for name in ("BOOLEY_PAYLOAD_FINGERPRINT", "BOOLEY_VERSION")
    )
    if os.environ.get("BOOLEY_CONTAINER") != "1" or any(v in {"", "unknown"} for v in identifying):
        logger.info("Reuse declined: no identifiable Sandbox image")
        return None
    status = _DPKG_STATUS
    packages = file_sha256(status) if status.is_file() else "absent"
    values = [f"{name}={os.environ.get(name, '')}" for name in _IMAGE_ENV]
    return "\n".join([*values, f"dpkg={packages}"])


def _cpu_identity() -> str:
    try:
        text = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "absent"
    first = text.split("\n\n", 1)[0]
    keep = ("vendor_id", "model name", "flags")
    return "\n".join(line for line in first.splitlines() if line.split(":", 1)[0].strip() in keep)


def openroad_outputs(build_dir: Path, design: str) -> list[str]:
    """The *build_dir*-relative files OpenROAD's slot stores, in stored order."""
    reports = sorted(p for p in (build_dir / "reports").rglob("*") if p.is_file())
    return [
        "openroad.log",
        f"openroad_{design}.v",
        *(p.relative_to(build_dir).as_posix() for p in reports),
    ]


class ReuseSlot:
    """One Target's stored outputs of one stage in one checkout.

    Callers hold the Target's work-root lease. ``slot.json`` is published
    atomically after its generation directory is complete, so a crash leaves
    the previous manifest or none, never one naming half-written files.
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    def lookup(self, key: str) -> SlotEntry | None:
        """The published entry when it was stored under *key*, else ``None``."""
        try:
            manifest = json.loads((self.root / _MANIFEST).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(manifest, dict) or manifest.get("schema") != _SLOT_SCHEMA:
            return None
        if manifest.get("key") != key:
            return None
        return SlotEntry(
            producer=Producer(**manifest["producer"]),
            generation=self.root / manifest["generation"],
            files=tuple(manifest["files"]),
        )

    def restore(self, entry: SlotEntry, build_dir: Path) -> bool:
        """Copy *entry*'s outputs into *build_dir* as new files; ``False`` leaves none."""
        copied: list[Path] = []
        try:
            for name in entry.files:
                destination = build_dir / name
                make_directories(destination.parent)
                # copyfile, not copy2: new mtimes keep the stale-artifact guard unchanged.
                shutil.copyfile(entry.generation / name, destination)
                copied.append(destination)
        except OSError as exc:
            logger.info("Reuse slot %s unusable: %s", self.root, exc)
            for path in copied:
                path.unlink(missing_ok=True)
            return False
        return True

    def store(self, key: str, build_dir: Path, names: Sequence[str], producer: Producer) -> None:
        """Publish this run's outputs, the *build_dir*-relative *names*, under *key*."""
        generation = f"gen-{uuid.uuid4().hex}"
        for name in names:
            destination = self.root / generation / name
            make_directories(destination.parent)
            shutil.copyfile(build_dir / name, destination)
            with destination.open("rb") as stream:
                os.fsync(stream.fileno())
        atomic_write_json(
            self.root / _MANIFEST,
            {
                "schema": _SLOT_SCHEMA,
                "key": key,
                "producer": {"run_id": producer.run_id, "started_at": producer.started_at},
                "generation": generation,
                "files": list(names),
            },
        )
        self._remove_generations(keep=generation)

    def invalidate(self) -> None:
        """Remove the slot so an unfinished stage run can never leave one that hits."""
        (self.root / _MANIFEST).unlink(missing_ok=True)
        self._remove_generations(keep=None)

    def _remove_generations(self, keep: str | None) -> None:
        if not self.root.is_dir():
            return
        for child in self.root.glob("gen-*"):
            if child.name != keep:
                shutil.rmtree(child, ignore_errors=True)
