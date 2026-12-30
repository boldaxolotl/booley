"""Resolve a Target through ``fusesoc run --setup``.

Resolution goes through the FuseSoC program — the ``depends`` graph, fileset
expansion, and parameter typing are FuseSoC's job, driven through the FuseSoC
program and **never** the Python API. FuseSoC *generates* the EDAM; Booley only
**reads** the resolved ``.eda.yml`` it leaves behind (superseding Booley-built
EDAM) and partitions files RTL-vs-TB by the surviving ``tags: [tb]`` marker.

The organizing line: **list names from data you trust; resolve through the
FuseSoC program.** This module writes no EDAM-generation code —
``fusesoc run --setup`` already runs Edalize's ``configure()``, leaving a
ready-to-``make`` build dir next to the ``.eda.yml``.
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from fusesoc.core import Core as FuseSocCore
from fusesoc.vlnv import Vlnv

from booley.core.atomic_files import Durability, atomic_write_text
from booley.core.booley_dir import BooleyPaths
from booley.core.boundary import as_dict
from booley.fusesoc import core_discovery, core_schema, target_sources
from booley.fusesoc.launcher import (
    OptionPatch,
    ignored_dirs_document,
    launcher_command,
    launcher_options,
)
from booley.targets.domain import (
    ForeignTargetHandleError,
    FuseSocError,
    StaleTargetCatalogError,
    TargetHandle,
    TargetRef,
    TargetResolutionError,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Resolved EDAM — read FuseSoC's output, never generate it
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolvedFile:
    """One file entry from a resolved EDAM (``.eda.yml``)."""

    name: str
    """Path as FuseSoC emits it — relative or absolute when outside the build root."""

    file_type: str
    """The CAPI2 ``file_type`` (e.g. ``systemVerilogSource``)."""

    tags: tuple[str, ...] = ()
    """CAPI2 fileset tags that survive into the EDAM."""

    core: str | None = None
    """The VLNV of the core that contributed the file, if recorded."""

    is_include: bool = False
    """CAPI2 ``is_include_file`` — a header reached via ``include``, not a
    compiled source. Synthesis feeds these as include *directories*, not as
    sources to elaborate (asic_synthesize slice)."""

    @property
    def is_tb(self) -> bool:
        """True when tagged ``tb`` — the RTL/TB partition Source Isolation needs."""
        return "tb" in self.tags

    @property
    def is_hdl(self) -> bool:
        """True for (System)Verilog sources — what an HDL frontend can parse.

        Dependency cores contribute non-HDL EDAM entries too (``user`` data
        files like ``.vmem`` images or a ``copyto`` Python script); those
        matter for fingerprinting but must never be fed to sv2v/yosys.
        """
        return self.file_type.startswith(("verilogSource", "systemVerilogSource"))

    def absolute(self, build_root: Path | str) -> Path:
        """Resolve :attr:`name` against *build_root* into an absolute path."""
        return (Path(build_root) / self.name).resolve()


@dataclass(frozen=True)
class ResolvedTarget:
    """A fully resolved Target: FuseSoC's EDAM plus the build dir it generated."""

    name: str
    """The Target name that was resolved."""

    vlnv: str
    """The core VLNV that was resolved."""

    toplevel: str
    """The resolved top module (a sim Target's TB top)."""

    eda_tool: str | None
    """The EDA tool from ``flow_options.tool`` — drives criterion-family
    eligibility."""

    files: tuple[ResolvedFile, ...]
    """Every resolved source file, in EDAM order (packages already first)."""

    parameters: Mapping[str, Any]
    """The resolved ``parameters`` block (typed by FuseSoC)."""

    build_root: Path
    """The generated build dir holding ``Makefile`` / ``.vc`` / ``.eda.yml``;
    ``make -C build_root`` runs the flow."""

    edam_path: Path = field(repr=False)
    """Absolute path to the resolved ``.eda.yml`` that was parsed."""

    configured_eda_tool: str | None = None
    """The EDA tool FuseSoC configured in the generated EDAM.

    Modern ``flow_options.tool`` is authoritative. Legacy EDAMs identify the
    configured tool through their sole ``tool_options`` key.
    """

    flow_options: Mapping[str, Any] = field(default_factory=dict)
    """The resolved Target's ``flow_options`` block.

    Build-recipe inputs belong to the Target, so Booley Flows consume this resolved
    mapping instead of duplicating those settings in ``booley.toml``.
    """

    cocotb_module: str | None = None
    """The cocotb Python test module from ``flow_options.cocotb_module``.
    Non-``None`` marks a **Cocotb Target**: the sim run-half becomes
    cocotb-aware (env glue + ``results.xml`` verdicts) and Simulation Sentinels
    are bypassed. Read from the *resolved* EDAM — the run-time authority (the
    cheap ``.core`` read backs validation only)."""

    @property
    def rtl_files(self) -> tuple[ResolvedFile, ...]:
        """Files not tagged ``tb`` — the design under test."""
        return tuple(f for f in self.files if not f.is_tb)

    @property
    def tb_files(self) -> tuple[ResolvedFile, ...]:
        """Files tagged ``tb`` — testbench sources."""
        return tuple(f for f in self.files if f.is_tb)

    @property
    def rtl_source_files(self) -> tuple[ResolvedFile, ...]:
        """Non-TB compiled sources — excludes ``include`` headers.

        Synthesis elaborates these (fed to sv2v/yosys as source files); the
        headers they ``include`` are surfaced separately via
        :attr:`rtl_include_dirs`.
        """
        return tuple(f for f in self.rtl_files if not f.is_include)

    @property
    def rtl_hdl_source_files(self) -> tuple[ResolvedFile, ...]:
        """:attr:`rtl_source_files` narrowed to (System)Verilog sources.

        The slice HDL frontends consume: dependency cores can contribute
        ``user``-typed EDAM entries (data ``.vmem`` images, ``copyto``
        scripts) that belong in fingerprints but crash sv2v/yosys if fed as
        sources (ibex: a dependency's ``check_tool_requirements.py``).
        """
        return tuple(f for f in self.rtl_source_files if f.is_hdl)

    @property
    def sdc_files(self) -> tuple[ResolvedFile, ...]:
        """Non-TB files tagged ``file_type: SDC`` — per-target STA constraints.

        A Target carries its ASIC timing intent (clock period, I/O delays,
        false/multicycle paths) as an SDC fileset. ``asic_synthesize`` puts
        these in the synthesis spec's timing SDC. TB-tagged SDCs are excluded —
        the same RTL/TB partition Source Isolation uses.
        """
        return tuple(f for f in self.rtl_files if f.file_type == "SDC")

    @property
    def xdc_files(self) -> tuple[ResolvedFile, ...]:
        """Non-TB files tagged ``file_type: xdc`` — per-target FPGA constraints.

        The Xilinx-dialect twin of :attr:`sdc_files`. An XDC carries pin
        placement *and* ``create_clock``/false-paths — a design constraint, not
        a board knob — so it travels with the Target as a fileset, the sole
        source of FPGA constraints. ``fpga_impl`` feeds these into
        the vivado EDAM (Edalize recognizes ``file_type: xdc`` natively). Matched
        case-insensitively: a ``.core`` may tag it ``xdc`` (Edalize convention)
        or ``XDC``; either resolves. TB-tagged files are excluded, mirroring
        :attr:`sdc_files`.
        """
        return tuple(f for f in self.rtl_files if f.file_type.lower() == "xdc")

    @property
    def user_files(self) -> tuple[ResolvedFile, ...]:
        """Files with ``file_type: user`` (e.g. Cocotb scripts and runtime data)."""
        return tuple(f for f in self.files if f.file_type.lower() == "user")

    @property
    def rtl_include_dirs(self) -> tuple[Path, ...]:
        """Directories holding non-TB ``include`` headers, de-duplicated.

        Order follows EDAM file order (first occurrence wins). Each is absolute
        and resolved against :attr:`build_root`; generated commands later make
        the path relative to the Sandbox workspace where needed.
        """
        dirs: list[Path] = []
        for f in self.rtl_files:
            if not f.is_include:
                continue
            parent = f.absolute(self.build_root).parent
            if parent not in dirs:
                dirs.append(parent)
        return tuple(dirs)


