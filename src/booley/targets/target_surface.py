"""Presentation of the Project's runnable Target catalog (``booley targets``).

A read-only presentation layer over :class:`booley.targets.catalog.TargetCatalog`.
Shared by the CLI verb and MCP tool so both present the same catalog facts as
JSON payloads; the terminal views of those payloads live in
:mod:`booley.harness.targets_view`.

Vocabulary (docs/GLOSSARY.md): a **Target** is a named FuseSoC ``.core`` build
target, identified by ``(VLNV, name)``. "Doctor" means the Target
selects a smoke Flow in ``flow_options.booley.doctor``; "drivable" means the
Booley Flow *could* run it (Flow/EDA-tool compatibility), selected or not. Health auditing
(missing ``tags:[tb]``, …) stays in doctor —
this module only describes, it never judges.
"""

from __future__ import annotations

import fnmatch
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from booley.core.boundary import as_str_list
from booley.core.build_paths import (
    BuildTreeLeaseError,
    prepare_work_roots,
    shared_work_root_lease,
    work_root_for,
)
from booley.fusesoc import target_setup, target_sources
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TARGET_AWARE_FLOWS, FuseSocError, TargetHandle

# Glob metacharacters: a `booley targets` positional containing any of these is
# a filter pattern; anything else is a selection token for the detail view.
_GLOB_CHARS = frozenset("*?[")
# How long `booley targets <name>` waits for a build-tree lease a cleanup holds.
_INSPECTION_LEASE_WAIT_S = 60.0


def is_glob(token: str) -> bool:
    """True when a ``booley targets`` positional is a filter pattern."""
    return any(c in _GLOB_CHARS for c in token)


@dataclass(frozen=True)
class CoreGroup:
    """All Targets one ``.core`` declares — the listing's grouping unit."""

    vlnv: str
    core_file: Path
    entries: tuple[TargetHandle, ...]


@dataclass(frozen=True)
class SynthTools:
    """What the Synthesis Flow runs for one Target's declared options."""

    synth_mode: str
    frontend: str
    eda_tools: tuple[str, ...]
    """EDA programs in run order, e.g. ``("sv2v", "yosys", "openroad")``."""


SynthToolsResolver = Callable[[Mapping[str, object], str], SynthTools]
"""Resolve ``(flow_options, target selector)`` to :class:`SynthTools`; raises
:class:`ValueError` for invalid options. The Synthesis Flow owns the rules and
``booley.targets`` may not import it, so the composition layer passes it in."""

SetupOptionsResolver = Callable[[TargetHandle], Mapping[str, str]]
"""Return the ``flow_options`` a Target's FuseSoC setup needs besides the written ones;
raises :class:`FuseSocError` when they cannot be derived. The ``fpga`` Flow owns the rule,
so the composition layer passes it in, like :data:`SynthToolsResolver`."""


@dataclass(frozen=True)
class TargetSurface:
    """The whole surface: per-core groups plus non-fatal observations."""

    groups: tuple[CoreGroup, ...]
    warnings: tuple[str, ...]
    """Non-fatal observations produced while building the surface."""
    flow_options: Mapping[str, Mapping[str, object]]
    """Declared ``flow_options`` per ``TargetHandle.identity``."""

    def entries(self) -> Iterator[TargetHandle]:
        for group in self.groups:
            yield from group.entries


class _SynthFields(TypedDict):
    """Synthesis-Flow facts a Target row and a Target detail both carry."""

    synth_mode: str | None
    frontend: str | None
    eda_tools: list[str] | None


class TargetRow(_SynthFields):
    """JSON row for one listed Target."""

    name: str
    selector: str
    flow: str | None
    eda_tool: str | None
    cocotb_module: str | None
    toplevel: str | None
    doctor_flows: list[str]
    drivable_by: list[str]


class CoreRow(TypedDict):
    """JSON row for one core and its public Targets."""

    vlnv: str
    core_file: str
    targets: list[TargetRow]


