"""Deep Simulation execution interface."""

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
    adopt_simulation_build,
)

__all__ = [
    "DefaultSelection",
    "InvalidSimulationRequestError",
    "NamedTests",
    "PreSimEvidence",
    "PreparedOrdinaryGroup",
    "SelectedTestRuns",
    "SimulationArtifactEvidence",
    "SimulationBuildHandle",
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
    "adopt_simulation_build",
]