def _configured_eda_tool(edam: Mapping[str, Any], flow_options: Mapping[str, Any]) -> str | None:
    """Extract FuseSoC's configured backend using CAPI2 API precedence."""
    eda_tool = flow_options.get("tool")
    if "tool" in flow_options:
        return str(eda_tool) if eda_tool is not None else None
    tool_options = as_dict(edam.get("tool_options"), default={})
    if tool_options is not None and len(tool_options) == 1:
        return str(next(iter(tool_options)))
    return None


def parse_edam(edam_path: Path | str, *, target: str, vlnv: str) -> ResolvedTarget:
    """Parse EDAM design data; the caller supplies its Booley Target identity."""
    path = Path(edam_path)
    try:
        with path.open("r", encoding="utf-8") as f:
            edam = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as exc:
        raise TargetResolutionError(f"could not read EDAM {path}: {exc}") from exc
    if not isinstance(edam, Mapping):
        raise TargetResolutionError(f"EDAM {path} is not a YAML mapping")

    files: list[ResolvedFile] = []
    for entry in edam.get("files") or []:
        if not isinstance(entry, Mapping) or not entry.get("name"):
            continue
        raw_tags = entry.get("tags") or ()
        tags = tuple(raw_tags) if isinstance(raw_tags, (list, tuple)) else ()
        files.append(
            ResolvedFile(
                name=str(entry["name"]),
                file_type=str(entry.get("file_type", "user")),
                tags=tags,
                core=entry.get("core"),
                is_include=bool(entry.get("is_include_file")),
            )
        )

    flow_options = edam.get("flow_options") or {}
    if not isinstance(flow_options, Mapping):
        flow_options = {}
    eda_tool = flow_options.get("tool")
    configured_eda_tool = _configured_eda_tool(edam, flow_options)
    cocotb_module = flow_options.get("cocotb_module")

    return ResolvedTarget(
        name=target,
        vlnv=vlnv,
        toplevel=str(edam.get("toplevel", "")),
        eda_tool=eda_tool,
        configured_eda_tool=configured_eda_tool,
        flow_options=dict(flow_options),
        cocotb_module=str(cocotb_module) if cocotb_module else None,
        files=tuple(files),
        parameters=dict(edam.get("parameters") or {}),
        build_root=path.parent,
        edam_path=path,
    )


