"""Stable caller-facing values for Simulation execution."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from booley.flows.sim.backends.shared import RunTerminationKind, SimulationFailureKind
from booley.flows.sim.build import BuildOutcome
from booley.flows.sim.custom_metrics import CustomMetricObservation, CustomSimMetric
from booley.flows.test_runs import TestRun, build_test_run

SimulationVerdict = Literal["pass", "fail", "elab_error", "timeout", "crash", "inconclusive"]
PreSimStatus = Literal["passed", "failed", "timed_out", "spawn_error"]


class InvalidSimulationRequestError(ValueError):
    """A Simulation execution request violates the interface invariants."""


class PreSimScopeStoppedError(Exception):
    """The execution scope stopped at the Pre-Sim boundary; no further work may start."""


@dataclass(frozen=True)
class NamedTests:
    """A nonempty ordered selection of unique registered test names."""

    names: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.names:
            raise InvalidSimulationRequestError(
                "named Simulation test selection must not be empty"
            )
        if any(not name for name in self.names):
            raise InvalidSimulationRequestError("Simulation test names must not be empty")
        if len(set(self.names)) != len(self.names):
            raise InvalidSimulationRequestError("Simulation test names must be unique")


@dataclass(frozen=True)
class DefaultSelection:
    """Run the Target's native default or an unfiltered Cocotb module."""


@dataclass(frozen=True)
class SelectedTestRuns:
    """A nonempty ordered selection of concrete, uniquely named Test Runs."""

    runs: tuple[TestRun, ...]

    def __post_init__(self) -> None:
        if not self.runs:
            raise InvalidSimulationRequestError("Simulation Test Run selection must not be empty")
        names = [run.name for run in self.runs]
        if len(set(names)) != len(names):
            raise InvalidSimulationRequestError("Simulation Test Run names must be unique")


SimulationSelection = NamedTests | DefaultSelection | SelectedTestRuns


@dataclass(frozen=True)
class SimulationOptions:
    """Root-independent policy resolved once by Flow composition."""

    trace: bool = False
    timeout_ms: int | None = None
    build_timeout_ms: int | None = None
    custom_metrics: tuple[CustomSimMetric, ...] | None = None

    def __post_init__(self) -> None:
        if self.timeout_ms is not None and self.timeout_ms <= 0:
            raise InvalidSimulationRequestError("Simulation timeout must be positive")
        if self.build_timeout_ms is not None and self.build_timeout_ms <= 0:
            raise InvalidSimulationRequestError("Simulation build timeout must be positive")


@dataclass(frozen=True)
class PreSimEvidence:
    """Outcome of one Project-owned Pre-Sim Commands firing."""

    commands: tuple[str, ...]
    test_names: tuple[str, ...]
    status: PreSimStatus
    elapsed_s: float
    detail: str = ""
    returncode: int | None = None
    stdout_tail: str = ""
    stderr_tail: str = ""


def pre_sim_failure_message(status: PreSimStatus, detail: str = "") -> str:
    """Render one stable diagnostic for a failed Pre-Sim Commands firing."""
    message = f"Pre-Sim Commands failed ({status})"
    return f"{message}: {detail}" if detail else message


@dataclass(frozen=True)
class SimulationArtifactEvidence:
    """A current-attempt artifact validated by shared execution policy."""

    kind: str
    path: str
    size: int
    test_names: tuple[str, ...]
    top_scope: str = ""
    signal_count: int = 0
    total_ticks: int = 0
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class CoverageBuildVariant:
    """Build an ordinary group instrumented for Verilator-native coverage.

    *slot* is the build slot (``coverage`` or ``trace-coverage``), so a coverage
    build and a plain build of one Target never reuse each other's.
    """

    slot: str
    instrumentation: tuple[str, ...]


