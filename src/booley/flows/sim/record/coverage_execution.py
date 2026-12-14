"""Work-item adapter for serial native coverage collection and merge.

A ``coverage_aggregate`` item builds, runs every Test Run, merges and publishes
one Coverage Record in one attempt. Under the ``coverage-resume`` Feature Flag
each Test Run is a ``coverage_test_run`` item on one shared instrumented build,
and a ``coverage_merge`` item replays the kept runs, in plan order, through the
same collector and Coverage Record transaction as the aggregate.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any, Protocol, cast

from booley.core.atomic_files import atomic_write_once
from booley.core.directories import make_directories
from booley.core.file_hash import file_sha256
from booley.core.timefmt import utc_now_rfc3339
from booley.flows.sim.backends.shared import RunTerminationKind, SimulationFailureKind
from booley.flows.sim.build_session import SimulationBuildSlotError
from booley.flows.sim.coverage_invocation import CoverageTargetPlan
from booley.flows.sim.coverage_json import FrozenJson, content_digest
from booley.flows.sim.coverage_record import CoverageFinding, CoverageRun
from booley.flows.sim.coverage_sqlite import SQLITE_POINT_STORE_NAME
from booley.flows.sim.coverage_transaction import (
    CoverageTargetOutcome,
    coverage_test_projection,
    project_coverage_abort,
    run_coverage_target,
)
from booley.flows.sim.custom_metrics import (
    CustomSimMetric,
    deserialize_custom_metrics,
    serialize_custom_metrics,
)
from booley.flows.sim.execution.contract import (
    PreSimEvidence,
    SimulationOptions,
    SimulationTestOutcome,
    SimulationVerdict,
)
from booley.flows.sim.record_files import record_reference
from booley.flows.sim.record_layout import COVERAGE_RECORD_DIRECTORY
from booley.flows.sim.runtime_inputs import RuntimeInputBinding
from booley.flows.sim.verilator_coverage import (
    PINNED_VERILATOR,
    AuthenticatedSimulationExecutionPort,
    CollectedTestRun,
    CoverageCollectionRequest,
    CoverageCollectionResult,
    SimulationBuildRequest,
    SimulationBuildResult,
    SimulationCommandRequest,
    SimulationCommandResult,
    SimulationExecutionPort,
    SimulationRunRequest,
    SimulationRunResult,
    build_collection,
    collect_aborted_snapshot,
    collect_test_run,
    not_run_test_run,
)

from .bundle import BundleVerificationCache, verify_bundle_in_place
from .checkpoint import CheckpointRecovery, recover_simulation_checkpoint
from .codec import SimulationRecordIntegrityError, canonical_json_bytes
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
    RecoveredSharedBuild,
    SettledSharedBuild,
    SharedBuildFailure,
    SharedBuildMemo,
    SharedReadyBundle,
    VerifiedBundle,
    blocked_shared_result,
    capture_build_execution,
    capture_bundle_evidence,
    claimed_attempt_run_directory,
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
    verified_before_launch,
)

_KEPT_RUN_DIRECTORY = "coverage-test-run"
_KEPT_RUN_DOCUMENT = "kept-run.json"
_MISSING_REASON_BYTES = 256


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
        self,
        delegate: AuthenticatedSimulationExecutionPort,
        ready: Callable[[float], _Launch],
        *,
        require_pinned: bool = False,
    ):
        self._delegate = delegate
        self._ready = ready
        self._require_pinned = require_pinned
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
        should_capture = result.success and (
            not self._require_pinned or result.collector == PINNED_VERILATOR
        )
        if should_capture:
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


@contextmanager
def _carried_failures() -> Iterator[None]:
    """Raise a record step's failure that crossed the collector as itself."""
    try:
        yield
    except _LaunchCarrierError as exc:
        original = exc.__cause__
        assert original is not None
        raise original from original.__cause__