def _restore_tb_tags(
    resolved: ResolvedTarget, *, project_root: Path, source_ref: TargetRef
) -> ResolvedTarget:
    """Restore TB tags omitted by FuseSoC 2.4.7's EDAM writer."""
    tb_paths = {
        PurePosixPath(str(path).replace("\\", "/")).as_posix()
        for path in target_sources.target_source_files_for_ref(
            project_root, source_ref, include_dependencies=True
        ).tb_files
    }
    if not tb_paths:
        return resolved

    def _is_tb(name: str) -> bool:
        normalized = PurePosixPath(name.replace("\\", "/")).as_posix()
        return any(normalized == path or normalized.endswith(f"/{path}") for path in tb_paths)

    files = tuple(
        replace(file, tags=(*file.tags, "tb")) if not file.is_tb and _is_tb(file.name) else file
        for file in resolved.files
    )
    return replace(resolved, files=files)


def _target_work_dir_name(core_file: Path, target: str) -> str:
    """Return FuseSoC's work directory name for *target* in *core_file*."""
    try:
        core = FuseSocCore(parser=core_schema.fusesoc_core_parser(), core_file=str(core_file))
        flags = core.get_flags(target)
        flow = core.get_flow({"target": target, **flags})
    except (SyntaxError, ImportError, ValueError, RuntimeError, OSError, yaml.YAMLError):
        return target
    if flow:
        return target
    eda_tool = flags.get("tool")
    return f"{target}-{eda_tool}" if isinstance(eda_tool, str) and eda_tool else target


def _expected_edam_path(build_root: Path, target: str, vlnv: str, core_file: Path) -> Path:
    """Return the exact ``.eda.yml`` path FuseSoC writes for *vlnv*'s *target*."""
    core = Vlnv(vlnv).sanitized_name
    work_dir = _target_work_dir_name(core_file, target)
    return build_root / core / work_dir / f"{core}.eda.yml"


def _edam_owner_path(expected_edam: Path) -> Path:
    """Return the Target-ownership marker stored beside *expected_edam*'s work directory."""
    return expected_edam.parent.parent / f".booley-target-{expected_edam.parent.name}"


