"""Private selection boundary for Simulation adapters."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.flows.sim.adapter_contract import (
    COCOTB_CAPABILITIES,
    ICARUS_CAPABILITIES,
    VERILATOR_CAPABILITIES,
    AdapterCapabilities,
    AdapterKind,
    PreparedSimulationWork,
    encode_simulation_work,
)
from booley.flows.sim.build import PreparedSimulationBuild
from booley.flows.sim.trace_recipe import TraceMode, TraceRecipeError
from booley.flows.simulator_family import normalize_eda_tool
from booley.flows.target_test_plan import TargetTestPlan
from booley.flows.target_test_plan_loading import launches_cocotb
from booley.flows.test_runs import TestRun
from booley.targets.domain import FuseSocError


class UnsupportedSimulationAdapterError(ValueError):
    """The resolved Target names no supported Simulation adapter."""


@dataclass(frozen=True)
class SimulationAdapter:
    """Uniform adapter seam hiding simulator-specific capabilities and rules."""

    capabilities: AdapterCapabilities

    @property
    def kind(self) -> AdapterKind:
        return self.capabilities.kind

    @property
    def batches_test_runs(self) -> bool:
        return self.capabilities.batches_test_runs

    def invocation(self, work: PreparedSimulationWork, *, python: str = "python3") -> list[str]:
        return [python, "-m", self.capabilities.module, encode_simulation_work(work)]

    def validate_trace_mode(self, target: str, mode: TraceMode) -> None:
        if self.capabilities.validate_trace_mode is not None:
            try:
                self.capabilities.validate_trace_mode(target, mode)
            except TraceRecipeError as exc:
                raise FuseSocError(str(exc)) from exc
            return
        if mode not in self.capabilities.supported_trace_modes:
            raise FuseSocError(
                f"Simulation Target {target!r} requests trace mode {mode.value!r}, "
                f"which the {self.kind!r} adapter does not support"
            )

    def work_seed(self, seed: int | None) -> int | None:
        return seed if self.capabilities.uses_work_seed else None

    def artifact_group(self, plan: TargetTestPlan, runs: tuple[TestRun, ...]) -> str:
        first = runs[0]
        if not self.capabilities.batches_test_runs:
            return first.name if first.test is not None else ""
        default_variants = all(plan.runs_default_variant(run) for run in runs)
        if (
            first.seed == plan.default_seed
            and not first.env
            and not first.args
            and default_variants
        ):
            return "batch"
        digest = hashlib.sha256("\n".join(r.name for r in runs).encode("utf-8")).hexdigest()[:12]
        return f"batch-{digest}"

    def compatibility_artifact_root(self, work: PreparedSimulationWork) -> Path:
        use_work = self.capabilities.compatibility_artifacts_in_work_dir and work.work_dir
        return Path(work.work_dir if use_work else work.build_dir)

    def fallback_test_name(self, target_selector: str) -> str:
        return target_selector if self.capabilities.fallback_test_name_uses_target else ""

    def owned_trace_paths(self, work_dir: Path, run_cwd: Path) -> frozenset[Path]:
        extra = (run_cwd / name for name in self.capabilities.owned_run_cwd_traces)
        return frozenset((work_dir / "trace.fst", work_dir / "trace.vcd", *extra))


_ADAPTERS: dict[str, SimulationAdapter] = {
    capabilities.kind: SimulationAdapter(capabilities)
    for capabilities in (COCOTB_CAPABILITIES, ICARUS_CAPABILITIES, VERILATOR_CAPABILITIES)
}


def adapter_for_kind(kind: str) -> SimulationAdapter:
    """Return the adapter registered for *kind*, or raise if unsupported."""
    adapter = _ADAPTERS.get(kind)
    if adapter is None:
        raise UnsupportedSimulationAdapterError(f"unsupported Simulation adapter: {kind!r}")
    return adapter


def select_adapter_for_build(prepared: PreparedSimulationBuild) -> SimulationAdapter:
    """Select the Simulation adapter for a resolved build."""
    return adapter_for_kind("cocotb" if prepared.resolved.cocotb_module else prepared.eda_tool)


def select_adapter_for_inspection(
    eda_tool: str | None, flow_options: Mapping[str, Any], *, target: str
) -> tuple[SimulationAdapter, str]:
    """Select the Simulation adapter and normalized EDA tool for an inspected Target."""
    try:
        normalized = normalize_eda_tool(eda_tool)
    except ValueError as exc:
        raise ValueError(
            f"Simulation Target {target!r} has no supported declared simulator; "
            "declare either `flow: sim` with `flow_options.tool`, or legacy "
            "`default_tool`"
        ) from exc
    kind = "cocotb" if launches_cocotb(flow_options) else normalized
    return adapter_for_kind(kind), normalized


def prepare_adapter_invocation(
    work: PreparedSimulationWork, *, python: str = "python3"
) -> list[str]:
    """Render the command that launches *work* in its adapter: one document argument."""
    return adapter_for_kind(work.adapter).invocation(work, python=python)


__all__ = [
    "SimulationAdapter",
    "UnsupportedSimulationAdapterError",
    "adapter_for_kind",
    "prepare_adapter_invocation",
    "select_adapter_for_build",
    "select_adapter_for_inspection",
]
