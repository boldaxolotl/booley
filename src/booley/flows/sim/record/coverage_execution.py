"""Work-item adapter for serial native coverage collection and merge.

Each Test Run is a ``coverage_test_run`` item on one shared instrumented build; it commits
the Coverage Record row its process produced, and its raw data stays where it wrote it. A
``coverage_merge`` item builds the Coverage Record from the committed rows and raw data, in
plan order, and publishes it with hard links to the raw files.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast

from booley.core.timefmt import utc_now_rfc3339
from booley.flows.sim.backends.shared import RunTerminationKind, SimulationFailureKind
from booley.flows.sim.build_session import (
    SimulationBuildLeaseStoppedError,
    SimulationBuildLeaseTimeoutError,
    SimulationBuildSlotError,
)
from booley.flows.sim.coverage_invocation import CoverageTargetPlan
from booley.flows.sim.coverage_json import FrozenJson, content_digest
from booley.flows.sim.coverage_point_query_contract import CoverageRecordMetadata
from booley.flows.sim.coverage_provenance import (
    CoverageSourceDriftError,
    validate_coverage_sources,
)
from booley.flows.sim.coverage_record import (
    CoverageArtifact,
    decode_run_evidence,
    encode_run_evidence,
)
from booley.flows.sim.coverage_sqlite import SQLITE_POINT_STORE_NAME
from booley.flows.sim.coverage_transaction import (
    CoverageTargetOutcome,
    coverage_test_projection,
    project_coverage_abort,
    publish_coverage_target,
)
from booley.flows.sim.custom_metrics import CustomSimMetric, deserialize_custom_metrics
from booley.flows.sim.execution.contract import (
    PreSimEvidence,
    SimulationOptions,
    SimulationTestOutcome,
    SimulationVerdict,
)
from booley.flows.sim.execution.freshness import ArtifactValidationError, validate_fresh_artifact
from booley.flows.sim.live_progress import observe_stage
from booley.flows.sim.record_files import known_record_reference
from booley.flows.sim.record_layout import COVERAGE_RECORD_DIRECTORY
from booley.flows.sim.runtime_inputs import RuntimeInputBinding
from booley.flows.sim.verilator_coverage import (
    PINNED_VERILATOR,
    AuthenticatedSimulationExecutionPort,
    CollectedTestRun,
    CoverageCollectionRequest,
    CoverageCollectionResult,
    SimulationBuildResult,
    aborted_collection,
    assemble_collection,
    collect_test_run,
    coverage_build_request,
    coverage_build_warning_hint,
    coverage_run_id,
    failed_build_collection,
    not_run_test_run,
)

from .bundle import recorded_generation, verify_build_record, verify_pinned_image
from .checkpoint import CheckpointRecovery, recover_simulation_checkpoint
from .codec import SimulationRecordIntegrityError, validate_relative_path
from .coordinator import WorkExecutionRequest, coverage_attempt_directory, publish_pre_sim_firing
from .model import (
    BundleBuildAttempt,
    BundleBuildResult,
    SimulationRecordManifest,
    SimulationResult,
    SimulatorBundle,
    aggregate_grade,
    frozen_pre_sim_commands,
)
from .run_directory import RunDirectory
from .store_records import (
    BUILD_FAILED_REASON,
    BuildFailureInfo,
    CoverageBundleVerificationError,
    RecordWorkExecutor,
    SettledSharedBuild,
    SharedBuildFailure,
    SharedBuildMemo,
    SharedBuildRecoveryStore,
    SharedReadyBundle,
    blocked_shared_result,
    capture_build_execution,
    claimed_attempt_run_directory,
    hashed_bundle_evidence,
    link_hook_entries,
    observation_document,
    publish_ready_build_result,
    publish_shared_build_attempt,
    publish_shared_build_failure,
    recovered_shared_failure,
    request_workload,
    runtime_input_documents,
    settled_state,
    simulation_result,
    staged_runtime_inputs,
)

_KEPT_RUN_DIRECTORY = "coverage-test-run"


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


def _source_drift_refusal(plan: CoverageTargetPlan) -> None:
    """Refuse a coverage Job whose Target changed between Preflight and its build."""
    try:
        validate_coverage_sources(plan)
    except CoverageSourceDriftError as exc:
        raise CoverageAggregateError(
            str(exc),
            {
                "target": plan.handle.selector,
                "passed": None,
                "simulation": "not_run",
                "collection": "infrastructure_error",
                "evaluation": "not_requested" if plan.criterion is None else "blocked",
                "changed_source": exc.path,
            },
        ) from exc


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


def _pre_sim_sink(request: WorkExecutionRequest) -> Callable[[PreSimEvidence], None]:
    """Publish each Pre-Sim Commands firing of *request*'s attempt, numbered from one."""
    ordinal = 0

    def publish(evidence: PreSimEvidence) -> None:
        nonlocal ordinal
        ordinal += 1
        publish_pre_sim_firing(request, evidence, ordinal=ordinal)

    return publish