def _read_edam_owner(expected_edam: Path) -> tuple[str, str] | None:
    """Read ``(canonical_vlnv, target)`` from *expected_edam*'s ownership marker, if present."""
    try:
        lines = _edam_owner_path(expected_edam).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    return (lines[0], lines[1]) if len(lines) >= 2 and lines[0] and lines[1] else None


def _other_target_at_work_dir(core_file: Path, target: str, work_dir: str) -> str | None:
    """Return another Target in *core_file* that maps to *work_dir*, if any."""
    try:
        targets = as_dict(core_discovery.read_core(core_file).get("targets"))
    except FuseSocError:
        return None
    if targets is None:
        return None
    for other in sorted(targets):
        if other != target and _target_work_dir_name(core_file, other) == work_dir:
            return other
    return None


def _guard_edam_ownership(
    expected_edam: Path, *, build_root: Path, target: str, vlnv: str, core_file: Path
) -> None:
    """Reject another core or Target reusing *expected_edam*'s FuseSoC work directory."""
    if not expected_edam.is_file():
        return
    canonical_vlnv = str(Vlnv(vlnv))
    owner = _read_edam_owner(expected_edam)
    if owner is not None:
        if owner != (canonical_vlnv, target):
            owner_vlnv, owner_target = owner
            raise TargetResolutionError(
                f"Target {target!r} ({canonical_vlnv}) collides with Target {owner_target!r} "
                f"({owner_vlnv}) at {expected_edam.parent} under {build_root}; "
                "use separate build roots for colliding Targets"
            )
        return
    other = _other_target_at_work_dir(core_file, target, expected_edam.parent.name)
    if other is not None:
        raise TargetResolutionError(
            f"Target {target!r} ({canonical_vlnv}) collides with unmarked EDAM that may belong "
            f"to Target {other!r} at {expected_edam.parent} under {build_root}; "
            "use separate build roots for colliding Targets"
        )


def _prepare_expected_edam(build_root: Path, *, target: str, vlnv: str, core_file: Path) -> Path:
    """Guard ownership, reserve the marker, and clear *target*'s stale EDAM before setup."""
    expected_edam = _expected_edam_path(build_root, target, vlnv, core_file)
    _guard_edam_ownership(
        expected_edam, build_root=build_root, target=target, vlnv=vlnv, core_file=core_file
    )
    atomic_write_text(
        _edam_owner_path(expected_edam),
        f"{Vlnv(vlnv)}\n{target}\n",
        mode=None,
        durability=Durability.NONE,
    )
    expected_edam.unlink(missing_ok=True)
    return expected_edam


def _find_edam(expected_edam: Path, *, build_root: Path, target: str, vlnv: str) -> Path:
    """Verify that FuseSoC wrote *expected_edam* for *vlnv*'s *target* under *build_root*."""
    if expected_edam.is_file():
        return expected_edam
    others = len(list(build_root.rglob("*.eda.yml")))
    detail = f"; {others} EDAMs of other resolutions are present" if others else ""
    raise TargetResolutionError(
        f"no .eda.yml for {vlnv} Target '{target}' under {build_root}{detail}"
    )


def generic_nextpnr_setup_options(
    handle: TargetHandle, flow_options: Mapping[str, object]
) -> dict[str, str]:
    """``arch`` for Edalize's generic nextpnr flow when the Target wrote none.

    A written ``arch``, such as ``ice40``, is left alone. ``trellis`` fixes the
    architecture itself and refuses ``--arch``.
    """
    tool = handle.flow_options_tool or handle.eda_tool
    if handle.flow != "generic" or tool != "nextpnr":
        return {}
    written = flow_options.get("arch")
    if isinstance(written, str) and written.strip():
        return {}
    return {"arch": "ecp5"}