@dataclass(frozen=True)
class CoverageRunStep:
    """What one coverage Test Run adds to its ordinary launch.

    The raw coverage file's destination is in *plusargs*, or in BOOLEY_COVERAGE_FILE
    of *environment* for a custom C++ main. *environment* also carries
    BOOLEY_COVERAGE_RUN_ID, and BOOLEY_COVERAGE_HOOK_EVIDENCE when the Test Run
    needs Coverage Window evidence.
    """

    plusargs: tuple[str, ...]
    environment: Mapping[str, str]


@dataclass(frozen=True)
class SimulationInfrastructureFailure:
    """An expected execution failure that produced no design verdict."""

    kind: str
    message: str
    missing_executable: str = ""
    detail: str = ""


@dataclass(frozen=True)
class SimulationTestOutcome:
    """Immutable normalized result for one selected Simulation test."""

    name: str
    verdict: SimulationVerdict
    passed: bool
    elapsed_s: float = 0.0
    build_s: float = 0.0
    cycles: int | None = None
    cycle_status: str = "missing"
    custom_metrics: Mapping[str, CustomMetricObservation] = field(default_factory=dict)
    inconclusive: bool = False
    termination: RunTerminationKind = "completed"
    failure_kind: SimulationFailureKind = ""
    simulator_returncode: int | None = None
    reason: str = ""
    sva_errors: int = 0
    error_tail: str = ""
    timed_out: bool = False
    crashed: bool = False
    elab_failed: bool = False
    test_validated: bool = True
    build: BuildOutcome | None = None
    artifacts: tuple[SimulationArtifactEvidence, ...] = ()
    run_log_path: str = ""
    phase_timings_s: Mapping[str, float] = field(default_factory=dict)
    resources: Mapping[str, float | int | None] = field(default_factory=dict)
    #: The Test Run this result observed; ``None`` when setup failed before
    #: the Target's Test Runs were known.
    test_run: TestRun | None = None


@dataclass(frozen=True)
class SimulationTargetOutcome:
    """Immutable aggregate returned by the deep execution seam."""

    target: str
    target_identity: str
    toplevel: str
    eda_tool: str
    passed: bool
    verdict: Literal["pass", "fail", "inconclusive", "error"]
    elapsed_s: float
    tests: tuple[SimulationTestOutcome, ...]
    builds: tuple[BuildOutcome, ...] = ()
    artifacts: tuple[SimulationArtifactEvidence, ...] = ()
    diagnostics: tuple[str, ...] = ()
    infrastructure_failure: SimulationInfrastructureFailure | None = None
    phase_timings_s: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class SimulationPreview:
    """Side-effect-free resolved recipe and commands in execution order."""

    commands: tuple[tuple[str, ...], ...]
    #: Bare Test names of each simulator process, in execution order.
    groups: tuple[tuple[str, ...], ...]
    target_identity: str
    toplevel: str
    eda_tool: str | None
    sources: tuple[str, ...]
    constraints: tuple[str, ...]
    parameters: Mapping[str, object]
    flow_options: Mapping[str, object]
    #: The concrete Test Runs of each simulator process, aligned with ``groups``.
    run_groups: tuple[tuple[TestRun, ...], ...] = ()

    def __post_init__(self) -> None:
        # A preview described by Test names alone stands for unseeded default
        # Test Runs: one per name, or the unnamed invocation for an empty group.
        if not self.run_groups and self.groups:
            derived = tuple(
                tuple(build_test_run(name) for name in group) or (build_test_run(None),)
                for group in self.groups
            )
            object.__setattr__(self, "run_groups", derived)


__all__ = [
    "CoverageBuildVariant",
    "CoverageRunStep",
    "DefaultSelection",
    "InvalidSimulationRequestError",
    "NamedTests",
    "PreSimEvidence",
    "PreSimScopeStoppedError",
    "PreSimStatus",
    "SelectedTestRuns",
    "SimulationArtifactEvidence",
    "SimulationInfrastructureFailure",
    "SimulationOptions",
    "SimulationPreview",
    "SimulationSelection",
    "SimulationTargetOutcome",
    "SimulationTestOutcome",
    "SimulationVerdict",
    "pre_sim_failure_message",
]