@dataclass(frozen=True, slots=True)
class _CoverageBuildState:
    """Executor-specific launch state attached to a coverage :class:`SharedReadyBundle`."""

    execution: AuthenticatedSimulationExecutionPort
    build: SimulationBuildResult


@dataclass(frozen=True, slots=True)
class _KeptBuildExpectations:
    """What committed ``coverage_test_run`` results in ``simulation.json`` require of the build."""

    has_kept_results: bool
    kept_bundle_ids: frozenset[str]
    has_blocked_results: bool
    #: The ``(generation, build_identity_key)`` of each kept ran result; ``None`` records none.
    kept_generations: frozenset[tuple[str, str] | None] = frozenset()


def _launch_paths(bundle: SimulatorBundle) -> tuple[str, ...]:
    """The inventory paths a launch executes, relative to the build root."""
    return tuple(
        str(item["path"])
        for item in cast(tuple[Mapping[str, object], ...], bundle.document["artifacts"])
        if item["kind"] != "runtime_input"
    )


def _kept_test_run_builds(
    manifest: SimulationRecordManifest, recovery: CheckpointRecovery
) -> _KeptBuildExpectations:
    items = cast(tuple[Mapping[str, object], ...], manifest.document["work_items"])
    test_runs = {item["work_item_id"] for item in items if item["kind"] == "coverage_test_run"}
    bundle_ids: set[str] = set()
    generations: set[tuple[str, str] | None] = set()
    has_kept = False
    has_blocked = False
    for item in recovery.items:
        if item.work_item_id not in test_runs or item.state != "complete" or item.result is None:
            continue
        has_kept = True
        bid = item.result.get("bundle_id")
        if bid is None:
            has_blocked = True
        else:
            bundle_ids.add(cast(str, bid))
            generations.add(recorded_generation(item.result))
    if len(bundle_ids) > 1 or (bundle_ids and has_blocked):
        raise CoverageBundleVerificationError(
            "kept Test Run results disagree on Simulator Bundle identity"
        )
    return _KeptBuildExpectations(
        has_kept, frozenset(bundle_ids), has_blocked, frozenset(generations)
    )


def _validate_recovered_ready_bundle(
    manifest: SimulationRecordManifest,
    variant_id: str,
    bundle: SimulatorBundle,
    result: BundleBuildResult,
    kept: _KeptBuildExpectations,
) -> None:
    binding = cast(Mapping[str, object], result.document["bundle"])
    if (
        bundle.document["simulation_record_id"] != manifest.document["simulation_record_id"]
        or bundle.document["build_variant_id"] != variant_id
        or bundle.document["bundle_id"] != binding["bundle_id"]
    ):
        raise CoverageBundleVerificationError(
            "recovered Simulator Bundle identity disagrees with manifest"
        )
    if kept.has_blocked_results:
        raise CoverageBundleVerificationError(
            "recovered ready Simulator Bundle disagrees with blocked Test Run results"
        )
    if kept.kept_bundle_ids and bundle.document["bundle_id"] not in kept.kept_bundle_ids:
        raise CoverageBundleVerificationError(
            "recovered Simulator Bundle disagrees with kept Test Run results"
        )
    recorded = recorded_generation(result.document)
    if recorded is None:
        raise CoverageBundleVerificationError(
            "coverage build records no build generation; it was written before Booley pinned builds"
        )
    if None in kept.kept_generations:
        raise CoverageBundleVerificationError("kept Test Run results record no build generation")
    if kept.kept_generations - {recorded}:
        raise CoverageBundleVerificationError(
            "kept Test Run results disagree with the build generation"
        )


def _validate_recovered_design_failure(
    failure: SharedBuildFailure, kept: _KeptBuildExpectations
) -> None:
    if failure.raw_output_tail is None:
        raise CoverageBundleVerificationError(
            "recovered coverage build failure lacks raw_output_tail evidence"
        )
    if kept.kept_bundle_ids:
        raise CoverageBundleVerificationError(
            "original instrumented Simulator Bundle is missing; only a failed build exists"
        )


class CoverageCollectorUnavailableError(RuntimeError):
    """The pinned Verilator collector is unavailable or mismatched on resume."""