def setup_command_for_handle(
    handle: TargetHandle,
    *,
    build_root: Path | str,
    fusesoc_cmd: Sequence[str] | None = None,
    backend_arguments: Sequence[str] = (),
    setup_options: Mapping[str, str] | None = None,
    export: bool = True,
    option_patch: OptionPatch | None = None,
    ignored_dirs_file: Path | None = None,
) -> list[str]:
    """Build FuseSoC setup argv from catalog-authorized Target facts.

    *setup_options* are ``flow_options`` that override what the Target writes.
    ``export=False`` adds ``--no-export``: the EDAM then
    names each file at its original place instead of a copy under the work root.
    An *option_patch* runs FuseSoC through the launcher, which applies it.
    With *ignored_dirs_file*, writes the core library plan's ignored directories there and
    names it to the launcher when the plan prunes any; without (a preview), the command omits
    them.
    """
    root = require_current_target_handle(handle)
    return _setup_argv(
        core_discovery.prepare_core_library_plan(root),
        target_name=handle.name,
        vlnv=handle.vlnv,
        flow=handle.flow,
        eda_tool=handle.eda_tool,
        build_root=Path(build_root),
        fusesoc_cmd=fusesoc_cmd,
        backend_arguments=backend_arguments,
        setup_options=setup_options,
        export=export,
        option_patch=option_patch,
        ignored_dirs_file=ignored_dirs_file,
    )


def require_current_target_handle(
    handle: TargetHandle, *, project_root: Path | str | None = None
) -> Path:
    """Validate a handle's Project and snapshot before operational preparation."""
    root = handle.project_root
    if project_root is not None and Path(project_root).resolve() != root:
        raise ForeignTargetHandleError(
            f"Target {handle.identity!r} was selected for Project {root}, "
            f"not {Path(project_root).resolve()}"
        )
    if handle.snapshot_id and core_discovery.target_snapshot_id(root) != handle.snapshot_id:
        raise StaleTargetCatalogError(
            f"Target catalog for {root} is stale; select the Target again"
        )
    return root


def _fusesoc_prefix(
    library_plan: core_discovery.CoreLibraryPlan,
    fusesoc_cmd: Sequence[str] | None,
    option_patch: OptionPatch | None,
    ignored_dirs_file: Path | None = None,
) -> list[str]:
    """The command that starts FuseSoC: the launcher, or *fusesoc_cmd* with its options.

    The launcher even without options, not the ``fusesoc`` console script: only the
    launcher loads simplesat on Python 3.15 (#7146).
    """
    document = ignored_dirs_document(
        dict(zip(library_plan.roots, library_plan.ignored_dirs, strict=True))
    )
    if ignored_dirs_file is not None and document is not None:
        ignored_dirs_file.write_text(document, encoding="utf-8")
    else:
        ignored_dirs_file = None
    if fusesoc_cmd is None:
        return launcher_command(option_patch=option_patch, ignored_dirs_file=ignored_dirs_file)
    options = launcher_options(option_patch=option_patch, ignored_dirs_file=ignored_dirs_file)
    return [*fusesoc_cmd, *options]


def _setup_argv(
    library_plan: core_discovery.CoreLibraryPlan,
    *,
    target_name: str,
    vlnv: str,
    flow: str | None,
    eda_tool: str | None,
    build_root: Path,
    fusesoc_cmd: Sequence[str] | None,
    backend_arguments: Sequence[str] = (),
    setup_options: Mapping[str, str] | None = None,
    export: bool = True,
    option_patch: OptionPatch | None = None,
    ignored_dirs_file: Path | None = None,
) -> list[str]:
    prefix = _fusesoc_prefix(library_plan, fusesoc_cmd, option_patch, ignored_dirs_file)
    flag_args = ["--flag", f"tool_{eda_tool}"] if flow and eda_tool else []
    library_args = [
        argument
        for library_root in library_plan.roots
        for argument in ("--cores-root", str(library_root))
    ]
    backend_args = [f"--make_options={' '.join(backend_arguments)}"] if backend_arguments else []
    return [
        *prefix,
        *library_args,
        "run",
        "--build-root",
        str(build_root),
        "--setup",
        *([] if export else ["--no-export"]),
        *flag_args,
        "--target",
        target_name,
        vlnv,
        *backend_args,
        *(f"--{name}={value}" for name, value in (setup_options or {}).items()),
    ]