class SurfacePayload(TypedDict):
    """JSON payload for a Target listing."""

    cores: list[CoreRow]
    warnings: list[str]


class ResolvedDetail(TypedDict):
    """Resolved half of one Target detail payload."""

    toplevel: str
    eda_tool: str | None
    cocotb_module: str | None
    parameters: Mapping[str, object]
    rtl_hdl_sources: int
    rtl_include_dirs: int
    tb_files: int
    rtl_hdl_source_paths: list[str]
    rtl_include_dir_paths: list[str]
    tb_file_paths: list[str]
    user_files: list[str]
    sdc_files: list[str]
    xdc_files: list[str]
    build_root: str


class TargetDetailPayload(_SynthFields):
    """JSON payload for one selected Target."""

    name: str
    selector: str
    vlnv: str
    core_file: str
    flow: str | None
    eda_tool: str | None
    cocotb_module: str | None
    toplevel: str | None
    doctor_flows: list[str]
    drivable_by: list[str]
    warnings: list[str]
    resolved: NotRequired[ResolvedDetail]
    resolved_error: NotRequired[str]
    resolution_command: NotRequired[str]


def collect_surface(project_root: Path | str) -> TargetSurface:
    """Build the public Target surface for *project_root* — YAML reads only.

    FuseSoC-rejected ``.core`` files are excluded from ``groups`` and reported in ``warnings``.
    """
    return _surface_from_catalog(TargetCatalog.build(project_root))


def _rejected_core_warning(core_file: Path, root: Path, reason: str) -> str:
    return f"{_rel_to(core_file, root)}: FuseSoC rejects this .core (Targets unusable): {reason}"


def _surface_from_catalog(catalog: TargetCatalog) -> TargetSurface:
    grouped: dict[tuple[str, Path], list[TargetHandle]] = {}
    for handle in catalog.list():
        grouped.setdefault((handle.vlnv, handle.core_file), []).append(handle)

    groups = tuple(
        CoreGroup(
            vlnv=vlnv,
            core_file=core_file,
            entries=tuple(sorted(entries, key=lambda entry: entry.name)),
        )
        for (vlnv, core_file), entries in sorted(grouped.items(), key=lambda kv: kv[0])
    )
    flow_options = {
        entry.identity: catalog.declared_flow_options(entry) for entry in catalog.list()
    }
    warnings = tuple(
        _rejected_core_warning(core_file, catalog.project_root, reason)
        for core_file, reason in catalog.rejected_cores().items()
    )
    return TargetSurface(groups=groups, warnings=warnings, flow_options=flow_options)


def filter_surface(
    surface: TargetSurface, *, for_flow: str | None = None, glob: str | None = None
) -> TargetSurface:
    """Narrow *surface* to Targets *for_flow* could drive and/or a name glob.

    The glob matches (case-sensitively) the bare name, the minimal selector,
    or the fully-qualified ``vendor:library:name#target`` form, so
    ``'soc*'``, ``'*#lint'`` and ``'*soc*#*'`` all do what they look like.
    Raises :class:`ValueError` when *for_flow* is not a target-aware Booley Flow.
    """

    def keep(entry: TargetHandle) -> bool:
        if for_flow is not None and for_flow not in entry.drivable_by:
            return False
        if glob is not None:
            candidates = (entry.name, entry.selector, f"{_vlnv_identity(entry.vlnv)}#{entry.name}")
            if not any(fnmatch.fnmatchcase(c, glob) for c in candidates):
                return False
        return True

    if for_flow is not None and for_flow not in TARGET_AWARE_FLOWS:
        raise ValueError(
            f"{for_flow!r} is not a target-aware Booley Flow; "
            f"choose one of: {', '.join(TARGET_AWARE_FLOWS)}"
        )
    groups: list[CoreGroup] = []
    for group in surface.groups:
        kept = tuple(e for e in group.entries if keep(e))
        if kept:
            groups.append(replace(group, entries=kept))
    return TargetSurface(
        groups=tuple(groups), warnings=surface.warnings, flow_options=surface.flow_options
    )