def _collector_unavailable_detail(build_result: SimulationBuildResult) -> tuple[str, str]:
    if not build_result.success:
        detail = build_result.output.strip() or "Verilator collector is unavailable."
        return "COV_INFRASTRUCTURE_ERROR", detail
    return (
        "COV_VERILATOR_IDENTITY_MISMATCH",
        "Coverage collection requires the exact pinned stable Verilator identity.",
    )


def _verify_build_execution_success(build_execution: Mapping[str, object] | None) -> None:
    if build_execution is None:
        raise CoverageBundleVerificationError(
            "build result lacks simulation_build_execution evidence"
        )
    process = build_execution.get("process")
    build = build_execution.get("build")
    if (
        not isinstance(process, Mapping)
        or not isinstance(build, Mapping)
        or build.get("verdict") != "pass"
        or process.get("returncode") != 0
        or bool(process.get("timed_out"))
    ):
        raise CoverageBundleVerificationError("recovered bundle evidence is not successful")


def _verify_ready_coverage_bind(
    bundle: SimulatorBundle,
    build_execution: Mapping[str, object] | None,
    collector_check: Callable[[], SimulationBuildResult] | None,
) -> None:
    if not _launch_paths(bundle):
        raise CoverageBundleVerificationError(
            "recovered coverage build has no simulator executable"
        )
    _verify_build_execution_success(build_execution)
    if collector_check is None:
        return
    build_result = collector_check()
    if not build_result.success or build_result.collector != PINNED_VERILATOR:
        _, message = _collector_unavailable_detail(build_result)
        raise CoverageCollectorUnavailableError(
            f"{message} Fix the Verilator environment and resume again."
        )


def _verify_pinned_build(
    bundle: SimulatorBundle,
    result: BundleBuildResult,
    pinned_root: Callable[[Mapping[str, str]], Path],
) -> None:
    """Check once that the pinned generation still holds the recorded launch image."""
    identity = recorded_generation(result.document)
    assert identity is not None, "a validated ready build records its generation"
    try:
        root = pinned_root({"generation": identity[0], "build_identity_key": identity[1]})
        verify_pinned_image(bundle, root)
    except (SimulationBuildSlotError, SimulationRecordIntegrityError) as exc:
        raise CoverageBundleVerificationError(str(exc)) from exc


def verify_resumed_coverage_bundle(
    store: SharedBuildRecoveryStore,
    manifest: SimulationRecordManifest,
    recovery: CheckpointRecovery,
    *,
    collector_check: Callable[[], SimulationBuildResult] | None = None,
    pinned_root: Callable[[Mapping[str, str]], Path],
) -> None:
    """Verify a resumed per-Test-Run coverage record's original build before executing.

    *pinned_root* finds the build root of a recorded generation; with work left to run, the
    launch image and runtime inputs there are hashed once against the record.
    """
    items = cast(tuple[Mapping[str, object], ...], manifest.document["work_items"])
    kept = _kept_test_run_builds(manifest, recovery)
    variant_id = cast(str, items[0]["build_variant_id"])
    try:
        recovered = store.recover_shared_build(variant_id, None)
    except SimulationRecordIntegrityError as exc:
        raise CoverageBundleVerificationError(str(exc)) from exc
    if recovered is None:
        if kept.has_kept_results:
            raise CoverageBundleVerificationError(
                "original instrumented Simulator Bundle is missing; cannot resume without rebuilding"
            )
        return
    if recovered.result.document["state"] == "design_failure":
        try:
            failure = recovered_shared_failure(recovered.directory, recovered.result)
        except SimulationRecordIntegrityError as exc:
            raise CoverageBundleVerificationError(str(exc)) from exc
        _validate_recovered_design_failure(failure, kept)
        return
    assert recovered.bundle is not None
    try:
        verify_build_record(recovered.result, recovered.directory)
    except SimulationRecordIntegrityError as exc:
        raise CoverageBundleVerificationError(str(exc)) from exc
    _validate_recovered_ready_bundle(
        manifest, variant_id, recovered.bundle, recovered.result, kept
    )
    has_work = bool(recovery.pending or recovery.interrupted)
    _verify_ready_coverage_bind(
        recovered.bundle, recovered.build_execution, collector_check if has_work else None
    )
    if has_work:
        _verify_pinned_build(recovered.bundle, recovered.result, pinned_root)


@dataclass(frozen=True, slots=True)
class _KeptRun:
    """One Test Run as the merge builds from it: its row, its raw files' root and its result."""

    root: Path
    collected: CollectedTestRun
    result: Mapping[str, object] = field(default_factory=dict)