def _pre_sim_sink(request: WorkExecutionRequest) -> Callable[[PreSimEvidence], None]:
    """Publish each Pre-Sim Commands firing of *request*'s attempt, numbered from one."""
    ordinal = 0

    def publish(evidence: PreSimEvidence) -> None:
        nonlocal ordinal
        ordinal += 1
        try:
            publish_pre_sim_firing(request, evidence, ordinal=ordinal)
        except SimulationRecordIntegrityError as exc:
            raise _LaunchCarrierError(str(exc)) from exc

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


def _executable_paths(bundle_root: Path, bundle: SimulatorBundle) -> tuple[Path, ...]:
    return tuple(
        bundle_root / str(item["path"])
        for item in cast(tuple[Mapping[str, object], ...], bundle.document["artifacts"])
        if item["kind"] == "simulator_executable"
    )


def _kept_test_run_builds(
    manifest: SimulationRecordManifest, recovery: CheckpointRecovery
) -> _KeptBuildExpectations:
    items = cast(tuple[Mapping[str, object], ...], manifest.document["work_items"])
    test_runs = {item["work_item_id"] for item in items if item["kind"] == "coverage_test_run"}
    bundle_ids: set[str] = set()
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
    if len(bundle_ids) > 1 or (bundle_ids and has_blocked):
        raise CoverageBundleVerificationError(
            "kept Test Run results disagree on Simulator Bundle identity"
        )
    return _KeptBuildExpectations(has_kept, frozenset(bundle_ids), has_blocked)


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


def _verify_ready_coverage_bind(
    directory: Path,
    bundle: SimulatorBundle,
    build_execution: Mapping[str, object] | None,
    manifest: SimulationRecordManifest,
    bind_check: Callable[
        [Path, tuple[Path, ...], Mapping[str, object], bool], SimulationBuildResult
    ]
    | None,
) -> None:
    executable_paths = _executable_paths(directory, bundle)
    if not executable_paths:
        raise CoverageBundleVerificationError(
            "recovered coverage build has no simulator executable"
        )
    if bind_check is None:
        return
    assert build_execution is not None
    trace = cast(bool, cast(Mapping[str, object], manifest.document["workload"])["trace"])
    try:
        build_result = bind_check(directory, executable_paths, build_execution, trace)
    except SimulationBuildSlotError as exc:
        raise CoverageBundleVerificationError(str(exc)) from exc
    if not build_result.success or build_result.collector != PINNED_VERILATOR:
        _, message = _collector_unavailable_detail(build_result)
        raise CoverageCollectorUnavailableError(
            f"{message} Fix the Verilator environment and resume again."
        )


class _SharedBuildRecoveryStore(Protocol):
    """Structural view of ``SimulatorBundleStore.recover_shared_build``."""

    def recover_shared_build(
        self, build_variant_id: str, producer_invocation_id: int | None
    ) -> RecoveredSharedBuild | None: ...


def verify_resumed_coverage_bundle(
    store: _SharedBuildRecoveryStore,
    manifest: SimulationRecordManifest,
    recovery: CheckpointRecovery,
    *,
    bind_check: Callable[
        [Path, tuple[Path, ...], Mapping[str, object], bool], SimulationBuildResult
    ]
    | None = None,
) -> None:
    """Verify a resumed per-Test-Run coverage record's original build before executing."""
    items = cast(tuple[Mapping[str, object], ...], manifest.document["work_items"])
    merges = {item["work_item_id"] for item in items if item["kind"] == "coverage_merge"}
    if any(item.work_item_id in merges and item.state != "pending" for item in recovery.items):
        raise CoverageBundleVerificationError(
            "an interrupted or completed coverage merge cannot be redone yet"
        )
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
        verify_bundle_in_place(
            recovered.bundle, recovered.result, recovered.directory, BundleVerificationCache()
        )
    except SimulationRecordIntegrityError as exc:
        raise CoverageBundleVerificationError(str(exc)) from exc
    _validate_recovered_ready_bundle(
        manifest, variant_id, recovered.bundle, recovered.result, kept
    )
    _verify_ready_coverage_bind(
        recovered.directory, recovered.bundle, recovered.build_execution, manifest, bind_check
    )


