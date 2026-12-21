"""The launcher option patches of a Simulation build: trace and native coverage.

Booley never edits a committed Target and writes nothing into the Project to
trace it: the FuseSoC launcher adds the trace options (and, for Icarus, the
packaged dump module) to the resolved build description instead. Simulation owns
the trace recipe; reusable CAPI2 parsing and Target-handle validation stay in
the lower-level FuseSoC implementation.

A coverage build resolves the authored Target: the launcher adds the collector
switches, the packaged hook bridge when the Target needs it and, for trace plus
coverage, the trace options.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.core.boundary import as_dict
from booley.flows.sim.trace_recipe import TraceMode, TraceRecipeError, resolve_verilator_trace_mode
from booley.fusesoc import core_discovery, target_setup, target_sources
from booley.fusesoc.launcher import OptionPatch
from booley.runtime.paths import refs_dir
from booley.targets.domain import FuseSocError, TargetHandle

# The fixed trace depth of every traced build. ``--trace-scope`` left the Booley Flow
# surface (2026-06-23 decision), so traces are full-hierarchy; the depth caps the
# dump at a generous level rather than the unbounded default.
DEFAULT_TRACE_DEPTH = 99

# The Booley sim-harness dump module (``sim/booley_vcd_dump.sv``): an
# uninstantiated convention module whose ``$dumpvars(0)`` fires on ``+trace``.
# Verilator auto-roots every uninstantiated module so it runs for free, but
# Edalize's Icarus flow elaborates only ``-s <toplevel>``, which prunes it, so
# the Icarus build roots it explicitly.
_VCD_DUMP_MODULE = "booley_vcd_dump"


@dataclass(frozen=True)
class TracePatch:
    """What a Simulation build's launcher patch changes, and the trace recipe its run uses."""

    option_patch: OptionPatch | None
    """The launcher patch; ``None`` when the authored recipe already traces."""

    mode: TraceMode
    """The coherent build/run recipe selected for this build."""


def packaged_vcd_dump_source() -> Path:
    """Return the one canonical packaged source trusted by traced Icarus builds."""
    from booley.runtime.paths import refs_dir

    source = (refs_dir() / f"{_VCD_DUMP_MODULE}.sv").resolve()
    if not source.is_file():
        raise FuseSocError(f"packaged trace dump module is not a regular file: {source}")
    return source


def _target_dump_module_entry(core_doc: Mapping[str, Any], target: str) -> str | None:
    """The ``booley_vcd_dump.sv`` fileset path *target* carries, or ``None``.

    Reads the ``.core`` doc directly (pre-resolve): a file entry is either a bare
    path string or a single-key ``{path: {attrs}}`` mapping. Only filesets the
    Target actually pulls in are considered.
    """
    targets = core_doc.get("targets", {})
    target_def = targets.get(target, {}) if isinstance(targets, Mapping) else {}
    used = target_sources.target_fileset_names(target_def)
    filesets = core_doc.get("filesets", {}) or {}
    want = f"{_VCD_DUMP_MODULE}.sv"
    for fs_name in used:
        fs = filesets.get(fs_name, {}) if isinstance(filesets, Mapping) else {}
        for entry in fs.get("files", []) or []:
            path = entry if isinstance(entry, str) else next(iter(entry), "")
            if Path(str(path)).name == want:
                return str(path)
    return None


def _authored_verilator_options(doc: Mapping[str, Any], handle: TargetHandle) -> list[Any]:
    """The Target's authored Verilator options, by CAPI2's rule: flow API, else the tool API."""
    target = doc.get("targets", {}).get(handle.name, {})
    flow_options = target.get("flow_options") or {}
    if "tool" not in flow_options:
        flow_options = (target.get("tools") or {}).get("verilator") or {}
    return list(flow_options.get("verilator_options") or [])


def verilator_trace_recipe(
    handle: TargetHandle, doc: Mapping[str, Any]
) -> tuple[TraceMode, tuple[str, ...]]:
    """The trace mode of a Verilator Target, and the options that make its build trace.

    The options are empty when the Target authors a trace format. Raises
    :class:`FuseSocError` for an unsupported authored recipe.
    """
    try:
        mode = resolve_verilator_trace_mode(_authored_verilator_options(doc, handle))
    except TraceRecipeError as exc:
        raise FuseSocError(str(exc)) from exc
    if mode is not None:
        return mode, ()
    return TraceMode.VCD_FIFO, ("--trace", "--trace-depth", str(DEFAULT_TRACE_DEPTH))


