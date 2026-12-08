"""One-attempt adapter for serial native coverage collection and merge."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from booley.core.file_hash import file_sha256_and_size
from booley.core.timefmt import utc_now_rfc3339
from booley.flows.sim.backends.shared import RunTerminationKind, SimulationFailureKind
from booley.flows.sim.coverage_invocation import CoverageTargetPlan
from booley.flows.sim.coverage_sqlite import SQLITE_POINT_STORE_NAME
from booley.flows.sim.coverage_transaction import CoverageTargetOutcome, run_coverage_target
from booley.flows.sim.custom_metrics import CustomSimMetric, deserialize_custom_metrics
from booley.flows.sim.execution.contract import (
    PreSimEvidence,
    SimulationInfrastructureFailure,
    SimulationOptions,
    SimulationTargetOutcome,
    SimulationTestOutcome,
    SimulationVerdict,
)
from booley.flows.sim.live_progress import attempt_scope
from booley.flows.sim.record_layout import COVERAGE_RECORD_DIRECTORY
from booley.flows.sim.runtime_inputs import RuntimeInputBinding
from booley.flows.sim.verilator_coverage import (
    AuthenticatedSimulationExecutionPort,
    SimulationBuildRequest,
    SimulationBuildResult,
    SimulationCommandRequest,
    SimulationCommandResult,
    SimulationExecutionPort,
    SimulationRunRequest,
    SimulationRunResult,
)

from .codec import SimulationRecordIntegrityError
from .coordinator import (
    SerialWorkExecutor,
    WorkExecutionRequest,
    publish_pre_sim_firing,
    simulation_options_from_policy,
)
from .model import BundleBuildAttempt, SimulationResult, frozen_pre_sim_commands
from .run_directory import RunDirectory
from .store_records import (
    BUILD_FAILED_REASON,
    PreparedAttempts,
    VerifiedBundle,
    capture_bundle_evidence,
    claimed_attempt_run_directory,
    link_hook_entries,
    observation_document,
    publish_build_failure,
    publish_private_build_attempt,
    publish_ready,
    record_reference,
    refuse_stopped_pre_sim_scope,
    runtime_input_documents,
    settled_state,
    simulation_result,
    staged_runtime_inputs,
    verified_before_launch,
)


class CoverageAggregateError(RuntimeError):
    """A nested Coverage Record failed with validated Target facts."""

    def __init__(self, message: str, detail: Mapping[str, object]) -> None:
        super().__init__(message)
        self.detail = _endpoint_failure_detail(detail)


def endpoint_collection(status: object) -> object:
    """Name a collector failure with the endpoint's infrastructure vocabulary."""
    return "infrastructure_error" if status == "collector_error" else status


def _endpoint_failure_detail(detail: Mapping[str, object]) -> Mapping[str, object]:
    """Project committed Coverage facts into the endpoint failure vocabulary."""
    validated = {
        **detail,
        "simulation": "fail"
        if detail.get("simulation") == "elab_error"
        else detail.get("simulation"),
        "collection": endpoint_collection(detail.get("collection")),
        "abort_remaining": True,
    }
    validated.pop("coverage_record", None)
    return validated


@dataclass(frozen=True, slots=True)
class _Launch:
    """The verified bundle the collector runs from, with its staged runtime inputs."""

    checked: VerifiedBundle
    bindings: tuple[RuntimeInputBinding, ...]


class _CapturingExecution:
    """Capture the exact collector-built simulator before its first run."""

    def __init__(
        self, delegate: AuthenticatedSimulationExecutionPort, ready: Callable[[float], _Launch]
    ):
        self._delegate = delegate
        self._ready = ready
        self.launch: _Launch | None = None
        self.build_result: SimulationBuildResult | None = None
        self.build_elapsed = 0.0

    def build(self, request: SimulationBuildRequest) -> SimulationBuildResult:
        # The delegate's build slot lease must outlive the image copy below, or another
        # attempt could prune the generation being copied.
        with self._delegate.retaining_build_lease():
            return self._build_and_capture(request)

    def _build_and_capture(self, request: SimulationBuildRequest) -> SimulationBuildResult:
        started = time.monotonic()
        try:
            result = self._delegate.build(request)
        except OSError as exc:
            result = SimulationBuildResult(False, str(exc), infrastructure_error=True)
        self.build_elapsed = time.monotonic() - started
        self.build_result = result
        if result.success:
            try:
                self.launch = self._ready(self.build_elapsed)
            except Exception as exc:
                raise _LaunchCarrierError(str(exc)) from exc
        return result

    def run(self, request: SimulationRunRequest) -> SimulationRunResult:
        return self._delegate.run(request)

    def command(self, request: SimulationCommandRequest) -> SimulationCommandResult:
        return self._delegate.command(request)