class CoverageAggregateExecutor(RecordWorkExecutor):
    """Execute per-Test-Run coverage items and their final merge item."""

    _supported_kinds = frozenset({"coverage_test_run", "coverage_merge"})
    _unsupported_kind_message = "coverage executor received another work-item kind"

    def __init__(
        self,
        *,
        plans: Mapping[str, CoverageTargetPlan],
        execution_factory: Callable[
            [CoverageTargetPlan, SimulationOptions, tuple[str, ...]],
            AuthenticatedSimulationExecutionPort,
        ],
        custom_metrics: tuple[CustomSimMetric, ...] | None = None,
    ) -> None:
        super().__init__(custom_metrics=custom_metrics)
        self._plans = dict(plans)
        self._execution_factory = execution_factory
        self._shared: SharedBuildMemo[_CoverageBuildState] = SharedBuildMemo()

    def _execute_item(
        self, request: WorkExecutionRequest, run_directory: RunDirectory
    ) -> SimulationResult:
        if request.work_item["kind"] == "coverage_test_run":
            return self._execute_test_run(request, run_directory)
        return self._execute_merge(request)

    def _execute_test_run(
        self, request: WorkExecutionRequest, run_directory: RunDirectory
    ) -> SimulationResult:
        """Run one Test Run on the record's shared build and commit what it left."""
        started = time.monotonic()
        settled = self._shared_build(request)
        if settled.failure is not None:
            return blocked_shared_result(
                request, settled.failure, time.monotonic() - started, grade="error"
            )
        ready = settled.ready
        assert ready is not None, "a build that did not fail is ready"
        index = cast(int, request.work_item["ordinal"]) + 1
        collection = replace(
            self._collection_request(request),
            artifact_root=request.attempt_directory / _KEPT_RUN_DIRECTORY,
        )
        ready.state.execution.set_pre_sim_evidence_sink(_pre_sim_sink(request))
        with ExitStack() as stack:
            bindings = _bind_attempt(request, ready, run_directory, stack)
            try:
                collected = collect_test_run(collection, ready.state.execution, index)
            except OSError as exc:
                # The aggregate's collection aborts at this run.
                collected = CollectedTestRun(
                    not_run_test_run(collection, index),
                    infrastructure_error=True,
                    infrastructure_detail=str(exc),
                )
        if collected.infrastructure_error:
            self._abort_on_test_run_infrastructure(
                request, ready, index, _KeptRun(collection.artifact_root, collected)
            )
        return _test_run_result(request, ready, collected, bindings, started)

    def _abort_on_test_run_infrastructure(
        self,
        request: WorkExecutionRequest,
        ready: SharedReadyBundle[_CoverageBuildState],
        aborted_index: int,
        aborted: _KeptRun,
    ) -> None:
        recovery = recover_simulation_checkpoint(
            request.bundle_store.root.parent / "simulation.json"
        )
        runs = self._kept_runs(request, recovery, ready.bundle.document["bundle_id"])
        runs[aborted_index] = aborted
        self._abort_collection(request, ready.state.build, runs)

    def _abort_collection(
        self,
        request: WorkExecutionRequest,
        build: SimulationBuildResult,
        runs: Mapping[int, _KeptRun],
        *,
        message: str = "infrastructure error",
        code: str = "COV_INFRASTRUCTURE_ERROR",
    ) -> None:
        """Raise the aborted collection of *runs*, in frozen plan order."""
        roots = {
            artifact.id: kept.root
            for kept in runs.values()
            for artifact in (kept.collected.artifact, kept.collected.hook_artifact)
            if artifact is not None
        }
        snapshot = aborted_collection(
            self._collection_request(request),
            {index: kept.collected for index, kept in runs.items()},
            lambda artifact: _kept_bytes(roots[artifact.id], artifact),
            message=message,
            code=code,
        )
        self._raise_coverage_abort(request, snapshot, build)

    def _raise_coverage_abort(
        self,
        request: WorkExecutionRequest,
        result: CoverageCollectionResult,
        build: SimulationBuildResult | None,
    ) -> None:
        origin_invocation = request.bundle_store.root.parents[2]
        nested_plan = replace(
            self._plan(request), invocation_dir=origin_invocation, started_at=utc_now_rfc3339()
        )
        outcome = project_coverage_abort(nested_plan, result)
        _raise_if_coverage_aborted(outcome, build)

    def _shared_build(
        self, request: WorkExecutionRequest
    ) -> SettledSharedBuild[_CoverageBuildState]:
        """Settle the record's shared instrumented build through the unified memo."""
        variant_id = cast(str, request.work_item["build_variant_id"])
        kept_cache: list[tuple[CheckpointRecovery, _KeptBuildExpectations]] = []
        in_build = False

        def _kept_state() -> tuple[CheckpointRecovery, _KeptBuildExpectations]:
            if not kept_cache:
                recovery = recover_simulation_checkpoint(
                    request.bundle_store.root.parent / "simulation.json"
                )
                kept_cache.append((recovery, _kept_test_run_builds(request.manifest, recovery)))
            return kept_cache[0]

        def _build() -> SharedReadyBundle[_CoverageBuildState] | SharedBuildFailure:
            nonlocal in_build
            _, kept = _kept_state()
            in_build = True
            return self._build_shared(request, kept)

        try:
            return self._shared.settle(
                request,
                build=_build,
                recover=lambda base: self._recover_shared_coverage(
                    request, variant_id, base, *_kept_state()
                ),
                validate_failure=lambda failure: _validate_recovered_design_failure(
                    failure, _kept_state()[1]
                ),
            )
        except CoverageBundleVerificationError:
            raise
        except SimulationRecordIntegrityError as exc:
            if in_build:
                raise
            raise CoverageBundleVerificationError(str(exc)) from exc

    def _recover_shared_coverage(
        self,
        request: WorkExecutionRequest,
        variant_id: str,
        base: SharedReadyBundle[None],
        recovery: CheckpointRecovery,
        kept: _KeptBuildExpectations,
    ) -> SharedReadyBundle[_CoverageBuildState]:
        verify_build_record(base.result, base.directory)
        _validate_recovered_ready_bundle(
            request.manifest, variant_id, base.bundle, base.result, kept
        )
        identity = recorded_generation(base.result.document)
        assert identity is not None, "a validated ready build records its generation"
        execution = self._execution(request)
        trace = cast(bool, request_workload(request)["trace"])
        try:
            build_result = execution.bind_pinned_generation(
                {"generation": identity[0], "build_identity_key": identity[1]},
                _launch_paths(base.bundle),
                base.build_execution,
                trace=trace,
            )
        except (SimulationBuildLeaseTimeoutError, SimulationBuildLeaseStoppedError):
            raise
        except SimulationBuildSlotError as exc:
            raise CoverageBundleVerificationError(str(exc)) from exc
        if not build_result.success or build_result.collector != PINNED_VERILATOR:
            self._abort_on_recovered_collector_failure(request, base, recovery, build_result)
        return base.with_state(_CoverageBuildState(execution, build_result))

    def _abort_on_recovered_collector_failure(
        self,
        request: WorkExecutionRequest,
        base: SharedReadyBundle[None],
        recovery: CheckpointRecovery,
        build_result: SimulationBuildResult,
    ) -> None:
        code, message = _collector_unavailable_detail(build_result)
        runs = self._kept_runs(request, recovery, base.bundle.document["bundle_id"])
        self._abort_collection(request, build_result, runs, message=message, code=code)

    def _build_shared(
        self, request: WorkExecutionRequest, kept: _KeptBuildExpectations
    ) -> SharedReadyBundle[_CoverageBuildState] | SharedBuildFailure:
        if kept.has_kept_results or request.work_item["kind"] == "coverage_merge":
            raise CoverageBundleVerificationError(
                "original instrumented Simulator Bundle is missing; cannot resume without rebuilding"
            )
        execution = self._execution(request)
        directory, attempt = publish_shared_build_attempt(request)
        collection = self._collection_request(request)
        captured_doc: list[Mapping[str, object]] = []
        ready: tuple[BundleBuildResult, SimulatorBundle] | None = None
        # The build slot's lease must outlive the hashing and pinning below, or another
        # attempt could prune the generation being pinned.
        with execution.retaining_build_lease():
            _source_drift_refusal(self._plan(request))
            started = time.monotonic()
            try:
                build = execution.build(coverage_build_request(collection))
            except OSError as exc:
                build = SimulationBuildResult(False, str(exc), infrastructure_error=True)
            # Whatever the build's verdict, it must have compiled what Preflight fingerprinted.
            _source_drift_refusal(self._plan(request))
            elapsed = time.monotonic() - started
            failure = failed_build_collection(collection, build)
            if failure is None:
                ready = _capture_shared_coverage_ready(
                    request, directory, attempt, execution, elapsed, captured_doc
                )
        if ready is not None:
            result, bundle = ready
            return SharedReadyBundle(
                directory, result, bundle, captured_doc[0], _CoverageBuildState(execution, build)
            )
        assert failure is not None
        if failure.infrastructure_error:
            self._raise_coverage_abort(request, failure, build)
        return publish_shared_build_failure(
            request, directory, attempt, _coverage_build_failure(build), elapsed
        )

    def _execute_merge(self, request: WorkExecutionRequest) -> SimulationResult:
        """Build the Coverage Record once from every kept Test Run, in plan order."""
        started = time.monotonic()
        settled = self._shared_build(request)
        recovery = recover_simulation_checkpoint(
            request.bundle_store.root.parent / "simulation.json"
        )
        ready = settled.ready
        bundle_id = None if ready is None else ready.bundle.document["bundle_id"]
        kept = self._kept_runs(request, recovery, bundle_id, merge=True)
        request.bundle_store.discard_prior_attempt_subtrees(
            request.attempt_directory, COVERAGE_RECORD_DIRECTORY
        )
        collection = self._collection_request(request)
        sources: dict[str, Path] = {}
        if ready is None:
            assert settled.failure is not None
            build = SimulationBuildResult(
                False,
                cast(str, settled.failure.raw_output_tail),
                output_is_tail=True,
                warning_hint=settled.failure.warning_hint,
            )
            result = failed_build_collection(collection, build)
            assert result is not None, "a failed build has a failed collection"
            directory, build_result = settled.failure.directory, settled.failure.result
        else:
            build = ready.state.build
            observe_stage(self._plan(request).handle.selector, "postprocessing")
            result = _assemble_kept_runs(collection, kept, sources)
            directory, build_result = ready.directory, ready.result
        outcome = self._publish_record(request, result, sources, kept)
        if ready is not None:
            _raise_if_coverage_aborted(outcome, build)
        if outcome.metadata is None:
            raise CoverageAggregateError(
                str(outcome.detail.get("error") or "Coverage Record was not published"),
                outcome.detail,
            )
        if request.coverage_published is not None:
            request.coverage_published(outcome.metadata)
        evidence, errors = _coverage_evidence_and_errors(request, outcome.metadata)
        grades = [cast(str, run.result["grade"]) for run in kept.values()]
        return simulation_result(
            request,
            directory,
            build_result,
            state=settled_state([]),
            bundle_id=bundle_id,
            verification=None,
            observations=[],
            elapsed=time.monotonic() - started,
            evidence=evidence,
            error_diagnostics=errors,
            # Coverage build failures grade as error regardless of earlier item grades.
            grade="error" if ready is None else aggregate_grade(grades, complete=True),
        )

    def _publish_record(
        self,
        request: WorkExecutionRequest,
        result: CoverageCollectionResult,
        sources: Mapping[str, Path],
        kept: Mapping[int, _KeptRun],
    ) -> CoverageTargetOutcome:
        origin_invocation = request.bundle_store.root.parents[2]
        nested_plan = replace(
            self._plan(request), invocation_dir=origin_invocation, started_at=utc_now_rfc3339()
        )
        provenance = {
            run.collected.run.test_run: {
                "producer_invocation_id": cast(int, run.result["producer_invocation_id"]),
                "attempt_id": cast(str, run.result["attempt_id"]),
            }
            for run in kept.values()
        }
        return publish_coverage_target(
            nested_plan,
            result,
            embedded_root=request.attempt_directory / COVERAGE_RECORD_DIRECTORY,
            artifact_sources=sources,
            run_provenance=provenance,
        )

    def _kept_runs(
        self,
        request: WorkExecutionRequest,
        recovery: CheckpointRecovery,
        bundle_id: object,
        *,
        merge: bool = False,
    ) -> dict[int, _KeptRun]:
        """Each committed Test Run's kept row by its 1-based index, in plan order.

        A row of another build than *bundle_id* is refused: a coverage merge never mixes two
        builds' data. With *merge*, every Test Run must be complete.
        """
        items = cast(tuple[Mapping[str, object], ...], request.manifest.document["work_items"])
        indices = {
            cast(str, item["work_item_id"]): cast(int, item["ordinal"]) + 1
            for item in items
            if item["kind"] == "coverage_test_run"
        }
        collection = self._collection_request(request)
        kept: dict[int, _KeptRun] = {}
        for item in recovery.items:
            if item.work_item_id not in indices:
                continue
            result = item.result
            if item.state != "complete" or result is None:
                if merge:
                    raise SimulationRecordIntegrityError(
                        f"coverage merge has no result of {item.work_item_id}"
                    )
                continue
            evidence = cast(tuple[Mapping[str, object], ...], result["evidence"])
            row = next((entry for entry in evidence if entry["kind"] == "coverage_test_run"), None)
            if row is None:
                if bundle_id is not None:
                    raise CoverageBundleVerificationError(
                        "recovered ready Simulator Bundle disagrees with blocked Test Run results"
                    )
                continue  # blocked by the failed build: nothing ran
            if result.get("bundle_id") != bundle_id:
                raise CoverageBundleVerificationError(
                    "coverage merge never merges two builds' data"
                )
            index = indices[item.work_item_id]
            directory = coverage_attempt_directory(request.bundle_store, item.work_item_id, result)
            kept[index] = _KeptRun(
                directory / _KEPT_RUN_DIRECTORY, _decoded_row(collection, index, row), result
            )
        return dict(sorted(kept.items()))

    def _plan(self, request: WorkExecutionRequest) -> CoverageTargetPlan:
        target = cast(Mapping[str, str], request.manifest.document["target"])
        identity = f"{target['vlnv']}#{target['name']}"
        try:
            return self._plans[identity]
        except KeyError as exc:
            raise SimulationRecordIntegrityError(
                "coverage plan is missing for record Target"
            ) from exc

    def _collection_request(self, request: WorkExecutionRequest) -> CoverageCollectionRequest:
        collection = self._plan(request).collection_request
        assert collection is not None, "a planned coverage Target has a collection request"
        return collection

    def _execution(self, request: WorkExecutionRequest) -> AuthenticatedSimulationExecutionPort:
        options = self.simulation_options(request)
        commands = frozen_pre_sim_commands(request.manifest)
        execution = self._execution_factory(self._plan(request), options, commands)
        execution.set_pre_sim_evidence_sink(_pre_sim_sink(request))
        return execution