def trace_option_patch(handle: TargetHandle) -> TracePatch:
    """Return the patch that makes the build of a supported sim Target trace.

    Raises :class:`FuseSocError` if the handle is stale, does not describe a
    Verilator/Icarus sim Target, or authors an unsupported trace recipe. Nothing
    is written anywhere.
    """
    target_setup.require_current_target_handle(handle)
    # A legacy Target (``default_tool``, no ``flow``) is a Simulation Target too.
    if handle.flow not in ("sim", None) or handle.eda_tool not in ("verilator", "icarus"):
        raise FuseSocError(
            f"trace unsupported for Target {handle.name!r} "
            f"(flow={handle.flow!r}, EDA tool={handle.eda_tool!r}); only Verilator/Icarus "
            f"sim Targets trace."
        )
    doc = core_discovery.read_core(handle.core_file)
    if handle.eda_tool == "verilator":
        mode, options = verilator_trace_recipe(handle, doc)
        patch = OptionPatch({"verilator_options": options}, {}, ()) if options else None
        return TracePatch(patch, mode)
    # Icarus: the root is removed then added, so it appears once even when authored.
    root = (f"-s{_VCD_DUMP_MODULE}",)
    patch = OptionPatch({"iverilog_options": root}, {"iverilog_options": root}, ())
    if _target_dump_module_entry(doc, handle.name) is None:
        patch = patch.adding_file(packaged_vcd_dump_source(), "systemVerilogSource")
    return TracePatch(patch, TraceMode.VCD_FIFO)


def _needs_coverage_bridge(doc: Mapping[str, Any], target: str) -> bool:
    """Whether the Target's coverage settings call Booley's hook implementation."""
    flow_options = as_dict(doc["targets"][target].get("flow_options")) or {}
    booley = as_dict(flow_options.get("booley")) or {}
    coverage = as_dict(booley.get("coverage"))
    if coverage is None:
        return False
    hooks = coverage.get("custom_main_hooks")
    return coverage.get("reset_included") is False or (isinstance(hooks, list) and bool(hooks))


def _adding_coverage_bridge(patch: OptionPatch) -> OptionPatch:
    """*patch*, also compiling the packaged hook implementation into the build."""
    root = refs_dir()
    source = (root / "booley_coverage.cpp").resolve()
    header = (root / "booley_coverage.h").resolve()
    if not source.is_file() or not header.is_file():
        raise FuseSocError("packaged custom-main coverage bridge is missing")
    return patch.adding_file(header, "cppSource", include=True).adding_file(source, "cppSource")


def coverage_option_patch(
    handle: TargetHandle, *, instrumentation: Sequence[str], trace: bool
) -> TracePatch:
    """Return the patch of a coverage (or trace-plus-coverage) build of a Verilator Target.

    An authored ``--coverage`` and authored copies of the collector switches are
    replaced by one copy of each. Raises :class:`FuseSocError` if the handle is
    stale, is not a Verilator sim Target, or authors an unsupported trace recipe.
    """
    target_setup.require_current_target_handle(handle)
    if handle.flow != "sim" or handle.eda_tool != "verilator":
        raise FuseSocError(
            f"coverage unsupported for Target {handle.name!r} "
            f"(flow={handle.flow!r}, EDA tool={handle.eda_tool!r}); only Verilator "
            "sim Targets support native coverage."
        )
    doc = core_discovery.read_core(handle.core_file)
    mode, trace_options = verilator_trace_recipe(handle, doc)
    switches = tuple(instrumentation)
    patch = OptionPatch(
        {"verilator_options": (*(trace_options if trace else ()), *switches)},
        # The launcher removes before it adds, so each switch ends up there once.
        {"verilator_options": ("--coverage", *switches)},
        (),
    )
    if _needs_coverage_bridge(doc, handle.name):
        patch = _adding_coverage_bridge(patch)
    return TracePatch(patch, mode)