def _vlnv_identity(vlnv: str) -> str:
    """``vendor:library:name`` with any trailing ``:version`` dropped."""
    parts = vlnv.split(":")
    return ":".join(parts[:3]) if len(parts) >= 3 else vlnv


def _rel_to(path: Path, root: Path) -> str:
    """POSIX path relative to *root* (absolute when outside *root*)."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


# ---------------------------------------------------------------------------
# JSON payloads — the MCP tool's output and `booley targets --json`
# ---------------------------------------------------------------------------


def _synth_fields(
    entry: TargetHandle,
    flow_options: Mapping[str, object],
    synth_tools: SynthToolsResolver,
    warnings: list[str],
) -> _SynthFields:
    """Synth mode, frontend and EDA tools for *entry*; invalid options add a warning."""
    none: _SynthFields = {"synth_mode": None, "frontend": None, "eda_tools": None}
    if "synth" in entry.drivable_by:
        try:
            tools = synth_tools(flow_options, entry.selector)
        except ValueError as exc:
            warnings.append(str(exc))
            return none
        return {
            "synth_mode": tools.synth_mode,
            "frontend": tools.frontend,
            "eda_tools": list(tools.eda_tools),
        }
    declared = flow_options.get("frontends")
    if entry.flow and "fpga" not in entry.drivable_by and declared:
        # Edalize flow API: each frontend runs before the declared tool.
        frontends = as_str_list(
            list(cast(tuple[object, ...], declared)) if isinstance(declared, tuple) else declared
        )
        none["eda_tools"] = [*frontends, *([entry.eda_tool] if entry.eda_tool else [])]
    return none


def surface_payload(
    surface: TargetSurface, project_root: Path | str, *, synth_tools: SynthToolsResolver
) -> SurfacePayload:
    """JSON-ready view of a (possibly filtered) surface."""
    root = Path(project_root)
    warnings = list(surface.warnings)
    cores: list[CoreRow] = []
    for group in surface.groups:
        targets: list[TargetRow] = []
        for e in group.entries:
            targets.append(
                {
                    "name": e.name,
                    "selector": e.selector,
                    "flow": e.flow,
                    "eda_tool": e.eda_tool,
                    "cocotb_module": e.cocotb_module,
                    "toplevel": e.declared_toplevel or None,
                    "doctor_flows": list(e.doctor_flows),
                    "drivable_by": list(e.drivable_by),
                    **_synth_fields(
                        e, surface.flow_options.get(e.identity, {}), synth_tools, warnings
                    ),
                }
            )
        cores.append(
            {"vlnv": group.vlnv, "core_file": _rel_to(group.core_file, root), "targets": targets}
        )
    return {"cores": cores, "warnings": warnings}


def _resolved_error(catalog: TargetCatalog, handle: TargetHandle, exc: FuseSocError) -> str:
    """First line of a resolution failure, plus the hint the first line would drop."""
    message = str(exc).strip()
    first_line = message.splitlines()[0] if message else type(exc).__name__
    try:
        missing = catalog.unprovided_dependencies(handle)
    except FuseSocError:  # catalog drifted mid-failure: keep the original line
        return first_line
    if missing:
        return f"{first_line} {target_sources.unprovided_dependency_hint(missing)}"
    return first_line


def _resolved_detail(resolved: target_setup.ResolvedTarget, root: Path) -> ResolvedDetail:
    build_root = resolved.build_root.resolve()
    rtl_hdl_source_paths = [f.name for f in resolved.rtl_hdl_source_files]
    rtl_include_dir_paths = [_rel_to(d, build_root) for d in resolved.rtl_include_dirs]
    tb_file_paths = [f.name for f in resolved.tb_files]
    user_files = [f.name for f in resolved.user_files]
    return {
        "toplevel": resolved.toplevel,
        "eda_tool": resolved.configured_eda_tool,
        "cocotb_module": resolved.cocotb_module,
        "parameters": dict(resolved.parameters),
        "rtl_hdl_sources": len(rtl_hdl_source_paths),
        "rtl_include_dirs": len(rtl_include_dir_paths),
        "tb_files": len(tb_file_paths),
        "rtl_hdl_source_paths": rtl_hdl_source_paths,
        "rtl_include_dir_paths": rtl_include_dir_paths,
        "tb_file_paths": tb_file_paths,
        "user_files": user_files,
        "sdc_files": [f.name for f in resolved.sdc_files],
        "xdc_files": [f.name for f in resolved.xdc_files],
        "build_root": _rel_to(resolved.build_root, root),
    }


def _base_detail_payload(
    catalog: TargetCatalog,
    handle: TargetHandle,
    rejection: str | None,
    synth_tools: SynthToolsResolver,
) -> TargetDetailPayload:
    warnings: list[str] = []
    if rejection is not None:
        warnings.append(_rejected_core_warning(handle.core_file, catalog.project_root, rejection))
        drivable_by: list[str] = []
        synth_fields: _SynthFields = {"synth_mode": None, "frontend": None, "eda_tools": None}
    else:
        drivable_by = list(handle.drivable_by)
        synth_fields = _synth_fields(
            handle, catalog.declared_flow_options(handle), synth_tools, warnings
        )
    return {
        "name": handle.name,
        "selector": handle.selector,
        "vlnv": handle.vlnv,
        "core_file": _rel_to(handle.core_file, catalog.project_root),
        "flow": handle.flow,
        "eda_tool": handle.eda_tool,
        "cocotb_module": handle.cocotb_module,
        "toplevel": handle.declared_toplevel or None,
        "doctor_flows": list(handle.doctor_flows),
        "drivable_by": drivable_by,
        "warnings": warnings,
        **synth_fields,
    }


def detail_payload(
    project_root: Path | str,
    token: str,
    *,
    resolve: bool = True,
    fusesoc_cmd: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    synth_tools: SynthToolsResolver,
    setup_options: SetupOptionsResolver,
) -> TargetDetailPayload:
    """Everything ``booley targets <name>`` shows for one Target.

    The cheap half always fills in (enumeration + Doctor metadata); when enabled,
    the resolved half runs ``fusesoc run --setup`` and lands under ``"resolved"``.
    A resolution failure lands under ``"resolved_error"`` instead of raising. Unknown and
    ambiguous *token*\\ s DO raise (:class:`booley.targets.domain.UnknownTargetError`
    / :class:`booley.targets.domain.AmbiguousTargetError`) — their messages already
    name the candidates. *fusesoc_cmd*, *env* and *runner* mirror
    :func:`target_setup.resolve_target_handle`.
    """
    root = Path(project_root)
    catalog = TargetCatalog.build(root)
    handle = catalog.select(token)
    rejection = catalog.rejected_cores().get(handle.core_file)
    payload = _base_detail_payload(catalog, handle, rejection, synth_tools)
    if not resolve:
        return payload
    if rejection is not None:
        rel = _rel_to(handle.core_file, catalog.project_root)
        payload["resolved_error"] = f"FuseSoC rejected {rel}: {rejection}"
        return payload

    build_root = work_root_for(root, "targets", handle.selector)
    prepare_work_roots(root)
    try:
        with shared_work_root_lease(build_root, timeout_s=_INSPECTION_LEASE_WAIT_S):
            resolved = target_setup.resolve_target_handle(
                handle,
                build_root=build_root,
                fusesoc_cmd=fusesoc_cmd,
                env=env,
                runner=runner,
                setup_options=setup_options(handle),
            )
    except BuildTreeLeaseError as exc:
        payload["resolved_error"] = str(exc)
    except FuseSocError as exc:
        payload["resolved_error"] = _resolved_error(catalog, handle, exc)
    else:
        payload["resolved"] = _resolved_detail(resolved, root)
    return payload