def _raise_if_coverage_aborted(
    outcome: CoverageTargetOutcome, build_result: SimulationBuildResult | None
) -> None:
    if not outcome.abort_remaining:
        return
    # A collector failure without its own error reports the simulator build output.
    message = outcome.detail.get("error")
    if message is None and build_result is not None:
        message = build_result.output
    raise CoverageAggregateError(
        str(message or "native coverage collection failed"), outcome.detail
    )


class _LaunchCarrierError(Exception):
    """Carry a record step's failure through the collector without recategorizing it.

    Collection catches ``OSError`` and ``ValueError``, which
    :class:`SimulationRecordIntegrityError` is.
    """


def _publish_hook(request: WorkExecutionRequest, evidence: PreSimEvidence, ordinal: int) -> None:
    try:
        publish_pre_sim_firing(request, evidence, ordinal=ordinal)
    except SimulationRecordIntegrityError as exc:
        raise _LaunchCarrierError(str(exc)) from exc


class CoverageAggregateExecutor(SerialWorkExecutor):
    """Execute one complete Coverage Record as one Simulation Work Item."""

    def __init__(
        self,
        *,
        plans: Mapping[str, CoverageTargetPlan],
        execution_factory: Callable[
            [CoverageTargetPlan, SimulationOptions, tuple[str, ...], str],
            AuthenticatedSimulationExecutionPort,
        ],
        custom_metrics: tuple[CustomSimMetric, ...] | None = None,
    ) -> None:
        self._plans = dict(plans)
        self._execution_factory = execution_factory
        self._custom_metrics = custom_metrics
        self._attempts = PreparedAttempts()

    def prepare_attempt(self, request: WorkExecutionRequest) -> None:
        """Publish the exact coverage attempt before child admission."""
        self._attempts.prepare(request)

    def execute(self, request: WorkExecutionRequest) -> SimulationResult:
        """Bind lifecycle observations to this durable work item's attempt."""
        target = cast(Mapping[str, str], request.manifest.document["target"])
        with attempt_scope(
            target["selector"],
            identity=f"{target['vlnv']}#{target['name']}",
            attempt_id=request.attempt_id,
        ):
            return self._execute_observed(request)

    def _execute_observed(self, request: WorkExecutionRequest) -> SimulationResult:
        """Collect, merge and commit one nested Coverage Record atomically."""
        refuse_stopped_pre_sim_scope(request)
        if request.work_item["kind"] != "coverage_aggregate":
            raise SimulationRecordIntegrityError(
                "coverage aggregate executor received another work-item kind"
            )
        run_directory = self._attempts.take(request)
        started = time.monotonic()
        build_directory, build_attempt = publish_private_build_attempt(request)
        execution = self._execution(request)
        # The run directory claim and runtime inputs last until the collector returns.
        with ExitStack() as stack:
            capturing = _CapturingExecution(
                execution,
                lambda elapsed: _launch_ready(
                    request,
                    (build_directory, build_attempt, elapsed),
                    execution,
                    run_directory,
                    stack,
                ),
            )
            outcome = self._collect(request, capturing)
        if capturing.launch is None:
            return _publish_coverage_build_failure(
                request,
                build_directory,
                build_attempt,
                outcome,
                capturing.build_result,
                capturing.build_elapsed,
            )
        _raise_if_coverage_aborted(outcome, capturing.build_result)
        return _completed_result(request, capturing.launch, outcome, started)

    def _collect(
        self, request: WorkExecutionRequest, execution: SimulationExecutionPort
    ) -> CoverageTargetOutcome:
        target = cast(Mapping[str, str], request.manifest.document["target"])
        identity = f"{target['vlnv']}#{target['name']}"
        try:
            plan = self._plans[identity]
        except KeyError as exc:
            raise SimulationRecordIntegrityError(
                "coverage plan is missing for record Target"
            ) from exc
        origin_invocation = request.bundle_store.root.parents[2]
        nested_plan = replace(plan, invocation_dir=origin_invocation, started_at=utc_now_rfc3339())
        try:
            return run_coverage_target(
                nested_plan,
                execution,
                embedded_root=request.attempt_directory / COVERAGE_RECORD_DIRECTORY,
            )
        except _LaunchCarrierError as exc:
            original = exc.__cause__
            assert original is not None
            raise original from original.__cause__

    def _execution(self, request: WorkExecutionRequest) -> AuthenticatedSimulationExecutionPort:
        target = cast(Mapping[str, str], request.manifest.document["target"])
        identity = f"{target['vlnv']}#{target['name']}"
        try:
            plan = self._plans[identity]
        except KeyError as exc:
            raise SimulationRecordIntegrityError(
                "coverage plan is missing for record Target"
            ) from exc
        workload = cast(Mapping[str, object], request.manifest.document["workload"])
        options = replace(
            simulation_options_from_policy(request.policy, trace=cast(bool, workload["trace"])),
            custom_metrics=self._custom_metrics or None,
        )
        commands = frozen_pre_sim_commands(request.manifest)
        access = cast(str, workload["pre_sim_build_access"])
        execution = self._execution_factory(plan, options, commands, access)
        ordinal = 0

        def publish(evidence: PreSimEvidence) -> None:
            nonlocal ordinal
            ordinal += 1
            _publish_hook(request, evidence, ordinal)

        execution.set_pre_sim_evidence_sink(publish)
        return execution