def _capture_shared_coverage_ready(
    request: WorkExecutionRequest,
    directory: Path,
    attempt: BundleBuildAttempt,
    execution: AuthenticatedSimulationExecutionPort,
    elapsed: float,
    captured_doc: list[Mapping[str, object]],
) -> tuple[BundleBuildResult, SimulatorBundle]:
    source_root, paths = execution.authenticated_image()
    build_execution = execution.build_recovery_document()
    captured_doc.append(build_execution)
    execution_ref = capture_build_execution(
        directory, cast(str, attempt.document["build_attempt_id"]), build_execution
    )
    artifacts = hashed_bundle_evidence(paths, source_root, request_workload(request))
    return publish_ready_build_result(
        request,
        directory,
        attempt,
        artifacts,
        execution_ref,
        elapsed,
        # After the hashing, which refuses a build that authorized no image.
        generation=execution.pin_generation(directory),
    )


def _bind_attempt(
    request: WorkExecutionRequest,
    ready: SharedReadyBundle[_CoverageBuildState],
    run_directory: RunDirectory,
    stack: ExitStack,
) -> tuple[RuntimeInputBinding, ...]:
    """Run *request*'s attempt from the pinned build, in its own run directory."""
    execution = ready.state.execution
    build_root, _ = execution.authenticated_image()
    run_cwd = stack.enter_context(claimed_attempt_run_directory(request, run_directory))
    bindings = stack.enter_context(
        staged_runtime_inputs(request, build_root, run_cwd, run_directory)
    )
    evidence_root = request.attempt_directory / "execution-evidence"
    evidence_root.mkdir(mode=0o700, exist_ok=True)
    execution.bind_attempt(
        evidence_root, run_cwd, lambda: link_hook_entries(request, run_directory.path)
    )
    return bindings


