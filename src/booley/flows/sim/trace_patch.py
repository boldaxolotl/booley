"""The launcher option patch that makes a Simulation build trace.

Booley never edits a committed Target and writes nothing into the Project to
trace it: the FuseSoC launcher adds the trace options (and, for Icarus, the
packaged dump module) to the resolved build description instead. Simulation owns
the trace recipe; reusable CAPI2 parsing and Target-handle validation stay in
the lower-level FuseSoC implementation.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.flows.sim.trace_recipe import (
    TraceMode,
    TraceRecipeError,
    require_cocotb_trace_mode,
    resolve_verilator_trace_mode,
)
from booley.fusesoc.fusesoc_registry import (
    OptionPatch,
    read_core,
    require_current_target_handle,
    target_fileset_names,
)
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


def validate_cocotb_trace_mode(target: str, mode: TraceMode) -> None:
    """Raise a registry-shaped error when Cocotb cannot honor *mode*."""
    try:
        require_cocotb_trace_mode(target, mode)
    except TraceRecipeError as exc:
        raise FuseSocError(str(exc)) from exc


def _target_dump_module_entry(core_doc: Mapping[str, Any], target: str) -> str | None:
    """The ``booley_vcd_dump.sv`` fileset path *target* carries, or ``None``.

    Reads the ``.core`` doc directly (pre-resolve): a file entry is either a bare
    path string or a single-key ``{path: {attrs}}`` mapping. Only filesets the
    Target actually pulls in are considered.
    """
    targets = core_doc.get("targets", {})
    target_def = targets.get(target, {}) if isinstance(targets, Mapping) else {}
    used = target_fileset_names(target_def)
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
    require_current_target_handle(handle)
    # A legacy Target (``default_tool``, no ``flow``) is a Simulation Target too.
    if handle.flow not in ("sim", None) or handle.eda_tool not in ("verilator", "icarus"):
        raise FuseSocError(
            f"trace unsupported for Target {handle.name!r} "
            f"(flow={handle.flow!r}, EDA tool={handle.eda_tool!r}); only Verilator/Icarus "
            f"sim Targets trace."
        )
    doc = read_core(handle.core_file)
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
