"""Deep Simulation execution interface.

The package exports only the names that packages outside Simulation import:
Mutation Flow (D42) and Doctor.
"""

from booley.flows.sim.backends.cocotb_results import (
    STATE_OK,
    TIMEOUT_ACTIVE_DETAIL,
    VERDICT_FAIL,
    VERDICT_PASS,
    CocotbResults,
    parse_results_line,
)
from booley.flows.sim.build import PreparedSimulationBuild, SimulationBuildPreparationError
from booley.flows.sim.config import literal_run_cwd_problem, resolve_pre_sim_build_access
from booley.flows.sim.result import has_simulation_timeout, infra_error_reason
from booley.flows.sim.run_guard import unstaged_runtime_input_diagnostic

from .attempt import ProcessInvoker
from .contract import SimulationOptions
from .engine import (
    SimulationBuildHandle,
    SimulationExecution,
    SimulationLaunch,
    simulation_target_slots,
    target_test_plan,
)

__all__ = [
    "STATE_OK",
    "TIMEOUT_ACTIVE_DETAIL",
    "VERDICT_FAIL",
    "VERDICT_PASS",
    "CocotbResults",
    "PreparedSimulationBuild",
    "ProcessInvoker",
    "SimulationBuildHandle",
    "SimulationBuildPreparationError",
    "SimulationExecution",
    "SimulationLaunch",
    "SimulationOptions",
    "has_simulation_timeout",
    "infra_error_reason",
    "literal_run_cwd_problem",
    "parse_results_line",
    "resolve_pre_sim_build_access",
    "simulation_target_slots",
    "target_test_plan",
    "unstaged_runtime_input_diagnostic",
]