class _StaticBuildExecution:
    """Return one pre-computed build result so ``build_collection`` formats its failure."""

    def __init__(self, build_result: SimulationBuildResult) -> None:
        self._build_result = build_result

    def build(self, request: SimulationBuildRequest) -> SimulationBuildResult:
        del request
        return self._build_result

    def run(self, request: SimulationRunRequest) -> SimulationRunResult:
        del request
        raise AssertionError("static build execution never runs tests")

    def command(self, request: SimulationCommandRequest) -> SimulationCommandResult:
        del request
        raise AssertionError("static build execution never runs commands")


@dataclass(frozen=True, slots=True)
class _KeptRun:
    """One committed Test Run as the merge replays it: its kept document and files."""

    root: Path
    document: Mapping[str, Any]


class CoverageAggregateExecutor(RecordWorkExecutor):
    """Execute one complete Coverage Record as one Simulation Work Item."""

    _supported_kinds = frozenset({"coverage_aggregate", "coverage_test_run", "coverage_merge"})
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
        kind = request.work_item["kind"]
        if kind == "coverage_aggregate":
            return self._execute_observed(request, run_directory)
        if kind == "coverage_test_run":
            return self._execute_test_run(request, run_directory)
        return self._execute_merge(request)

    def _execute_observed(
        self, request: WorkExecutionRequest, run_directory: RunDirectory
    ) -> SimulationResult:
        """Collect, merge and commit one nested Coverage Record atomically."""
        started = time.monotonic()
        build_directory, build_attempt = publish_shared_build_attempt(request)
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

    def _execute_test_run(
        self, request: WorkExecutionRequest, run_directory: RunDirectory
    ) -> SimulationResult:
        """Run one Test Run on the record's shared build and keep what it left."""
        started = time.monotonic()
        settled = self._shared_build(request)
        if settled.failure is not None:
            return blocked_shared_result(request, settled.failure, time.monotonic() - started)
        ready = settled.ready
        assert ready is not None, "a build that did not fail is ready"
        index = cast(int, request.work_item["ordinal"]) + 1
        collection = replace(
            self._collection_request(request),
            artifact_root=request.attempt_directory / _KEPT_RUN_DIRECTORY,
        )
        ready.state.execution.set_pre_sim_evidence_sink(_pre_sim_sink(request))
        with ExitStack() as stack:
            launch = _bind_attempt(
                request,
                (ready.directory, ready.result, ready.bundle, ready.verification_cache),
                ready.state.execution,
                run_directory,
                stack,
            )
            ran = _run_test(collection, ready.state.execution, index)
            verification = launch.checked.after_exit()
        if ran[2] is None or ran[2].infrastructure_error:
            self._abort_on_test_run_infrastructure(request, ready, index, ran)
        return _test_run_result(request, launch.checked, ran, (launch, verification), started)

    def _abort_on_test_run_infrastructure(
        self,
        request: WorkExecutionRequest,
        ready: SharedReadyBundle[_CoverageBuildState],
        aborted_index: int,
        ran: _Ran,
    ) -> None:
        recovery = recover_simulation_checkpoint(
            request.bundle_store.root.parent / "simulation.json"
        )
        committed_indices, replay_kept = _committed_runs_for_abort(
            request, recovery, ready.bundle.document["bundle_id"]
        )
        run, kept_doc, _ = ran
        replay_kept[run.test_run] = _KeptRun(
            request.attempt_directory / _KEPT_RUN_DIRECTORY, {"test_run": run.test_run, **kept_doc}
        )
        with (
            _carried_failures(),
            tempfile.TemporaryDirectory(
                dir=request.attempt_directory, prefix=".abort-projection-"
            ) as temp_dir,
        ):
            temp_root = Path(temp_dir)
            snapshot = collect_aborted_snapshot(
                replace(self._collection_request(request), artifact_root=temp_root),
                _ReplayExecution(ready.state.execution, ready.state.build, replay_kept, temp_root),
                committed_indices=committed_indices,
                aborted_index=aborted_index,
            )
        self._raise_coverage_abort(request, snapshot, ready.state.build)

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
                cross_invocation=True,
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
        _validate_recovered_ready_bundle(
            request.manifest, variant_id, base.bundle, base.result, kept
        )
        executable_paths = _executable_paths(base.directory, base.bundle)
        execution = self._execution(request)
        trace = cast(bool, request_workload(request)["trace"])
        try:
            build_result = execution.bind_recovered_bundle(
                base.directory, executable_paths, base.build_execution, trace=trace
            )
        except SimulationBuildSlotError as exc:
            raise CoverageBundleVerificationError(str(exc)) from exc
        if not build_result.success or build_result.collector != PINNED_VERILATOR:
            self._abort_on_recovered_collector_failure(
                request, base, recovery, kept, execution, build_result
            )
        return base.with_state(_CoverageBuildState(execution, build_result))

    def _abort_on_recovered_collector_failure(
        self,
        request: WorkExecutionRequest,
        base: SharedReadyBundle[None],
        recovery: CheckpointRecovery,
        kept: _KeptBuildExpectations,
        execution: AuthenticatedSimulationExecutionPort,
        build_result: SimulationBuildResult,
    ) -> None:
        if not kept.has_kept_results:
            _, failure = build_collection(
                self._collection_request(request), _StaticBuildExecution(build_result)
            )
            assert failure is not None
            self._raise_coverage_abort(request, failure, build_result)
        code, message = _collector_unavailable_detail(build_result)
        committed_indices, replay_kept = _committed_runs_for_abort(
            request, recovery, base.bundle.document["bundle_id"]
        )
        with (
            _carried_failures(),
            tempfile.TemporaryDirectory(
                dir=request.attempt_directory, prefix=".abort-projection-"
            ) as temp_dir,
        ):
            temp_root = Path(temp_dir)
            snapshot = collect_aborted_snapshot(
                replace(self._collection_request(request), artifact_root=temp_root),
                _ReplayExecution(execution, build_result, replay_kept, temp_root),
                committed_indices=committed_indices,
                aborted_index=None,
                abort_message=message,
                abort_code=code,
            )
        self._raise_coverage_abort(request, snapshot, build_result)

    def _build_shared(
        self, request: WorkExecutionRequest, kept: _KeptBuildExpectations
    ) -> SharedReadyBundle[_CoverageBuildState] | SharedBuildFailure:
        if kept.has_kept_results or request.work_item["kind"] == "coverage_merge":
            raise CoverageBundleVerificationError(
                "original instrumented Simulator Bundle is missing; cannot resume without rebuilding"
            )
        execution = self._execution(request)
        directory, attempt = publish_shared_build_attempt(request)
        captured_doc: list[Mapping[str, object]] = []
        capturing = _CapturingExecution(
            execution,
            lambda elapsed: _capture_shared_coverage_ready(
                request, directory, attempt, execution, elapsed, captured_doc
            ),
            require_pinned=True,
        )
        with _carried_failures():
            _, failure = build_collection(self._collection_request(request), capturing)
        build = capturing.build_result
        if build is None:
            detail = failure.findings[-1].message if failure is not None else None
            raise SimulationRecordIntegrityError(
                f"coverage collection has no authenticated simulator build (detail={detail!r})"
            )
        if failure is not None and failure.infrastructure_error:
            self._raise_coverage_abort(request, failure, build)
        if capturing.launch is None:
            return publish_shared_build_failure(
                request,
                directory,
                attempt,
                _coverage_build_failure(build, include_raw_output_tail=True),
                capturing.build_elapsed,
            )
        checked = capturing.launch.checked
        return SharedReadyBundle(
            checked.directory,
            checked.result,
            checked.bundle,
            captured_doc[0],
            _CoverageBuildState(execution, build),
            verification_cache=checked.cache,
        )

    def _execute_merge(self, request: WorkExecutionRequest) -> SimulationResult:
        """Merge every kept Test Run once, in plan order, as the aggregate merges its runs."""
        started = time.monotonic()
        settled = self._shared_build(request)
        kept, grades, provenance = _kept_test_runs(request, settled)
        root = request.attempt_directory / COVERAGE_RECORD_DIRECTORY
        if settled.failure is not None:
            raw_tail = settled.failure.raw_output_tail
            assert raw_tail is not None
            replay_build = SimulationBuildResult(False, raw_tail, output_is_tail=True)
            replay_exec = self._execution(request)
            directory, build_result, bundle_id = (
                settled.failure.directory,
                settled.failure.result,
                None,
            )
        else:
            assert settled.ready is not None, "a build that did not fail is ready"
            replay_build = settled.ready.state.build
            replay_exec = settled.ready.state.execution
            directory, build_result = settled.ready.directory, settled.ready.result
            bundle_id = settled.ready.bundle.document["bundle_id"]
        outcome = self._collect(
            request,
            _ReplayExecution(replay_exec, replay_build, kept, root),
            run_provenance=provenance,
        )
        if settled.failure is None:
            _raise_if_coverage_aborted(outcome, replay_build)
        evidence, errors = _coverage_evidence_and_errors(request, outcome)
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
            # The Test Runs carry the verdicts; the merge's grade is the aggregate of theirs.
            grade=aggregate_grade(grades, complete=True),
        )

    def _collect(
        self,
        request: WorkExecutionRequest,
        execution: SimulationExecutionPort,
        *,
        run_provenance: Mapping[str, Mapping[str, FrozenJson]] | None = None,
    ) -> CoverageTargetOutcome:
        origin_invocation = request.bundle_store.root.parents[2]
        nested_plan = replace(
            self._plan(request), invocation_dir=origin_invocation, started_at=utc_now_rfc3339()
        )
        with _carried_failures():
            return run_coverage_target(
                nested_plan,
                execution,
                embedded_root=request.attempt_directory / COVERAGE_RECORD_DIRECTORY,
                run_provenance=run_provenance,
            )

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
) -> _Launch:
    source_root, paths = execution.authenticated_image()
    build_execution = execution.build_recovery_document()
    captured_doc.append(build_execution)
    execution_ref = capture_build_execution(
        directory, cast(str, attempt.document["build_attempt_id"]), build_execution
    )
    artifacts = capture_bundle_evidence(paths, source_root, directory, request_workload(request))
    result, bundle = publish_ready_build_result(
        request, directory, attempt, artifacts, execution_ref, elapsed
    )
    return _Launch(verified_before_launch(directory, result, bundle), ())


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
    result, bundle = publish_ready_build_result(
        request, directory, attempt, artifacts, None, elapsed
    )
    return _bind_attempt(
        request, (directory, result, bundle, None), execution, run_directory, stack
    )