def _coverage_build_failure(build: SimulationBuildResult) -> BuildFailureInfo:
    detail = build.output.rstrip()[-1536:] or BUILD_FAILED_REASON
    warning_hint = build.warning_hint or coverage_build_warning_hint(build.output)
    return BuildFailureInfo(
        infrastructure=False,
        build_detail=detail,
        observation_detail=detail,
        raw_output_tail=build.output.strip()[-1000:],
        warning_hint=warning_hint,
    )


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


def _coverage_evidence_and_errors(
    request: WorkExecutionRequest, metadata: CoverageRecordMetadata
) -> tuple[list[dict[str, object]], tuple[dict[str, str], ...]]:
    """The evidence rows of the published record, from the metadata its publisher returned."""
    summary = metadata.summary
    assert summary is not None and summary.point_store is not None
    root = request.attempt_directory / COVERAGE_RECORD_DIRECTORY
    references = [
        known_record_reference(
            root / "coverage.json",
            request.attempt_directory,
            summary.manifest_bytes,
            summary.manifest_sha256,
            "coverage_record_manifest",
            request.attempt_id,
        ),
        known_record_reference(
            root / SQLITE_POINT_STORE_NAME,
            request.attempt_directory,
            summary.point_store.bytes,
            summary.point_store.sha256,
            "coverage_point_store",
            request.attempt_id,
        ),
    ]
    return references, _coverage_error_diagnostics(metadata.collection)