def _launch_ready(
    request: WorkExecutionRequest,
    build: tuple[Path, BundleBuildAttempt, float],
    execution: AuthenticatedSimulationExecutionPort,
    run_directory: RunDirectory,
    stack: ExitStack,
) -> _Launch:
    """Take the built image through the ordinary record steps and bind runs to it."""
    directory, attempt, elapsed = build
    source_root, paths = execution.authenticated_image()
    workload = cast(Mapping[str, object], request.manifest.document["workload"])
    artifacts = capture_bundle_evidence(paths, source_root, directory, workload)
    # Native coverage records no compiler process, so the Build Result has no evidence.
    result, bundle = publish_ready(request, directory, attempt, artifacts, None, elapsed)
    run_cwd = stack.enter_context(claimed_attempt_run_directory(request, run_directory))
    bindings = stack.enter_context(
        staged_runtime_inputs(request, directory, run_cwd, run_directory)
    )
    checked = verified_before_launch(directory, result, bundle)
    evidence_root = request.attempt_directory / "execution-evidence"
    evidence_root.mkdir(mode=0o700, exist_ok=True)

    def verify_bundle() -> None:
        _verify_or_carry(checked)
        link_hook_entries(request, run_directory.path)

    execution.bind_authenticated_attempt(directory, evidence_root, run_cwd, verify_bundle)
    return _Launch(checked, bindings)


def _verify_or_carry(checked: VerifiedBundle) -> None:
    """Verify the bundle in place before a run, carrying a failure through collection."""
    try:
        checked.verify()
    except SimulationRecordIntegrityError as exc:
        raise _LaunchCarrierError(str(exc)) from exc


def _completed_result(
    request: WorkExecutionRequest, launch: _Launch, outcome: CoverageTargetOutcome, started: float
) -> SimulationResult:
    checked = launch.checked
    verification = checked.after_exit()
    observations = [_coverage_observation(item) for item in _coverage_tests(outcome)]
    return simulation_result(
        request,
        checked.directory,
        checked.result,
        state=settled_state(observations),
        bundle_id=checked.bundle.document["bundle_id"],
        verification=verification,
        observations=observations,
        elapsed=time.monotonic() - started,
        evidence=_coverage_evidence(request, outcome),
        runtime_inputs=runtime_input_documents(request, launch.bindings),
    )