def _bind_attempt(
    request: WorkExecutionRequest,
    built: tuple[Path, BundleBuildResult, SimulatorBundle, BundleVerificationCache | None],
    execution: AuthenticatedSimulationExecutionPort,
    run_directory: RunDirectory,
    stack: ExitStack,
) -> _Launch:
    """Run *request*'s attempt from the built bundle, in its own run directory."""
    directory, result, bundle, cache = built
    run_cwd = stack.enter_context(claimed_attempt_run_directory(request, run_directory))
    bindings = stack.enter_context(
        staged_runtime_inputs(request, directory, run_cwd, run_directory)
    )
    checked = verified_before_launch(directory, result, bundle, cache)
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
    evidence, errors = _coverage_evidence_and_errors(request, outcome)
    return simulation_result(
        request,
        checked.directory,
        checked.result,
        state=settled_state(observations),
        bundle_id=checked.bundle.document["bundle_id"],
        verification=verification,
        observations=observations,
        elapsed=time.monotonic() - started,
        evidence=evidence,
        runtime_inputs=runtime_input_documents(request, launch.bindings),
        error_diagnostics=errors,
    )


def _coverage_build_failure(
    build: SimulationBuildResult, *, include_raw_output_tail: bool = False
) -> BuildFailureInfo:
    if build.infrastructure_error:
        message = build.reason or build.output or BUILD_FAILED_REASON
        detail = build.output or message
        return BuildFailureInfo(
            infrastructure=True,
            build_detail=detail,
            observation_detail=detail,
            code="build_transport",
            message=message,
        )
    if include_raw_output_tail:
        detail = build.output.rstrip()[-1536:] or BUILD_FAILED_REASON
        return BuildFailureInfo(
            infrastructure=False,
            build_detail=detail,
            observation_detail=detail,
            raw_output_tail=build.output.strip()[-1000:],
        )
    detail = build.output or BUILD_FAILED_REASON
    return BuildFailureInfo(infrastructure=False, build_detail=detail, observation_detail=detail)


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
    failure = publish_shared_build_failure(
        request, directory, attempt, _coverage_build_failure(build), elapsed
    )
    return blocked_shared_result(
        request, failure, elapsed, evidence=_coverage_evidence_and_errors(request, outcome)[0]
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


def _coverage_evidence_and_errors(
    request: WorkExecutionRequest, outcome: CoverageTargetOutcome
) -> tuple[list[dict[str, object]], tuple[dict[str, str], ...]]:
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
        references.append(
            record_reference(
                points, request.attempt_directory, None, "coverage_point_store", request.attempt_id
            )
        )
    return references, _coverage_error_diagnostics(manifest_raw)


def _coverage_error_diagnostics(manifest_raw: bytes) -> tuple[dict[str, str], ...]:
    document: object = json.loads(manifest_raw.decode("utf-8"))
    collection = document.get("collection") if isinstance(document, Mapping) else None
    if not isinstance(collection, Mapping) or collection.get("status") == "complete":
        return ()
    status = str(collection.get("status") or "error")
    raw_diagnostics = collection.get("diagnostics")
    errors = tuple(
        {
            "code": str(item["code"]),
            "pointer": str(item.get("pointer", "")),
            "message": str(item["message"]),
        }
        for item in (raw_diagnostics if isinstance(raw_diagnostics, list) else ())
        if isinstance(item, Mapping) and "code" in item and "message" in item
    )
    return errors or (
        {
            "code": "coverage_record_error",
            "pointer": "/collection",
            "message": f"Coverage Record {status}",
        },
    )


_Ran = tuple[CoverageRun, Mapping[str, object], CollectedTestRun | None]


class _RecordingExecution:
    """Pass one Test Run to the shared execution, remembering what the merge replays."""

    def __init__(self, delegate: SimulationExecutionPort) -> None:
        self._delegate = delegate
        self.request: SimulationRunRequest | None = None
        self.result: SimulationRunResult | None = None

    def build(self, request: SimulationBuildRequest) -> SimulationBuildResult:
        del request
        raise AssertionError("a Test Run item runs on the record's shared build")

    def run(self, request: SimulationRunRequest) -> SimulationRunResult:
        self.request = request
        self.result = self._delegate.run(request)
        return self.result

    def command(self, request: SimulationCommandRequest) -> SimulationCommandResult:
        return self._delegate.command(request)


def _run_test(
    collection: CoverageCollectionRequest, execution: SimulationExecutionPort, index: int
) -> _Ran:
    """Run the *index*-th Test Run; its run, the document the merge replays, and what it left."""
    recording = _RecordingExecution(execution)
    try:
        with _carried_failures():
            collected = collect_test_run(collection, recording, index)
    except OSError as exc:
        # The aggregate's collection aborts at this run; the merge replays the same error.
        return not_run_test_run(collection, index), {"error": str(exc)}, None
    assert recording.result is not None, "a collected Test Run ran"
    files = (
        {
            path.relative_to(collection.artifact_root).as_posix(): f"sha256:{file_sha256(path)}"
            for path in (recording.request.raw_path, recording.request.hook_evidence_path)
            if path is not None and path.is_file()
        }
        if recording.request is not None
        else {}
    )
    kept = {"result": _run_result_document(recording.result), "files": files}
    return collected.run, kept, collected


def _test_run_result(
    request: WorkExecutionRequest,
    ready: VerifiedBundle,
    ran: _Ran,
    launched: tuple[_Launch, dict[str, object]] | None,
    started: float,
) -> SimulationResult:
    """Keep a Test Run's replay document and commit its one observation."""
    run, kept, collected = ran
    raw = canonical_json_bytes({"test_run": run.test_run, **kept})
    path = request.attempt_directory / _KEPT_RUN_DIRECTORY / _KEPT_RUN_DOCUMENT
    make_directories(path.parent)
    atomic_write_once(path, raw)
    reference = record_reference(
        path, request.attempt_directory, raw, "coverage_test_run", request.attempt_id
    )
    assert collected is not None, "infrastructure aborts raise before committing a Test Run"
    artifact = collected.artifact
    reference.update(
        native_sha256=None if artifact is None else artifact.sha256,
        missing_reason=_missing_reason(collected),
    )
    observations = [_coverage_observation(coverage_test_projection(run))]
    return simulation_result(
        request,
        ready.directory,
        ready.result,
        state=settled_state(observations),
        bundle_id=ready.bundle.document["bundle_id"],
        verification=None if launched is None else launched[1],
        observations=observations,
        elapsed=time.monotonic() - started,
        evidence=[reference],
        runtime_inputs=None
        if launched is None
        else runtime_input_documents(request, launched[0].bindings),
    )


def _missing_reason(collected: CollectedTestRun) -> str | None:
    """Why a Test Run left no usable native coverage data; ``None`` when it did."""
    if collected.artifact is not None and collected.artifact.state == "fresh_queryable":
        return None
    if collected.findings:
        reason = f"{collected.findings[0].code}: {collected.findings[0].message}"
    else:
        reason = "no native coverage database"
    return reason.encode("utf-8")[:_MISSING_REASON_BYTES].decode("utf-8", errors="ignore")


def _load_kept_run_document(
    request: WorkExecutionRequest,
    work_item_id: str,
    result: Mapping[str, object],
    reference: Mapping[str, object],
) -> _KeptRun:
    directory = coverage_attempt_directory(request.bundle_store, work_item_id, result)
    raw = (directory / cast(str, reference["path"])).read_bytes()
    if content_digest(raw) != reference["sha256"]:
        raise SimulationRecordIntegrityError(f"kept Test Run data of {work_item_id} changed")
    document = json.loads(raw)
    return _KeptRun(directory / _KEPT_RUN_DIRECTORY, document)


def _committed_runs_for_abort(
    request: WorkExecutionRequest, recovery: CheckpointRecovery, bundle_id: object
) -> tuple[list[int], dict[str, _KeptRun]]:
    items = cast(tuple[Mapping[str, object], ...], request.manifest.document["work_items"])
    ordinals = {
        cast(str, item["work_item_id"]): cast(int, item["ordinal"]) + 1
        for item in items
        if item["kind"] == "coverage_test_run"
    }
    committed_indices: list[int] = []
    kept: dict[str, _KeptRun] = {}
    for item in recovery.items:
        if item.work_item_id not in ordinals or item.state != "complete" or item.result is None:
            continue
        evidence = cast(tuple[Mapping[str, object], ...], item.result["evidence"])
        reference = next(
            (entry for entry in evidence if entry["kind"] == "coverage_test_run"), None
        )
        if reference is None:
            raise CoverageBundleVerificationError(
                "recovered ready Simulator Bundle disagrees with blocked Test Run results"
            )
        if item.result.get("bundle_id") != bundle_id:
            raise CoverageBundleVerificationError("coverage merge never merges two builds' data")
        loaded = _load_kept_run_document(request, item.work_item_id, item.result, reference)
        kept[cast(str, loaded.document["test_run"])] = loaded
        committed_indices.append(ordinals[item.work_item_id])
    return committed_indices, kept


def _kept_test_runs(
    request: WorkExecutionRequest, settled: SettledSharedBuild[_CoverageBuildState]
) -> tuple[dict[str, _KeptRun], list[str], dict[str, dict[str, FrozenJson]]]:
    """Every Test Run's kept document, grade, and producing-invocation provenance."""
    recovery = recover_simulation_checkpoint(request.bundle_store.root.parent / "simulation.json")
    items = cast(tuple[Mapping[str, object], ...], request.manifest.document["work_items"])
    test_runs = {item["work_item_id"] for item in items if item["kind"] == "coverage_test_run"}
    bundle_id = None if settled.ready is None else settled.ready.bundle.document["bundle_id"]
    kept: dict[str, _KeptRun] = {}
    grades: list[str] = []
    provenance: dict[str, dict[str, FrozenJson]] = {}
    for item in recovery.items:
        if item.work_item_id not in test_runs:
            continue
        result = item.result
        if item.state != "complete" or result is None:
            raise SimulationRecordIntegrityError(
                f"coverage merge has no result of {item.work_item_id}"
            )
        grades.append(cast(str, result["grade"]))
        evidence = cast(tuple[Mapping[str, object], ...], result["evidence"])
        reference = next(
            (entry for entry in evidence if entry["kind"] == "coverage_test_run"), None
        )
        if reference is None:
            if bundle_id is not None:
                raise CoverageBundleVerificationError(
                    "recovered ready Simulator Bundle disagrees with blocked Test Run results"
                )
            continue  # blocked by the failed build: nothing ran
        if result["bundle_id"] != bundle_id:
            raise CoverageBundleVerificationError("coverage merge never merges two builds' data")
        loaded = _load_kept_run_document(request, item.work_item_id, result, reference)
        test_run = cast(str, loaded.document["test_run"])
        kept[test_run] = loaded
        provenance[test_run] = {
            "producer_invocation_id": cast(int, result["producer_invocation_id"]),
            "attempt_id": cast(str, result["attempt_id"]),
        }
    return kept, grades, provenance


class _ReplayExecution:
    """Hand the collector each kept Test Run instead of running it again."""

    def __init__(
        self,
        execution: AuthenticatedSimulationExecutionPort,
        build: SimulationBuildResult,
        kept: Mapping[str, _KeptRun],
        root: Path,
    ) -> None:
        self._execution = execution
        self._build = build
        self._kept = kept
        self._root = root

    def build(self, request: SimulationBuildRequest) -> SimulationBuildResult:
        del request  # the merge replays the record's one build
        return self._build

    def run(self, request: SimulationRunRequest) -> SimulationRunResult:
        kept = self._kept[request.test.run_name]
        if "result" not in kept.document:
            raise OSError(kept.document["error"])
        for relative, digest in cast(Mapping[str, str], kept.document["files"]).items():
            source = kept.root / relative
            if f"sha256:{file_sha256(source)}" != digest:
                error = SimulationRecordIntegrityError(f"kept coverage data changed: {source}")
                raise _LaunchCarrierError(str(error)) from error
            make_directories((self._root / relative).parent)
            shutil.copyfile(source, self._root / relative)
        return _run_result(kept.document["result"])

    def command(self, request: SimulationCommandRequest) -> SimulationCommandResult:
        return self._execution.command(request)


def _run_result_document(result: SimulationRunResult) -> dict[str, object]:
    document: dict[str, object] = {
        item.name: getattr(result, item.name) for item in fields(result)
    }
    document.update(
        pre_sim=None if result.pre_sim is None else asdict(result.pre_sim),
        diagnostics=[asdict(finding) for finding in result.diagnostics],
        custom_metrics=serialize_custom_metrics(result.custom_metrics),
    )
    return document


def _run_result(document: Mapping[str, Any]) -> SimulationRunResult:
    pre_sim = document["pre_sim"]
    return SimulationRunResult(
        **{
            **document,
            "pre_sim": None
            if pre_sim is None
            else PreSimEvidence(
                **{
                    **pre_sim,
                    "commands": tuple(pre_sim["commands"]),
                    "test_names": tuple(pre_sim["test_names"]),
                }
            ),
            "diagnostics": tuple(CoverageFinding(**item) for item in document["diagnostics"]),
            "custom_metrics": deserialize_custom_metrics(document["custom_metrics"]),
        }
    )


__all__ = [
    "CoverageAggregateError",
    "CoverageAggregateExecutor",
    "endpoint_collection",
    "verify_resumed_coverage_bundle",
]
