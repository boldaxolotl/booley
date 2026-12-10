"""The launcher option patch of a Verilator-native coverage Simulation build.

A coverage build resolves the authored Target: the FuseSoC launcher adds the
collector switches, the packaged hook bridge when the Target needs it and, for
trace plus coverage, the trace options. Nothing is written into the Project.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from booley.core.boundary import as_dict
from booley.flows.sim.trace_patch import TracePatch, verilator_trace_recipe
from booley.fusesoc.core_discovery import read_core
from booley.fusesoc.launcher import OptionPatch
from booley.fusesoc.target_setup import require_current_target_handle
from booley.runtime.paths import refs_dir
from booley.targets.domain import FuseSocError, TargetHandle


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
    require_current_target_handle(handle)
    if handle.flow != "sim" or handle.eda_tool != "verilator":
        raise FuseSocError(
            f"coverage unsupported for Target {handle.name!r} "
            f"(flow={handle.flow!r}, EDA tool={handle.eda_tool!r}); only Verilator "
            "sim Targets support native coverage."
        )
    doc = read_core(handle.core_file)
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


__all__ = ["coverage_option_patch"]