def _publish_coverage_build_failure(
    request: WorkExecutionRequest,
    directory: Path,
    attempt: BundleBuildAttempt,
    outcome: CoverageTargetOutcome,
    build: SimulationBuildResult | None,
    elapsed: float,
) -> SimulationResult:
    if build is None or build.success:
        detail = outcome.detail.get("error") or outcome.detail.get("collection")
        raise SimulationRecordIntegrityError(
            "coverage collection has no authenticated simulator build"
            f" (build={build!r}, detail={detail!r})"
        )
    target = cast(Mapping[str, str], request.manifest.document["target"])
    workload = cast(Mapping[str, object], request.manifest.document["workload"])
    recipe = cast(Mapping[str, object], workload["build_recipe"])
    infrastructure = build.infrastructure_error
    # A blocked Test Run without its own error reads the build output, as in a plain run.
    tests = (
        ()
        if infrastructure
        else tuple(
            _coverage_test_outcome({"error_tail": build.output, **item})
            for item in _coverage_tests(outcome)
        )
    )
    failed = SimulationTargetOutcome(
        target=target["selector"],
        target_identity=f"{target['vlnv']}#{target['name']}",
        toplevel=cast(str, recipe["toplevel"]),
        eda_tool="verilator",
        passed=False,
        verdict="error" if infrastructure else "fail",
        elapsed_s=elapsed,
        tests=tests,
        infrastructure_failure=(
            SimulationInfrastructureFailure(
                "build_transport",
                build.reason or build.output or BUILD_FAILED_REASON,
                detail=build.output,
            )
            if infrastructure
            else None
        ),
    )
    return publish_build_failure(
        request, directory, attempt, failed, elapsed, evidence=_coverage_evidence(request, outcome)
    )


def _coverage_tests(outcome: CoverageTargetOutcome) -> tuple[Mapping[str, object], ...]:
    tests = outcome.detail.get("tests", ())
    if not isinstance(tests, tuple):
        raise SimulationRecordIntegrityError("Coverage Record returned invalid test evidence")
    if not tests:
        raise SimulationRecordIntegrityError("Coverage Record returned no test evidence")
    return cast(tuple[Mapping[str, object], ...], tests)


def _coverage_observation(item: Mapping[str, object]) -> dict[str, object]:
    execution = item.get("execution")
    return observation_document(
        _coverage_test_outcome(item), execution="not_run" if execution == "not_run" else None
    )


def _coverage_test_outcome(item: Mapping[str, object]) -> SimulationTestOutcome:
    name = item.get("name", item.get("test"))
    verdict = item.get("verdict", item.get("simulation_verdict"))
    if (
        not isinstance(name, str)
        or not name
        or verdict not in {"pass", "fail", "timeout", "crash", "inconclusive", "elab_error"}
    ):
        raise SimulationRecordIntegrityError("Coverage Record test evidence is invalid")
    error_tail = item.get("error_tail")
    if not isinstance(error_tail, str):
        error_tail = ""
    # The verdict is checked against the literal set above; the termination, failure kind and
    # Cycle Count are written by this package's collector and are not re-checked on read.
    test = SimulationTestOutcome(
        name=name,
        verdict=cast(SimulationVerdict, verdict),
        passed=verdict == "pass",
        timed_out=verdict == "timeout",
        crashed=verdict == "crash",
        elab_failed=verdict == "elab_error",
        inconclusive=verdict == "inconclusive",
        error_tail=error_tail,
        termination=cast(RunTerminationKind, item.get("termination", "completed")),
        failure_kind=cast(SimulationFailureKind, item.get("failure_kind", "")),
        cycles=cast("int | None", item.get("cycle_count")),
        custom_metrics=deserialize_custom_metrics(item.get("custom_metrics")),
    )
    return test


def _coverage_evidence(
    request: WorkExecutionRequest, outcome: CoverageTargetOutcome
) -> list[dict[str, object]]:
    root = request.attempt_directory / COVERAGE_RECORD_DIRECTORY
    manifest_raw = outcome.coverage_record_path.read_bytes()
    references: list[dict[str, object]] = [
        record_reference(
            outcome.coverage_record_path,
            request.attempt_directory,
            manifest_raw,
            "coverage_record_manifest",
            request.attempt_id,
        )
    ]
    points = root / SQLITE_POINT_STORE_NAME
    if points.is_file():
        digest, size = file_sha256_and_size(points)
        references.append(
            {
                "path": points.relative_to(request.attempt_directory).as_posix(),
                "bytes": size,
                "sha256": f"sha256:{digest}",
                "kind": "coverage_point_store",
                "owner": request.attempt_id,
            }
        )
    return references


__all__ = ["CoverageAggregateError", "CoverageAggregateExecutor", "endpoint_collection"]