def _coverage_error_diagnostics(
    collection: Mapping[str, FrozenJson],
) -> tuple[dict[str, str], ...]:
    if collection.get("status") == "complete":
        return ()
    status = str(collection.get("status") or "error")
    raw_diagnostics = collection.get("diagnostics")
    errors = tuple(
        {
            "code": str(item["code"]),
            "pointer": str(item.get("pointer", "")),
            "message": str(item["message"]),
        }
        for item in (raw_diagnostics if isinstance(raw_diagnostics, tuple) else ())
        if isinstance(item, Mapping) and "code" in item and "message" in item
    )
    return errors or (
        {
            "code": "coverage_record_error",
            "pointer": "/collection",
            "message": f"Coverage Record {status}",
        },
    )


def _test_run_result(
    request: WorkExecutionRequest,
    ready: SharedReadyBundle[_CoverageBuildState],
    collected: CollectedTestRun,
    bindings: tuple[RuntimeInputBinding, ...],
    started: float,
) -> SimulationResult:
    """Commit a Test Run's Coverage Record row and its one observation.

    The row holds the run, its raw and hook artifacts with their digests, and the findings
    that say why a database is missing or unusable.
    """
    artifacts = tuple(
        artifact
        for artifact in (collected.artifact, collected.hook_artifact)
        if artifact is not None
    )
    row = {
        "kind": "coverage_test_run",
        "owner": request.attempt_id,
        **encode_run_evidence(collected.run, artifacts, collected.findings),
    }
    observations = [_coverage_observation(coverage_test_projection(collected.run))]
    return simulation_result(
        request,
        ready.directory,
        ready.result,
        state=settled_state(observations),
        bundle_id=ready.bundle.document["bundle_id"],
        verification=None,
        observations=observations,
        elapsed=time.monotonic() - started,
        evidence=[row],
        runtime_inputs=runtime_input_documents(request, bindings),
    )


