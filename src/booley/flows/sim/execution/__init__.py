"""Deep Simulation execution interface."""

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
from booley.flows.sim.result import SIM_INFRA_ERROR_PREFIX, has_infra_error, has_simulation_timeout
from booley.flows.sim.run_guard import unstaged_runtime_input_diagnostic

from .attempt import ProcessInvoker
from .contract import (
    DefaultSelection,
    InvalidSimulationRequestError,
    NamedTests,
    PreSimEvidence,
    SelectedTestRuns,
    SimulationArtifactEvidence,
    SimulationInfrastructureFailure,
    SimulationOptions,
    SimulationPreview,
    SimulationSelection,
    SimulationTargetOutcome,
    SimulationTestOutcome,
    SimulationVerdict,
)
from .engine import (
    PreparedOrdinaryGroup,
    SimulationBuildHandle,
    SimulationBuildResult,
    SimulationExecution,
    SimulationLaunch,
    simulation_target_slots,
    target_test_plan,
)
from .stale_outputs import stale_top_level_outputs

__all__ = [
    "SIM_INFRA_ERROR_PREFIX",
    "STATE_OK",
    "TIMEOUT_ACTIVE_DETAIL",
    "VERDICT_FAIL",
    "VERDICT_PASS",
    "CocotbResults",
    "DefaultSelection",
    "InvalidSimulationRequestError",
    "NamedTests",
    "PreSimEvidence",
    "PreparedOrdinaryGroup",
    "PreparedSimulationBuild",
    "ProcessInvoker",
    "SelectedTestRuns",
    "SimulationArtifactEvidence",
    "SimulationBuildHandle",
    "SimulationBuildPreparationError",
    "SimulationBuildResult",
    "SimulationExecution",
    "SimulationInfrastructureFailure",
    "SimulationLaunch",
    "SimulationOptions",
    "SimulationPreview",
    "SimulationSelection",
    "SimulationTargetOutcome",
    "SimulationTestOutcome",
    "SimulationVerdict",
    "has_infra_error",
    "has_simulation_timeout",
    "literal_run_cwd_problem",
    "parse_results_line",
    "resolve_pre_sim_build_access",
    "simulation_target_slots",
    "stale_top_level_outputs",
    "target_test_plan",
    "unstaged_runtime_input_diagnostic",
]