def _run_setup_command(
    cmd: list[str],
    *,
    project_root: Path,
    build_root: Path,
    target: str,
    vlnv: str,
    source_ref: TargetRef,
    env: Mapping[str, str] | None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    option_patch: OptionPatch | None = None,
) -> ResolvedTarget:
    logger.debug("resolving target via: %s", " ".join(cmd))
    expected_edam = _prepare_expected_edam(
        build_root, target=target, vlnv=vlnv, core_file=source_ref.core_file
    )
    child_env = dict(env) if env is not None else {**os.environ}
    if env is None:
        # Generators and core hooks read this checkout's inputs (ADR 0082); a failed
        # lookup keeps the inherited value. A caller that passes its own *env* owns it.
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            child_env["BOOLEY_DIR"] = str(BooleyPaths.for_checkout(project_root).checkout_dir)
    try:
        proc = runner(cmd, cwd=str(project_root), env=child_env, capture_output=True, text=True)
    except OSError as exc:
        diagnostic = str(exc).strip()
        detail = f": {diagnostic}" if diagnostic else " with no diagnostic output"
        raise TargetResolutionError(f"could not invoke fusesoc ({cmd[0]}){detail}") from exc
    if proc.returncode != 0:
        diagnostic = proc.stderr.strip() or proc.stdout.strip()
        detail = f":\n{diagnostic}" if diagnostic else " with no diagnostic output"
        hint = target_sources.unprovided_dependency_suffix(project_root, [source_ref])
        raise TargetResolutionError(
            f"fusesoc run --setup --target {target} {vlnv} failed "
            f"(exit {proc.returncode}){detail}{hint}"
        )

    edam_path = _find_edam(expected_edam, build_root=build_root, target=target, vlnv=vlnv)
    resolved = parse_edam(edam_path, target=target, vlnv=vlnv)
    if option_patch is not None:
        _confirm_option_patch(option_patch, edam_path, target)
    return _restore_tb_tags(resolved, project_root=project_root, source_ref=source_ref)


def _confirm_option_patch(option_patch: OptionPatch, edam_path: Path, target: str) -> None:
    """Fail unless the parsed build description carries *option_patch*."""
    edam = as_dict(yaml.safe_load(edam_path.read_text(encoding="utf-8"))) or {}
    problems = option_patch.unconfirmed(edam)
    if problems:
        raise TargetResolutionError(
            f"Target {target!r}: the option patch is not in the resolved build description "
            f"{edam_path}: {'; '.join(problems)}"
        )


def resolve_target_handle(
    handle: TargetHandle,
    *,
    build_root: Path | str,
    fusesoc_cmd: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    backend_arguments: Sequence[str] = (),
    setup_options: Mapping[str, str] | None = None,
    export: bool = True,
    option_patch: OptionPatch | None = None,
) -> ResolvedTarget:
    """Resolve a catalog-authorized handle without selecting its token again.

    ``export=False`` resolves without FuseSoC's copy of the sources (``--no-export``).
    An *option_patch* is applied by the launcher and confirmed in the parsed build description.
    """
    root = require_current_target_handle(handle)
    source_ref = _source_ref(handle)
    with _ignored_dirs_handoff() as ignored_dirs_file:
        cmd = setup_command_for_handle(
            handle,
            build_root=build_root,
            fusesoc_cmd=fusesoc_cmd,
            backend_arguments=backend_arguments,
            setup_options=setup_options,
            export=export,
            option_patch=option_patch,
            ignored_dirs_file=ignored_dirs_file,
        )
        target_sources.preflight_target_sources_for_ref(source_ref)
        return _run_setup_command(
            cmd,
            project_root=root,
            build_root=Path(build_root),
            target=handle.name,
            vlnv=handle.vlnv,
            source_ref=source_ref,
            env=env,
            runner=runner,
            option_patch=option_patch,
        )


def _source_ref(handle: TargetHandle) -> TargetRef:
    return TargetRef(
        name=handle.name,
        vlnv=handle.vlnv,
        core_file=handle.core_file,
        eda_tool=handle.eda_tool,
        flow=handle.flow,
        cocotb_module=handle.cocotb_module,
        doctor_flows=handle.doctor_flows,
        doctor_selftest=handle.doctor_private,
        lint_flow_eda_tool_missing=handle.lint_flow_eda_tool_missing,
        flow_options_tool=handle.flow_options_tool,
    )


@contextlib.contextmanager
def _ignored_dirs_handoff() -> Iterator[Path]:
    """A temporary file for the launcher's ignored directories, removed on every exit.

    ``mkstemp`` uses the process temporary directory, outside the Project Root, with a unique
    name, so concurrent setups never share a file.
    """
    descriptor, name = tempfile.mkstemp(prefix="booley-ignored-dirs-", suffix=".json")
    path = Path(name)
    try:
        os.close(descriptor)
        yield path
    finally:
        path.unlink(missing_ok=True)