def _decoded_row(
    collection: CoverageCollectionRequest, index: int, row: Mapping[str, object]
) -> CollectedTestRun:
    """The Test Run a committed row records, checked against the frozen plan's *index*-th run."""
    try:
        run, artifacts, findings = decode_run_evidence(row)
        for artifact in artifacts:
            validate_relative_path(artifact.path)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise SimulationRecordIntegrityError(f"kept Test Run {index} does not decode") from exc
    if run.id != coverage_run_id(collection, index):
        raise SimulationRecordIntegrityError(f"kept Test Run {index} is another run's row")
    return CollectedTestRun(
        run,
        next((item for item in artifacts if item.kind == "raw_native"), None),
        findings,
        next((item for item in artifacts if item.kind == "coverage_hook_evidence"), None),
    )


def _kept_bytes(root: Path, artifact: CoverageArtifact) -> bytes:
    """Read a kept file once, checked to be inside *root*, regular, and its committed digest."""
    source = root / artifact.path
    try:
        data = validate_fresh_artifact(source, roots=(root,), before=None).path.read_bytes()
    except ArtifactValidationError as exc:
        raise SimulationRecordIntegrityError(f"kept coverage data changed: {source}") from exc
    except OSError as exc:
        raise SimulationRecordIntegrityError(
            f"cannot read kept coverage data: {source}: {exc}"
        ) from exc
    if content_digest(data) != artifact.sha256:
        raise SimulationRecordIntegrityError(f"kept coverage data changed: {source}")
    return data


def _assemble_kept_runs(
    collection: CoverageCollectionRequest, kept: Mapping[int, _KeptRun], sources: dict[str, Path]
) -> CoverageCollectionResult:
    """Build the collection from the kept runs, filling *sources* with their files' paths.

    Raw data is verified as it is parsed; every other kept file is verified here, so nothing
    is linked unverified.
    """
    roots: dict[str, Path] = {}
    for run in kept.values():
        raw, hook = run.collected.artifact, run.collected.hook_artifact
        for artifact in (raw, hook):
            if artifact is not None:
                roots[artifact.id] = run.root
                sources[artifact.path] = run.root / artifact.path
        if hook is not None:
            _kept_bytes(run.root, hook)
        if raw is not None and raw.state != "fresh_queryable":
            _kept_bytes(run.root, raw)
    return assemble_collection(
        collection,
        [run.collected for run in kept.values()],
        lambda artifact: _kept_bytes(roots[artifact.id], artifact),
    )


__all__ = [
    "CoverageAggregateError",
    "CoverageAggregateExecutor",
    "CoverageCollectorUnavailableError",
    "endpoint_collection",
    "verify_resumed_coverage_bundle",
]
