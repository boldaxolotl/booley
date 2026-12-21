"""Bundle-store persistence, bundle verification, and document builders for Simulation Records."""

from __future__ import annotations

import json
import os
import stat
import threading
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Generic, Protocol, TypeVar, cast

from booley.core.boundary import BoundaryError, as_str
from booley.core.directories import make_directories
from booley.core.file_hash import file_sha256_and_size
from booley.core.timefmt import utc_now_rfc3339
from booley.flows.sim import faults
from booley.flows.sim.backends.cocotb_results import decode_results_payload, reconcile
from booley.flows.sim.build import BuildOutcome, build_output_tail
from booley.flows.sim.config import resolve_trace_files
from booley.flows.sim.coverage_json import content_digest
from booley.flows.sim.custom_metrics import CustomSimMetric, serialize_custom_metrics
from booley.flows.sim.execution.contract import (
    PreSimScopeStoppedError,
    SimulationArtifactEvidence,
    SimulationOptions,
    SimulationTargetOutcome,
    SimulationTestOutcome,
)
from booley.flows.sim.live_progress import attempt_scope
from booley.flows.sim.record.bundle import BundleVerificationCache, verify_bundle_in_place
from booley.flows.sim.record_files import create_immutable, document_digest, record_reference
from booley.flows.sim.runtime_inputs import (
    RuntimeInputBinding,
    RuntimeInputError,
    materialize_simulation_record_runtime_inputs,
    safe_runtime_relative,
)
from booley.runtime.endpoint_execution import work_item_oom_kill_reason
from booley.runtime.supervised_execution import current_supervised_execution

from .codec import (
    MAX_COMMAND_BYTES,
    MAX_DETAIL_BYTES,
    RECORD_MAX_BYTES,
    RESULT_SCHEMA,
    SimulationRecordIntegrityError,
    canonical_json_bytes,
    encode_bundle_build_attempt,
    encode_bundle_build_result,
    encode_simulator_bundle,
    reads_simulation_record_documents,
)
from .coordinator import WorkExecutionRequest
from .manifest_view import SimulationRecordManifestView
from .model import (
    AssertionObservation,
    BundleBuildAttempt,
    BundleBuildResult,
    ExecutionObservation,
    FailureClass,
    FrozenJson,
    FunctionalObservation,
    SimulationAttempt,
    SimulationResult,
    SimulatorBundle,
    frozen_pre_sim_commands,
    grade_observations,
)
from .own_run_directory import (
    OwnRunDirectory,
    OwnRunDirectoryError,
    declared_trace_pattern,
    own_run_directory,
    plans_own_run_directory,
)
from .planning import manifest_digest
from .run_directory import (
    RunDirectory,
    claimed_run_directory,
    expand_run_directory,
    require_run_directory_outside,
    target_run_key,
)
from .test_run_binding import observation_test_runs
from .test_run_files import TRACE_VALIDATION_CODE, TRACE_WARNING_CODE

#: The failure text of a build that reported neither a reason nor any output.
BUILD_FAILED_REASON = "build failed"
#: Where a build directory keeps its Simulator Bundle manifest.
_BUNDLE_MANIFEST_PATH = "evidence/bundle.json"
# Bundle artifacts are read-only; only the simulator executable stays executable.
_READ_ONLY = stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
_ARTIFACT_MODES = {
    "simulator_executable": _READ_ONLY | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH,
    "shared_library": _READ_ONLY,
    "runtime_data": _READ_ONLY,
    "runtime_input": _READ_ONLY,
}


_StateT = TypeVar("_StateT")
_NextStateT = TypeVar("_NextStateT")


class CoverageBundleVerificationError(SimulationRecordIntegrityError):
    """A resumed coverage Simulation Record's original Simulator Bundle failed verification."""


@dataclass(frozen=True, slots=True)
class SharedBuildFailure:
    """Cached or recovered failure of a shared variant build."""

    directory: Path
    result: BundleBuildResult
    failure_class: FailureClass
    detail: str
    raw_output_tail: str | None = None
    warning_hint: str | None = None


@dataclass(frozen=True, slots=True)
class SharedReadyBundle(Generic[_StateT]):
    """One verified ready Simulator Bundle paired with executor-specific launch state."""

    directory: Path
    result: BundleBuildResult
    bundle: SimulatorBundle
    build_execution: Mapping[str, object]
    state: _StateT
    verification_cache: BundleVerificationCache | None = None

    def with_state(self, state: _NextStateT) -> SharedReadyBundle[_NextStateT]:
        """Attach executor-specific launch state to this verified bundle."""
        return SharedReadyBundle(
            self.directory,
            self.result,
            self.bundle,
            self.build_execution,
            state,
            verification_cache=self.verification_cache,
        )


@dataclass(frozen=True, slots=True)
class SettledSharedBuild(Generic[_StateT]):
    """Outcome of settling a shared build variant through :class:`SharedBuildMemo`."""

    ready: SharedReadyBundle[_StateT] | None = None
    failure: SharedBuildFailure | None = None
    fresh: bool = False


class RecoveredSharedBuild(Protocol):
    """Structural view of ``SharedBuildRecovery`` without importing ``bundle_store``."""

    @property
    def directory(self) -> Path: ...

    @property
    def result(self) -> BundleBuildResult: ...

    @property
    def bundle(self) -> SimulatorBundle | None: ...

    @property
    def build_execution(self) -> Mapping[str, object] | None: ...


class SharedBuildMemo(Generic[_StateT]):
    """Single per-record, per-variant shared-build memo for all Simulation Record executors."""

    def __init__(self) -> None:
        self._ready: dict[tuple[Path, str, int], SharedReadyBundle[_StateT]] = {}
        self._failure: dict[tuple[Path, str, int], SharedBuildFailure] = {}
        self._locks: dict[tuple[Path, str, int], threading.Lock] = {}
        self._locks_gate = threading.Lock()

    def _lock(self, key: tuple[Path, str, int]) -> threading.Lock:
        with self._locks_gate:
            return self._locks.setdefault(key, threading.Lock())

    def settle(
        self,
        request: WorkExecutionRequest,
        *,
        build: Callable[[], SharedReadyBundle[_StateT] | SharedBuildFailure],
        recover: Callable[[SharedReadyBundle[None]], SharedReadyBundle[_StateT]],
        validate_failure: Callable[[SharedBuildFailure], None] | None = None,
        cross_invocation: bool = False,
    ) -> SettledSharedBuild[_StateT]:
        """Settle the work item's shared build once per key under its variant lock."""
        variant_id = cast(str, request.work_item["build_variant_id"])
        scope_id = (
            SimulationRecordManifestView(request.manifest).origin_invocation_id
            if cross_invocation
            else request.producer_invocation_id
        )
        key = (request.bundle_store.root, variant_id, scope_id)
        with self._lock(key):
            return self._settle_locked(
                request,
                key,
                variant_id,
                build=build,
                recover=recover,
                validate_failure=validate_failure,
                cross_invocation=cross_invocation,
            )

    def _settle_locked(
        self,
        request: WorkExecutionRequest,
        key: tuple[Path, str, int],
        variant_id: str,
        *,
        build: Callable[[], SharedReadyBundle[_StateT] | SharedBuildFailure],
        recover: Callable[[SharedReadyBundle[None]], SharedReadyBundle[_StateT]],
        validate_failure: Callable[[SharedBuildFailure], None] | None,
        cross_invocation: bool,
    ) -> SettledSharedBuild[_StateT]:
        if (failed := self._failure.get(key)) is not None:
            return SettledSharedBuild(failure=failed)
        if (cached := self._ready.get(key)) is not None:
            return SettledSharedBuild(ready=cached, fresh=False)
        recovered = request.bundle_store.recover_shared_build(
            variant_id, None if cross_invocation else request.producer_invocation_id
        )
        if recovered is not None:
            return self._adopt_recovered(key, recovered, recover, validate_failure)
        built = build()
        if isinstance(built, SharedBuildFailure):
            self._failure[key] = built
            return SettledSharedBuild(failure=built)
        self._ready[key] = built
        return SettledSharedBuild(ready=built, fresh=True)

    def _adopt_recovered(
        self,
        key: tuple[Path, str, int],
        recovered: RecoveredSharedBuild,
        recover: Callable[[SharedReadyBundle[None]], SharedReadyBundle[_StateT]],
        validate_failure: Callable[[SharedBuildFailure], None] | None,
    ) -> SettledSharedBuild[_StateT]:
        if recovered.result.document["state"] == "design_failure":
            failure = recovered_shared_failure(recovered.directory, recovered.result)
            if validate_failure is not None:
                validate_failure(failure)
            self._failure[key] = failure
            return SettledSharedBuild(failure=failure)
        assert recovered.bundle is not None and recovered.build_execution is not None
        base = SharedReadyBundle(
            recovered.directory,
            recovered.result,
            recovered.bundle,
            recovered.build_execution,
            None,
        )
        ready = recover(base)
        self._ready[key] = ready
        return SettledSharedBuild(ready=ready, fresh=True)


@dataclass(frozen=True, slots=True)
class BuildFailureInfo:
    """Normalized build failure facts published to ``build-result.json`` and Results."""

    infrastructure: bool
    build_detail: str
    observation_detail: str
    code: str = "elaboration"
    message: str = "Simulation build failed"
    missing_executable: str = ""
    build_stage: BuildOutcome | None = None
    raw_output_tail: str | None = None
    warning_hint: str | None = None


def build_failure_from_outcome(outcome: SimulationTargetOutcome) -> BuildFailureInfo:
    """Extract :class:`BuildFailureInfo` from a failed engine :class:`SimulationTargetOutcome`."""
    failure = outcome.infrastructure_failure
    build_stage = outcome.builds[-1] if outcome.builds and not outcome.builds[-1].passed else None
    observation_detail = next(
        (t.reason or t.error_tail for t in outcome.tests if t.reason or t.error_tail),
        BUILD_FAILED_REASON,
    )
    if failure is not None:
        build_detail = failure.detail or failure.message
        return BuildFailureInfo(
            infrastructure=True,
            build_detail=build_detail,
            observation_detail=observation_detail,
            code=failure.kind,
            message=failure.message,
            missing_executable=failure.missing_executable,
            build_stage=build_stage,
        )
    build_detail = next((t.error_tail for t in outcome.tests if t.error_tail), BUILD_FAILED_REASON)
    return BuildFailureInfo(
        infrastructure=False,
        build_detail=build_detail,
        observation_detail=observation_detail,
        build_stage=build_stage,
    )


class PreparedAttempts:
    """Simulation Attempts published ahead of execution, with their run directories."""

    def __init__(self) -> None:
        self._run_directories: dict[Path, RunDirectory] = {}
        self._gate = threading.Lock()

    def prepare(self, request: WorkExecutionRequest) -> None:
        """Publish the Simulation Attempt of *request* between its boundaries."""
        attempt, run_directory = simulation_attempt(request)
        faults.fault_point("before:simulation_attempt")
        if request.attempt_published is not None:
            request.attempt_published(attempt)
        faults.fault_point("after:simulation_attempt")
        with self._gate:
            self._run_directories[request.attempt_directory] = run_directory

    def take(self, request: WorkExecutionRequest) -> RunDirectory:
        """Return the attempt's run directory, publishing the attempt first if needed."""
        with self._gate:
            run_directory = self._run_directories.pop(request.attempt_directory, None)
        if run_directory is None:
            self.prepare(request)
            with self._gate:
                run_directory = self._run_directories.pop(request.attempt_directory)
        return run_directory


class RecordWorkExecutor(ABC):
    """Shared work-item shell for Simulation Record executors."""

    _supported_kinds: ClassVar[frozenset[str]]
    _unsupported_kind_message: ClassVar[str]

    def __init__(self, *, custom_metrics: tuple[CustomSimMetric, ...] | None = None) -> None:
        self._custom_metrics = custom_metrics
        self._attempts = PreparedAttempts()

    def prepare_attempt(self, request: WorkExecutionRequest) -> None:
        """Publish the child-bound attempt before its slot waiter becomes visible."""
        self._attempts.prepare(request)

    def execute(self, request: WorkExecutionRequest) -> SimulationResult:
        """Bind lifecycle observations, check scope and kind, then run the item."""
        target = cast(Mapping[str, str], request.manifest.document["target"])
        with attempt_scope(
            target["selector"],
            identity=f"{target['vlnv']}#{target['name']}",
            attempt_id=request.attempt_id,
        ):
            scope = current_supervised_execution()
            if (
                frozen_pre_sim_commands(request.manifest)
                and scope is not None
                and scope.cancelled()
            ):
                raise PreSimScopeStoppedError("execution scope stopped before Pre-Sim Commands")
            if request.work_item["kind"] not in self._supported_kinds:
                raise SimulationRecordIntegrityError(self._unsupported_kind_message)
            return self._execute_item(request, self._attempts.take(request))

    def simulation_options(self, request: WorkExecutionRequest) -> SimulationOptions:
        """Derive leaf Simulation options from *request*'s policy, workload, and metrics."""
        workload = request_workload(request)
        policy = request.policy
        return SimulationOptions(
            trace=cast(bool, workload["trace"]),
            timeout_ms=round(policy.timeout_seconds * 1000)
            if policy.timeout_seconds is not None
            else None,
            build_timeout_ms=round(policy.build_timeout_seconds * 1000)
            if policy.build_timeout_seconds is not None
            else None,
            custom_metrics=self._custom_metrics or None,
        )

    @abstractmethod
    def _execute_item(
        self, request: WorkExecutionRequest, run_directory: RunDirectory
    ) -> SimulationResult:
        """Execute one validated work item after its attempt has been published."""


def request_workload(request: WorkExecutionRequest) -> Mapping[str, object]:
    """Return the manifest's workload section for *request*."""
    return cast(Mapping[str, object], request.manifest.document["workload"])


def authenticate_planning_disclosure(
    request: WorkExecutionRequest, disclosure: Callable[[], Mapping[str, object]]
) -> None:
    """Verify *disclosure* matches the manifest's recorded planning disclosure."""
    disclosures = cast(
        tuple[Mapping[str, object], ...], request.manifest.document["planning_disclosures"]
    )
    ordinal = cast(int, request.work_item["ordinal"])
    if disclosures and (
        ordinal >= len(disclosures)
        or canonical_json_bytes(disclosure()) != canonical_json_bytes(disclosures[ordinal])
    ):
        raise SimulationRecordIntegrityError(
            "prepared generator source closure disagrees with record plan"
        )


def publish_shared_build_attempt(request: WorkExecutionRequest) -> tuple[Path, BundleBuildAttempt]:
    """Allocate and publish a shared variant build attempt between its fault boundaries."""
    build_id = str(uuid.uuid4())
    variant = cast(str, request.work_item["build_variant_id"])
    ordinal, directory = request.bundle_store.allocate_build_attempt_directory(variant, build_id)
    attempt = bundle_build_attempt(request, build_id, ordinal)
    faults.fault_point("before:build_attempt")
    request.bundle_store.publish_build_attempt(directory, attempt)
    faults.fault_point("after:build_attempt")
    return directory, attempt


def capture_bundle_evidence(
    paths: tuple[Path, ...], source_root: Path, directory: Path, workload: Mapping[str, object]
) -> list[dict[str, object]]:
    """Copy a built image into *directory* between its publication boundaries."""
    faults.fault_point("before:bundle_evidence")
    artifacts = capture_private_image(
        paths,
        source_root,
        directory,
        cast(tuple[Mapping[str, str], ...], workload["runtime_inputs"]),
    )
    faults.fault_point("after:bundle_evidence")
    return artifacts


def hashed_bundle_evidence(
    paths: tuple[Path, ...], source_root: Path, workload: Mapping[str, object]
) -> list[dict[str, object]]:
    """Hash a built image in place between its publication boundaries."""
    faults.fault_point("before:bundle_evidence")
    artifacts = hash_launch_image(
        paths, source_root, cast(tuple[Mapping[str, str], ...], workload["runtime_inputs"])
    )
    faults.fault_point("after:bundle_evidence")
    return artifacts


@contextmanager
def claimed_attempt_run_directory(
    request: WorkExecutionRequest, run_directory: RunDirectory
) -> Iterator[Path]:
    """Claim the run directory for the attempt of *request*; yield the directory to run in.

    That is the claimed path, or the literal ``run_cwd`` inside it for an own run directory.
    """
    identity = {
        "simulation_record_id": cast(str, request.manifest.document["simulation_record_id"]),
        "work_item_id": cast(str, request.work_item["work_item_id"]),
        "attempt_id": request.attempt_id,
    }
    require_run_directory_outside(run_directory, request.attempt_directory / "execution-evidence")
    with claimed_run_directory(run_directory, identity=identity) as run_cwd:
        view = _own_view(request, run_cwd)
        if view is not None:
            try:
                view.build()
            except OwnRunDirectoryError as exc:
                raise SimulationRecordIntegrityError(str(exc)) from exc
        yield run_cwd if view is None else run_cwd / view.cwd


def _own_view(request: WorkExecutionRequest, run_cwd: Path) -> OwnRunDirectory | None:
    """The Run View claimed at *run_cwd* when the record plans one."""
    if not plans_own_run_directory(request.manifest):
        return None
    workload = cast(Mapping[str, object], request.manifest.document["workload"])
    cwd = PurePosixPath(cast(Mapping[str, str], workload["run_cwd"]).get("cwd", "."))
    destinations = [
        declaration["destination"]
        for declaration in cast(tuple[dict[str, str], ...], workload["runtime_inputs"])
    ]
    return own_run_directory(
        run_cwd, request.project_root, destinations, resolve_trace_files(request.project_root), cwd
    )


def link_hook_entries(request: WorkExecutionRequest, run_directory: Path) -> None:
    """Link the entries a Pre-Sim Command created into the own run directory claimed at the path."""
    view = _own_view(request, run_directory)
    if view is not None:
        try:
            view.link_new_entries()
        except OwnRunDirectoryError as exc:
            raise SimulationRecordIntegrityError(str(exc)) from exc


@contextmanager
def staged_runtime_inputs(
    request: WorkExecutionRequest,
    build_directory: Path,
    run_cwd: Path,
    run_directory: RunDirectory,
) -> Iterator[tuple[RuntimeInputBinding, ...]]:
    """Stage the bundle's runtime inputs into *run_cwd* for the span of the context."""
    workload = cast(Mapping[str, object], request.manifest.document["workload"])
    declarations = cast(tuple[dict[str, str], ...], workload["runtime_inputs"])
    faults.fault_point("before:runtime_inputs")
    with materialize_simulation_record_runtime_inputs(
        bundle_root=build_directory,
        attempt_root=request.attempt_directory,
        run_cwd=run_cwd,
        declarations=declarations,
        owned_run_directory=run_directory.owned,
    ) as bindings:
        faults.fault_point("after:runtime_inputs")
        yield bindings


@dataclass(frozen=True, slots=True)
class VerifiedBundle:
    """A Simulator Bundle that passed its in-place check before launch."""

    directory: Path
    result: BundleBuildResult
    bundle: SimulatorBundle
    pre_launch_sha256: str
    cache: BundleVerificationCache | None = None

    def verify(self) -> str:
        """Check the bundle in place; return its inventory digest."""
        return verify_bundle_in_place(self.bundle, self.result, self.directory, self.cache)

    def after_exit(self) -> dict[str, object]:
        """Check again once the process tree is dead; return the Result's record."""
        return bundle_verification(self.result, self.pre_launch_sha256, self.verify())


def verified_before_launch(
    directory: Path,
    result: BundleBuildResult,
    bundle: SimulatorBundle,
    cache: BundleVerificationCache | None = None,
) -> VerifiedBundle:
    """Verify the bundle in place before anything launches from it."""
    active_cache = cache if cache is not None else BundleVerificationCache()
    pre_launch = verify_bundle_in_place(bundle, result, directory, active_cache)
    return VerifiedBundle(directory, result, bundle, pre_launch, active_cache)


def simulation_attempt(request: WorkExecutionRequest) -> tuple[SimulationAttempt, RunDirectory]:
    """Return the Simulation Attempt record for *request* and its run directory."""
    workload = cast(Mapping[str, object], request.manifest.document["workload"])
    run_cwd = cast(Mapping[str, object], workload["run_cwd"])
    configured = cast(str, run_cwd["configured"])
    target = cast(Mapping[str, str], request.manifest.document["target"])
    run = expand_run_directory(
        configured,
        project_root=request.project_root,
        simulation_record_id=cast(str, request.manifest.document["simulation_record_id"]),
        target_key=target_run_key(target["selector"]),
        work_item_key=request.bundle_store.work_item_directory(
            cast(str, request.work_item["work_item_id"])
        ).name,
        attempt_key=f"{request.attempt_ordinal:04d}-{request.attempt_id}",
    )
    document = {
        "$schema": "booley.simulation-attempt/v2",
        **common_record_fields(request),
        "attempt_id": request.attempt_id,
        "attempt_ordinal": request.attempt_ordinal,
        "producer_invocation_id": request.producer_invocation_id,
        "build_variant_id": request.work_item["build_variant_id"],
        "run_directory": {
            "kind": run_cwd["kind"],
            "configured": configured,
            "resolved": str(run.path),
            "collision_key": run.collision_key,
            "owned": run.owned,
        },
        "child_execution_id": request.child_execution_id,
        "child_entry_sha256": None,
        "pre_sim_build_access": workload["pre_sim_build_access"],
        "policy": {
            "timeout_seconds": (
                round(request.policy.timeout_seconds)
                if request.policy.timeout_seconds is not None
                else None
            ),
            "no_kill": request.policy.no_kill,
        },
        "started_at": utc_now_rfc3339(),
    }
    return SimulationAttempt(document), run


@reads_simulation_record_documents
def recovered_shared_failure(directory: Path, result: BundleBuildResult) -> SharedBuildFailure:
    """Decode a persisted shared build failure into a cached :class:`SharedBuildFailure`."""
    observation = cast(Mapping[str, object], result.document["observation"])
    detail = cast(Mapping[str, object], observation["detail"])
    text = detail.get("text", observation["message"])
    if not isinstance(text, str):
        raise SimulationRecordIntegrityError("shared build failure text must be a string")
    raw_output_tail = detail.get("raw_output_tail")
    if raw_output_tail is not None and not isinstance(raw_output_tail, str):
        raise SimulationRecordIntegrityError("shared build raw_output_tail must be a string")
    warning_hint = as_str(detail.get("warning_hint"))
    return SharedBuildFailure(
        directory,
        result,
        FailureClass(cast(str, observation["class"])),
        text,
        raw_output_tail=raw_output_tail,
        warning_hint=warning_hint,
    )


def setup_result(
    request: WorkExecutionRequest,
    build_directory: Path,
    build_result: BundleBuildResult,
    bundle: SimulatorBundle,
    names: tuple[str, ...],
    bindings: tuple[RuntimeInputBinding, ...],
    detail: str,
    elapsed: float,
) -> SimulationResult:
    """Build the terminal result for a failed immutable Pre-Sim Command firing."""
    selection = cast(Mapping[str, object], request.work_item["selection"])
    target = cast(Mapping[str, str], request.manifest.document["target"])
    fallback = "" if selection["kind"] == "unfiltered" else target["selector"]
    tests = tuple(
        SimulationTestOutcome(
            name=name, verdict="elab_error", passed=False, elab_failed=True, error_tail=detail
        )
        for name in (names or (fallback,))
    )
    return simulation_result(
        request,
        build_directory,
        build_result,
        state="setup_error",
        bundle_id=bundle.document["bundle_id"],
        verification=None,
        observations=[observation_document(test, execution="setup_error") for test in tests],
        elapsed=elapsed,
        evidence=[],
        runtime_inputs=runtime_input_documents(request, bindings),
    )


def runtime_input_documents(
    request: WorkExecutionRequest, bindings: tuple[RuntimeInputBinding, ...]
) -> list[dict[str, object]]:
    """Describe the runtime inputs bound to *request*'s work item as record documents."""
    return [
        binding.result_document(
            reference_path=binding.authoritative_copy.relative_to(
                request.attempt_directory
            ).as_posix(),
            owner=request.attempt_id,
        )
        for binding in bindings
    ]


def bundle_build_attempt(
    request: WorkExecutionRequest, build_attempt_id: str, ordinal: int
) -> BundleBuildAttempt:
    """Return the shared variant build attempt started for *request*."""
    workload = cast(Mapping[str, object], request.manifest.document["workload"])
    eda = cast(Mapping[str, str], workload["eda"])
    document = {
        "$schema": "booley.bundle-build-attempt/v2",
        **common_record_fields(request, include_work_item=False),
        "build_variant_id": request.work_item["build_variant_id"],
        "build_attempt_id": build_attempt_id,
        "build_attempt_ordinal": ordinal,
        "producer_invocation_id": request.producer_invocation_id,
        "sharing": "shared_variant",
        "owner": {"work_item_id": None, "simulation_attempt_id": None},
        "tool_provenance": {
            "eda_kind": eda["kind"],
            "eda_version": eda["version"],
            "adapter_contract_version": workload["adapter_contract_version"],
        },
        "started_at": utc_now_rfc3339(),
    }
    return BundleBuildAttempt(document)


def common_record_fields(
    request: WorkExecutionRequest, *, include_work_item: bool = True
) -> dict[str, object]:
    """Return the manifest/workload identity fields shared across record documents."""
    fingerprints = cast(Mapping[str, str], request.manifest.document["fingerprints"])
    common: dict[str, object] = {
        "simulation_record_id": request.manifest.document["simulation_record_id"],
        "manifest_sha256": manifest_digest(request.manifest),
        "workload_sha256": fingerprints["workload_sha256"],
    }
    if include_work_item:
        common["work_item_id"] = request.work_item["work_item_id"]
    return common


def publish_ready_build_result(
    request: WorkExecutionRequest,
    build_directory: Path,
    build_attempt: BundleBuildAttempt,
    artifacts: list[dict[str, object]],
    execution_ref: dict[str, object] | None,
    elapsed: float,
    *,
    generation: Mapping[str, str],
) -> tuple[BundleBuildResult, SimulatorBundle]:
    """Publish the Simulator Bundle and ready build result of *build_attempt*.

    The sharing scope, owner and build-attempt id come from *build_attempt*.
    *execution_ref* is the build-execution record; native coverage captures
    its image without a recorded compiler process, so it passes ``None``.
    *generation* names the pinned build generation and its build identity key.
    """
    faults.fault_point("before:build_result")
    bundle = _simulator_bundle(request, build_attempt, artifacts)
    bundle_raw = encode_simulator_bundle(bundle)
    request.bundle_store.publish_bundle_manifest(build_directory, bundle)
    document = _ready_result_document(
        request, build_directory, build_attempt, bundle, bundle_raw, execution_ref, elapsed
    )
    document["build_generation"] = dict(generation)
    # freeze_json checks the values when the document is constructed.
    result = BundleBuildResult(cast(Mapping[str, FrozenJson], document))
    request.bundle_store.publish_build_result(build_directory, result)
    faults.fault_point("after:build_result")
    return result, bundle


def _simulator_bundle(
    request: WorkExecutionRequest,
    build_attempt: BundleBuildAttempt,
    artifacts: list[dict[str, object]],
) -> SimulatorBundle:
    attempt = build_attempt.document
    document = {
        "$schema": "booley.simulator-bundle/v3",
        **common_record_fields(request, include_work_item=False),
        "build_variant_id": request.work_item["build_variant_id"],
        "build_attempt_id": attempt["build_attempt_id"],
        "bundle_id": str(uuid.uuid4()),
        "sharing": attempt["sharing"],
        "owner": attempt["owner"],
        "tool_provenance": attempt["tool_provenance"],
        "created_at": utc_now_rfc3339(),
        "artifacts": artifacts,
        "inventory_sha256": document_digest(artifacts),
    }
    return SimulatorBundle(document)


def _ready_result_document(
    request: WorkExecutionRequest,
    build_directory: Path,
    build_attempt: BundleBuildAttempt,
    bundle: SimulatorBundle,
    bundle_raw: bytes,
    execution_ref: dict[str, object] | None,
    elapsed: float,
) -> dict[str, object]:
    build_id = cast(str, build_attempt.document["build_attempt_id"])
    # _simulator_bundle built the artifacts list in this process.
    bundle_artifacts = cast(tuple[Mapping[str, FrozenJson], ...], bundle.document["artifacts"])
    return {
        "$schema": "booley.bundle-build-result/v2",
        **common_record_fields(request, include_work_item=False),
        "build_variant_id": request.work_item["build_variant_id"],
        "build_attempt": record_reference(
            build_directory / "build-attempt.json",
            build_directory,
            encode_bundle_build_attempt(build_attempt),
            "bundle_build_attempt",
            build_id,
        )
        | {"build_attempt_id": build_id},
        "state": "ready",
        "phase": "ready",
        "finished_at": utc_now_rfc3339(),
        "elapsed_seconds": elapsed,
        "bundle": {
            "bundle_id": bundle.document["bundle_id"],
            "manifest_path": _BUNDLE_MANIFEST_PATH,
            "manifest_bytes": len(bundle_raw),
            "manifest_sha256": content_digest(bundle_raw),
            "sharing": bundle.document["sharing"],
            "artifacts": [dict(item) for item in bundle_artifacts],
        },
        "observation": None,
        "evidence": [execution_ref] if execution_ref is not None else [],
    }


# Simulation Record readers load build-execution evidence under ``RECORD_MAX_BYTES``,
# but a compiler can print far more (a traced build of a large design easily
# exceeds 1 MiB). Each captured text field therefore keeps a fixed head and
# tail; the full output stays in every test's ``run.log``.
BUILD_EXECUTION_TEXT_HEAD_CHARS = 16 * 1024
BUILD_EXECUTION_TEXT_TAIL_CHARS = 16 * 1024
_BOUNDED_BUILD_TEXT_FIELDS = (("process", "stdout"), ("process", "stderr"), ("build", "output"))
# Canonical JSON escapes a control character as ``\u00XX``: six bytes for one
# character, the worst expansion. Even then the kept text stays well inside
# the reader's ceiling, leaving room for the markers and the scalar fields.
_WORST_CASE_TEXT_BYTES = (
    6
    * len(_BOUNDED_BUILD_TEXT_FIELDS)
    * (BUILD_EXECUTION_TEXT_HEAD_CHARS + BUILD_EXECUTION_TEXT_TAIL_CHARS)
)
assert _WORST_CASE_TEXT_BYTES <= RECORD_MAX_BYTES * 3 // 4


def bounded_build_execution_document(document: Mapping[str, object]) -> dict[str, object]:
    """Return *document* with each compiler text field cut to its head and tail.

    Text within the budget is kept verbatim. Longer text keeps the first
    ``BUILD_EXECUTION_TEXT_HEAD_CHARS`` and last
    ``BUILD_EXECUTION_TEXT_TAIL_CHARS`` characters around a marker that names
    how many UTF-8 bytes were omitted. *document* itself is not modified.
    """
    bounded: dict[str, object] = {
        key: dict(value) if isinstance(value, Mapping) else value
        for key, value in document.items()
    }
    for section, field in _BOUNDED_BUILD_TEXT_FIELDS:
        values = cast(dict[str, object], bounded[section])
        values[field] = _head_and_tail(cast(str, values[field]))
    return bounded


def _head_and_tail(text: str) -> str:
    head_chars = BUILD_EXECUTION_TEXT_HEAD_CHARS
    tail_chars = BUILD_EXECUTION_TEXT_TAIL_CHARS
    if len(text) <= head_chars + tail_chars:
        return text
    omitted = len(text[head_chars:-tail_chars].encode("utf-8", "surrogatepass"))
    marker = (
        f"\n[... {omitted} bytes omitted from build-execution evidence;"
        " the test run.log keeps the full compiler output ...]\n"
    )
    return text[:head_chars] + marker + text[-tail_chars:]


def capture_build_execution(
    directory: Path, build_attempt_id: str, document: Mapping[str, object]
) -> dict[str, object]:
    """Persist bounded compiler execution evidence for *build_attempt_id*."""
    raw = canonical_json_bytes(bounded_build_execution_document(document))
    if len(raw) > RECORD_MAX_BYTES:
        # Only the scalar fields remain unbounded; refuse to publish a record
        # that every reader would reject.
        raise SimulationRecordIntegrityError(
            f"build execution evidence is {len(raw)} bytes, over the {RECORD_MAX_BYTES}-byte"
            " record ceiling"
        )
    path = directory / "evidence" / "build-execution.json"
    create_immutable(path, raw)
    return record_reference(path, directory, raw, "simulation_build_execution", build_attempt_id)


def publish_shared_build_failure(
    request: WorkExecutionRequest,
    build_directory: Path,
    build_attempt: BundleBuildAttempt,
    failure: BuildFailureInfo,
    elapsed: float,
) -> SharedBuildFailure:
    """Publish a failed shared build result between its boundaries and return its failure."""
    faults.fault_point("before:build_result")
    result = _failed_build_result(request, build_directory, build_attempt, failure, elapsed)
    request.bundle_store.publish_build_result(build_directory, result)
    faults.fault_point("after:build_result")
    return SharedBuildFailure(
        build_directory,
        result,
        FailureClass.INFRASTRUCTURE if failure.infrastructure else FailureClass.DESIGN,
        (
            _bounded_reason(failure.observation_detail)
            if failure.infrastructure
            else failure.observation_detail[-1536:]
        ),
        raw_output_tail=failure.raw_output_tail,
        warning_hint=failure.warning_hint,
    )


def _failed_build_observation(failure: BuildFailureInfo) -> dict[str, object]:
    detail = failure.build_detail or BUILD_FAILED_REASON
    if failure.infrastructure:
        payload: dict[str, object] = _build_failure_detail(failure)
    elif failure.raw_output_tail is not None:
        payload = {"text": detail[-1536:], "raw_output_tail": failure.raw_output_tail}
        if failure.warning_hint is not None:
            payload["warning_hint"] = failure.warning_hint
    else:
        payload = {"text": detail[:1536]}
    return {
        "class": "infrastructure" if failure.infrastructure else "design",
        "code": failure.code,
        "message": (
            _bounded_message(failure.message)
            if failure.infrastructure
            else "Simulation build failed"
        ),
        "detail": payload,
    }


def _failed_build_result(
    request: WorkExecutionRequest,
    build_directory: Path,
    build_attempt: BundleBuildAttempt,
    failure: BuildFailureInfo,
    elapsed: float,
) -> BundleBuildResult:
    build_attempt_id = cast(str, build_attempt.document["build_attempt_id"])
    document = {
        "$schema": "booley.bundle-build-result/v2",
        **common_record_fields(request, include_work_item=False),
        "build_variant_id": request.work_item["build_variant_id"],
        "build_attempt": record_reference(
            build_directory / "build-attempt.json",
            build_directory,
            encode_bundle_build_attempt(build_attempt),
            "bundle_build_attempt",
            build_attempt_id,
        )
        | {"build_attempt_id": build_attempt_id},
        "state": "infrastructure_error" if failure.infrastructure else "design_failure",
        "phase": "elaboration",
        "finished_at": utc_now_rfc3339(),
        "elapsed_seconds": elapsed,
        "bundle": None,
        "observation": _failed_build_observation(failure),
        "evidence": [],
    }
    return BundleBuildResult(document)


def _bounded_message(message: str) -> str:
    """Keep the first ``MAX_COMMAND_BYTES`` UTF-8 bytes of a build failure message.

    Messages can carry a whole tool output; readers refuse longer strings.
    """
    return message.encode("utf-8")[:MAX_COMMAND_BYTES].decode("utf-8", errors="ignore")


def _blocked_shared_observation(
    identity: str | None, failure: SharedBuildFailure, detail_count: int
) -> dict[str, object]:
    is_infra = failure.failure_class == FailureClass.INFRASTRUCTURE
    test = SimulationTestOutcome(
        name=identity or "",
        verdict="elab_error",
        passed=False,
        elab_failed=True,
        error_tail=failure.detail,
    )
    observation = observation_document(
        test, execution="aborted" if is_infra else "blocked_by_build"
    )
    if is_infra:
        observation["functional"] = observation["assertions"] = "not_observed"
        # The persisted build detail object has open-ended keys, so `Any` is the honest type.
        observation["detail"] = _compact_build_detail(
            cast(Mapping[str, Any], failure.result.document["observation"])["detail"], detail_count
        )
    observation["failure_class"] = failure.failure_class.value
    return observation


def blocked_shared_result(
    request: WorkExecutionRequest,
    failure: SharedBuildFailure,
    elapsed: float,
    *,
    evidence: list[dict[str, object]] | None = None,
    grade: str | None = None,
) -> SimulationResult:
    """Build the terminal result for a work item blocked by a failed shared variant build."""
    selection = cast(Mapping[str, object], request.work_item["selection"])
    runs = cast(tuple[Mapping[str, object], ...], request.work_item["test_runs"])
    if selection["kind"] == "unfiltered":
        identities: tuple[str | None, ...] = (None,)
    elif any(run["test"] is not None for run in runs):
        identities = tuple(cast("str | None", run["test"]) for run in runs)
    else:
        # The default selection's name is the Target selector; Test Run binding
        # (discovered_test_run) maps it back to the unnamed invocation.
        identities = (cast(Mapping[str, str], request.manifest.document["target"])["selector"],)
    observations = [
        _blocked_shared_observation(identity, failure, 1 if index == 0 else len(identities))
        for index, identity in enumerate(identities)
    ]
    return simulation_result(
        request,
        failure.directory,
        failure.result,
        state=(
            "aborted"
            if failure.failure_class == FailureClass.INFRASTRUCTURE
            else "blocked_by_build"
        ),
        bundle_id=None,
        verification=None,
        observations=observations,
        elapsed=elapsed,
        evidence=evidence or [],
        grade=grade,
    )


def bundle_verification(
    build_result: BundleBuildResult, pre_launch: str, post_exit: str
) -> dict[str, object]:
    """The Result's record of the bundle inventory that passed each check."""
    return {
        "bundle_manifest_sha256": cast(Mapping[str, object], build_result.document["bundle"])[
            "manifest_sha256"
        ],
        "pre_launch_sha256": pre_launch,
        "post_exit_sha256": post_exit,
        "verified_after_exit": True,
    }


def bundle_result(
    request: WorkExecutionRequest,
    build_directory: Path,
    build_result: BundleBuildResult,
    bundle: SimulatorBundle,
    verification: dict[str, object] | None,
    outcome: SimulationTargetOutcome,
    bindings: tuple[RuntimeInputBinding, ...],
    elapsed: float,
    run_cwd: Path,
) -> SimulationResult:
    """Capture outcome evidence and build the terminal Simulation Result for a bundle launch."""
    observations = (
        _infrastructure_observations(request, outcome)
        if outcome.infrastructure_failure is not None
        else [observation_document(test) for test in outcome.tests]
    )
    state = settled_state(observations)
    faults.fault_point("before:execution_evidence")
    evidence = _capture_outcome_evidence(request, outcome, run_cwd)
    faults.fault_point("after:execution_evidence")
    return simulation_result(
        request,
        build_directory,
        build_result,
        state=state,
        bundle_id=bundle.document["bundle_id"],
        verification=verification,
        observations=observations,
        elapsed=elapsed,
        evidence=evidence,
        runtime_inputs=runtime_input_documents(request, bindings),
        diagnostics=tuple(
            item
            for item in outcome.diagnostics
            if item.startswith(
                ("artifact_persistence:", "reported trace artifact failed validation:")
            )
        ),
        trace_warnings=tuple(
            warning
            for artifact in outcome.artifacts
            if artifact.kind == "trace"
            for warning in artifact.warnings
        ),
        error_diagnostics=_batch_error_diagnostics(outcome, observations),
    )


def _batch_error_diagnostics(
    outcome: SimulationTargetOutcome, observations: list[dict[str, object]]
) -> tuple[dict[str, str], ...]:
    if (
        not outcome.passed
        and outcome.infrastructure_failure is None
        and observations
        and _result_grade(observations) == "pass"
        and bool(work_item_oom_kill_reason())
    ):
        return (
            {
                "code": "batch_execution_failed",
                "pointer": "",
                "message": "Simulation batch did not complete successfully.",
            },
        )
    return ()


def _named_observations(
    work_item: Mapping[str, object], observations: list[dict[str, object]]
) -> list[dict[str, object]]:
    """The observations, each naming the Test Run it observed."""
    bound = observation_test_runs(work_item, observations)
    return [
        {**observation, "test_run": name}
        for observation, (name, _fingerprint) in zip(observations, bound, strict=True)
    ]


def simulation_result(
    request: WorkExecutionRequest,
    build_directory: Path,
    build_result: BundleBuildResult,
    *,
    state: str,
    bundle_id: object,
    verification: object,
    observations: list[dict[str, object]],
    elapsed: float,
    evidence: list[dict[str, object]],
    runtime_inputs: list[dict[str, object]] | None = None,
    diagnostics: tuple[str, ...] = (),
    trace_warnings: tuple[str, ...] = (),
    error_diagnostics: Sequence[Mapping[str, str]] = (),
    grade: str | None = None,
) -> SimulationResult:
    """Build the terminal simulation result for a completed run.

    *grade* overrides observation grading when given (for example a coverage
    merge or coverage-build failure).
    """
    observations = _named_observations(request.work_item, observations)
    document = {
        "$schema": RESULT_SCHEMA,
        **common_record_fields(request),
        "attempt_id": request.attempt_id,
        "attempt_ordinal": request.attempt_ordinal,
        "producer_invocation_id": request.producer_invocation_id,
        "state": state,
        "build_result": _build_result_ref(request, build_directory, build_result),
        "bundle_id": bundle_id,
        "finished_at": utc_now_rfc3339(),
        "elapsed_seconds": elapsed,
        "bundle_verification": verification,
        "runtime_inputs": runtime_inputs or [],
        "observations": observations,
        "grade": grade or _result_grade(observations),
        "diagnostics": _result_diagnostics(diagnostics, trace_warnings, error_diagnostics),
        "evidence": [
            *evidence,
            *request.bundle_store.pre_sim_references(request.attempt_directory),
        ],
    }
    if "build_generation" in build_result.document:
        document["build_generation"] = build_result.document["build_generation"]
    return SimulationResult(document)


def _result_diagnostics(
    diagnostics: tuple[str, ...],
    trace_warnings: tuple[str, ...],
    error_diagnostics: Sequence[Mapping[str, str]] = (),
) -> list[dict[str, object]]:
    """The Result's diagnostics: persistence notes, waveform warnings, then item errors."""
    entries = [
        (
            "artifact_persistence"
            if item.startswith("artifact_persistence:")
            else TRACE_VALIDATION_CODE
            if item.startswith("reported trace artifact failed validation:")
            else "execution",
            item,
        )
        for item in diagnostics
    ]
    entries.extend((TRACE_WARNING_CODE, warning) for warning in trace_warnings)
    result: list[dict[str, object]] = [
        {"severity": "warning", "code": code, "pointer": "", "message": _bounded_reason(message)}
        for code, message in entries
    ]
    result.extend(
        {
            "severity": "error",
            "code": str(item["code"]),
            "pointer": str(item.get("pointer", "")),
            "message": _bounded_error_message(str(item["message"])),
        }
        for item in error_diagnostics
    )
    return result


def _bounded_error_message(text: str, limit: int = 1536) -> str:
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def _result_grade(observations: list[dict[str, object]]) -> str:
    grades = [
        grade_observations(
            ExecutionObservation(cast(str, item["execution"])),
            FailureClass(cast(str, item["failure_class"]))
            if item["failure_class"] is not None
            else None,
            FunctionalObservation(cast(str, item["functional"])),
            AssertionObservation(cast(str, item["assertions"])),
        )
        for item in observations
    ]
    precedence = {"pass": 0, "inconclusive": 1, "fail": 2, "error": 3}
    return max(grades, key=lambda item: precedence[item.value]).value


def _observation_verdict_fields(
    test: SimulationTestOutcome, observed_execution: str
) -> tuple[str | None, str, str]:
    blocked = observed_execution in {"blocked_by_build", "setup_error", "not_run"}
    failure_class = (
        "infrastructure"
        if test.failure_kind == "infrastructure"
        else "design"
        if blocked or observed_execution in {"timeout", "aborted"} or not test.passed
        else None
    )
    functional = (
        "not_observed"
        if blocked
        or observed_execution in {"timeout", "crash"}
        or (observed_execution == "aborted" and test.failure_kind == "infrastructure")
        else "pass"
        if test.verdict == "pass"
        else "inconclusive"
        if test.inconclusive
        else "fail"
    )
    assertions = (
        "not_observed"
        if blocked or observed_execution in {"timeout", "crash", "aborted"}
        else "dirty"
        if test.sva_errors
        else "clean"
    )
    return failure_class, functional, assertions


def observation_document(
    test: SimulationTestOutcome, *, execution: str | None = None, reason_limit: int = 768
) -> dict[str, object]:
    """Render one test outcome as an observation record document."""
    observed_execution = execution or (
        "aborted"
        if test.failure_kind == "infrastructure"
        else "timeout"
        if test.timed_out
        else "crash"
        if test.crashed
        else "aborted"
        if test.termination != "completed"
        else "completed"
    )
    failure_class, functional, assertions = _observation_verdict_fields(test, observed_execution)
    detail: dict[str, object] = (
        {
            "reason": _bounded_reason(test.reason or test.error_tail, reason_limit),
            "termination": test.termination,
            "code": test.failure_kind,
            "simulator_returncode": test.simulator_returncode,
        }
        if test.failure_kind == "infrastructure"
        else {"reason": (test.reason or test.error_tail)[-1536:]}
    )
    document: dict[str, object] = {
        "test": test.name or None,
        "execution": observed_execution,
        "failure_class": failure_class,
        "functional": functional,
        "assertions": assertions,
        "assertion_count": test.sva_errors,
        "detail": detail,
        "cycle_count": test.cycles if observed_execution == "completed" else None,
    }
    if observed_execution == "completed" and test.custom_metrics:
        document["custom_metrics"] = serialize_custom_metrics(test.custom_metrics)
    return document


def _bounded_reason(text: str, limit: int = 768) -> str:
    return text.encode("utf-8")[-limit:].decode("utf-8", errors="ignore")


def _build_failure_detail(failure: BuildFailureInfo) -> dict[str, object]:
    reason = failure.build_detail or failure.message or BUILD_FAILED_REASON
    first_line = reason.splitlines()[0] if reason.splitlines() else BUILD_FAILED_REASON
    header = failure.build_stage.reason if failure.build_stage is not None else first_line
    text = header.encode("utf-8")[:256].decode("utf-8", errors="ignore")
    tail = _bounded_reason(build_output_tail(reason), 384)
    if tail and tail != text:
        text += "\n--- output tail ---\n" + tail
    detail: dict[str, object] = {
        "reason": text,
        "text": text,
        "code": _bounded_reason(failure.code, 128),
        "phase": "elaboration",
        "missing_executable": _bounded_reason(failure.missing_executable, 128),
    }
    if failure.build_stage is not None:
        build = failure.build_stage
        detail["build_stage"] = {
            "ran": build.ran,
            "verdict": build.verdict,
            "failure_class": build.failure_kind,
            "elapsed_s": round(build.elapsed_s, 3),
            "terminal_record": build.terminal_record,
            "cache_decision": build.cache_decision,
            "returncode": build.returncode,
            "timed_out": build.timed_out,
            "peak_rss_mb": build.peak_rss_mb,
            "oom_kill_delta": build.oom_kill_delta,
            "reason": _bounded_reason(build.reason, 128),
        }
    return _bounded_build_detail(detail)


def _bounded_build_detail(detail: dict[str, object]) -> dict[str, object]:
    for limit in (512, 256, 128, 64, 32, 16):
        if len(canonical_json_bytes(detail)) <= MAX_DETAIL_BYTES:
            return detail
        for key, value in detail.items():
            if isinstance(value, str):
                detail[key] = value.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
            elif isinstance(value, dict):
                for nested, item in value.items():
                    if isinstance(item, str):
                        value[nested] = item.encode("utf-8")[:limit].decode(
                            "utf-8", errors="ignore"
                        )
    assert len(canonical_json_bytes(detail)) <= MAX_DETAIL_BYTES, (
        "build metadata exceeds detail budget"
    )
    return detail


def _compact_build_detail(detail: Mapping[str, object], count: int) -> dict[str, object]:
    if count <= 128:
        return dict(detail)
    return {
        "reason": _bounded_reason(str(detail["reason"]), 16),
        "code": detail.get("code", "build"),
        "phase": detail.get("phase", "elaboration"),
    }


def _observed_infrastructure_tests(outcome: SimulationTargetOutcome) -> list[dict[str, object]]:
    return [
        observation_document(test, reason_limit=16 if len(outcome.tests) > 128 else 768)
        for test in outcome.tests
    ]


def _infrastructure_observations(
    request: WorkExecutionRequest, outcome: SimulationTargetOutcome
) -> list[dict[str, object]]:
    if outcome.tests:
        return _observed_infrastructure_tests(outcome)
    selection = cast(Mapping[str, object], request.work_item["selection"])
    # The unnamed invocation (unfiltered batch or default selection) has no names.
    identities = tuple(cast(Sequence[str], selection["names"])) or (None,)
    failure = outcome.infrastructure_failure
    assert failure is not None
    detail: dict[str, object] = (
        {
            "reason": _bounded_reason(failure.message, 16),
            "code": failure.kind,
            "termination": failure.kind,
        }
        if len(identities) > 128
        else {
            "reason": _bounded_reason(failure.detail or failure.message),
            "termination": failure.kind,
            "code": failure.kind,
        }
    )
    return [
        {
            "test": name,
            "execution": "aborted",
            "failure_class": "infrastructure",
            "functional": "not_observed",
            "assertions": "not_observed",
            "assertion_count": 0,
            "detail": detail,
            "cycle_count": None,
        }
        for name in identities
    ]


def settled_state(observations: list[dict[str, object]]) -> str:
    """Return the result state implied by ``observations``, settling them to match.

    Booley writes only one pairing of result state and observations:
    an ``aborted`` result carries no ``timeout`` or ``crash`` observation. So an
    abort dominates: when any observation is ``aborted``, every ``timeout`` or
    ``crash`` observation is rewritten in place to the aborted design matrix
    (functional ``fail``, assertions ``not_observed``, no cycle count, detail
    kept) and the state is ``aborted``. Otherwise the state is ``crash``, then
    ``timeout``, then ``completed`` (``not_run`` counts as completed).
    """
    executions = {str(item["execution"]) for item in observations}
    if "aborted" in executions:
        for item in observations:
            if item["execution"] in {"timeout", "crash"}:
                item.update(
                    execution="aborted",
                    functional="fail",
                    assertions="not_observed",
                    cycle_count=None,
                )
                item.pop("custom_metrics", None)
        return "aborted"
    if "crash" in executions:
        return "crash"
    if "timeout" in executions:
        return "timeout"
    return "completed"


def _image_sources(
    paths: tuple[Path, ...], source_root: Path, runtime_declarations: tuple[Mapping[str, str], ...]
) -> list[tuple[Path, str]]:
    """The launch artifacts and runtime inputs of an image, each with its kind."""
    if not paths:
        raise SimulationRecordIntegrityError("successful build has no authenticated image")
    sources: list[tuple[Path, str]] = []
    executable_assigned = False
    for source in paths:
        is_executable = source.suffix not in {".scr", ".vpi", ".so"}
        kind = (
            "simulator_executable"
            if is_executable and not executable_assigned
            else "shared_library"
            if source.suffix in {".vpi", ".so"}
            else "runtime_data"
        )
        executable_assigned |= kind == "simulator_executable"
        sources.append((source, kind))
    for declaration in runtime_declarations:
        # The declaration is read back from the stored manifest, so refuse a path
        # that could copy outside the private image before touching the disk.
        try:
            relative = safe_runtime_relative(declaration["source_artifact_path"])
        except RuntimeInputError as exc:
            raise SimulationRecordIntegrityError(str(exc)) from exc
        sources.append((source_root / relative, "runtime_input"))
    if not executable_assigned:
        raise SimulationRecordIntegrityError("private image has no simulator executable")
    return sources


def hash_launch_image(
    paths: tuple[Path, ...], source_root: Path, runtime_declarations: tuple[Mapping[str, str], ...]
) -> list[dict[str, object]]:
    """Return the evidence records of the build artifacts, hashed where they are."""
    records: list[dict[str, object]] = []
    for source, kind in _image_sources(paths, source_root, runtime_declarations):
        authenticated = _regular_child(source_root, source.relative_to(source_root).as_posix())
        digest, size = file_sha256_and_size(authenticated)
        records.append(
            {
                "path": authenticated.relative_to(source_root).as_posix(),
                "bytes": size,
                "sha256": f"sha256:{digest}",
                "kind": kind,
            }
        )
    return records


def capture_private_image(
    paths: tuple[Path, ...],
    source_root: Path,
    destination: Path,
    runtime_declarations: tuple[Mapping[str, str], ...],
) -> list[dict[str, object]]:
    """Copy the build artifacts into *destination* and return their evidence records."""
    sources = _image_sources(paths, source_root, runtime_declarations)
    make_directories(destination.parent)
    destination.mkdir(mode=0o700, exist_ok=True)
    records: list[dict[str, object]] = []
    for source, kind in sources:
        authenticated = _regular_child(source_root, source.relative_to(source_root).as_posix())
        target = destination / authenticated.relative_to(source_root)
        make_directories(target.parent)
        raw = authenticated.read_bytes()
        create_immutable(target, raw, mode=_ARTIFACT_MODES[kind])
        records.append(
            {
                "path": target.relative_to(destination).as_posix(),
                "bytes": len(raw),
                "sha256": content_digest(raw),
                "kind": kind,
            }
        )
    return records


def _capture_outcome_evidence(
    request: WorkExecutionRequest, outcome: SimulationTargetOutcome, run_cwd: Path
) -> list[dict[str, object]]:
    evidence_root = request.attempt_directory / "evidence"
    make_directories(evidence_root)
    evidence_root.chmod(0o700)
    references: list[dict[str, object]] = []
    seen: set[Path] = set()
    for artifact in outcome.artifacts:
        source = Path(artifact.path)
        if source in seen or not source.is_file() or source.is_symlink():
            continue
        seen.add(source)
        references.append(
            _outcome_artifact_reference(
                request,
                outcome,
                artifact,
                evidence_root / f"{len(references) + 1:04d}-{source.name}",
                request.attempt_directory / "execution-evidence",
            )
        )
    references.extend(_declared_output_evidence(request, run_cwd, seen, references))
    if outcome.infrastructure_failure is not None and not outcome.tests:
        failure = outcome.infrastructure_failure
        selection = cast(Mapping[str, object], request.work_item["selection"])
        names = list(cast(Sequence[str], selection["names"])) or [None]
        raw = canonical_json_bytes(
            {
                "$schema": "booley.simulation-infrastructure-failure/v1",
                "attempt_id": request.attempt_id,
                "work_item_id": request.work_item["work_item_id"],
                "selected_tests": names,
                "code": failure.kind,
                "termination": failure.kind,
                "source": "process",
            }
        )
        destination = evidence_root / "infrastructure-failure.json"
        create_immutable(destination, raw)
        references.append(
            record_reference(
                destination,
                request.attempt_directory,
                raw,
                "simulation_infrastructure_failure",
                request.attempt_id,
            )
        )
    return references


def _declared_output_evidence(
    request: WorkExecutionRequest,
    run_cwd: Path,
    captured: set[Path],
    references: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Keep each declared output the own run directory holds, which is removed after the run.

    Every regular file a relative ``trace_files`` entry matches there, that no artifact
    already carried, is copied to the attempt's ``evidence/``. Other directories keep
    their outputs where the run wrote them.
    """
    if not plans_own_run_directory(request.manifest):
        return []
    root = run_cwd.resolve()
    evidence_root = request.attempt_directory / "evidence"
    taken = {path.resolve() for path in captured}
    kept: list[dict[str, object]] = []
    for entry in resolve_trace_files(request.project_root):
        pattern = declared_trace_pattern(entry)
        for source in sorted(run_cwd.glob(pattern.as_posix())) if pattern is not None else ():
            real = source.resolve()
            if source.is_symlink() or not real.is_file() or real in taken:
                continue
            if real != root.joinpath(*source.relative_to(run_cwd).parts):  # below a link
                continue
            taken.add(real)
            destination = evidence_root / f"{len(references) + len(kept) + 1:04d}-{source.name}"
            raw = source.read_bytes()
            create_immutable(destination, raw)
            kept.append(
                record_reference(
                    destination,
                    request.attempt_directory,
                    raw,
                    "declared_output",
                    request.attempt_id,
                )
            )
    return kept


def _outcome_artifact_reference(
    request: WorkExecutionRequest,
    outcome: SimulationTargetOutcome,
    artifact: SimulationArtifactEvidence,
    destination: Path,
    live_root: Path,
) -> dict[str, object]:
    """Publish one outcome artifact atomically without fsync and reference it.

    A file already inside the attempt's ``execution-evidence/`` is referenced
    where it is, so the attempt keeps one copy; a file outside the attempt is
    copied to *destination*; a Cocotb transport is rewritten to its derived
    document at *destination*.
    """
    source = Path(artifact.path)
    source_raw = source.read_bytes()
    kind = "cocotb_results" if artifact.kind == "cocotb_results_json" else artifact.kind
    if artifact.kind == "cocotb_results_json":
        source_observations = _decode_cocotb_source(source_raw, artifact.test_names)
        raw = canonical_json_bytes(
            {
                "$schema": "booley.cocotb-record-transport/v1",
                "source_bytes": len(source_raw),
                "source_sha256": content_digest(source_raw),
                "source_observations": source_observations,
                "observations": (
                    _infrastructure_observations(request, outcome)
                    if outcome.infrastructure_failure is not None
                    else [observation_document(test) for test in outcome.tests]
                ),
            }
        )
        create_immutable(destination, raw)
    elif source.resolve().is_relative_to(live_root.resolve()):
        if os.name != "nt":
            source.chmod(0o600)
        raw = source_raw
        destination = live_root / source.resolve().relative_to(live_root.resolve())
    else:
        create_immutable(destination, source_raw)
        raw = source_raw
    return record_reference(destination, request.attempt_directory, raw, kind, request.attempt_id)


def _decode_cocotb_source(raw: bytes, selected: tuple[str, ...]) -> list[dict[str, str]]:
    try:
        encoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SimulationRecordIntegrityError("Cocotb transport is not UTF-8") from exc
    try:
        decoded = decode_results_payload(json.loads(encoded))
    except (json.JSONDecodeError, BoundaryError) as exc:
        raise SimulationRecordIntegrityError("Cocotb transport is invalid") from exc
    names = selected or tuple(test.name for test in decoded.tests if test.name)
    return [
        {"test": name, "verdict": verdict, "detail": detail}
        for name, verdict, detail in reconcile(list(names), decoded)
    ]


def _build_result_ref(
    request: WorkExecutionRequest, build_directory: Path, result: BundleBuildResult
) -> dict[str, object]:
    build_document = result.document
    build_attempt = cast(Mapping[str, object], build_document["build_attempt"])
    build_attempt_id = cast(str, build_attempt["build_attempt_id"])
    return record_reference(
        build_directory / "build-result.json",
        request.bundle_store.root,
        encode_bundle_build_result(result),
        "bundle_build_result",
        build_attempt_id,
    ) | {
        "build_attempt_id": build_attempt_id,
        "state": result.document["state"],
        "sharing": "shared_variant",
    }


def _regular_child(root: Path, relative: str) -> Path:
    path = root / relative
    try:
        path.resolve().relative_to(root.resolve())
        info = path.lstat()
    except (OSError, ValueError) as exc:
        raise SimulationRecordIntegrityError("private image artifact escapes its root") from exc
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        raise SimulationRecordIntegrityError("private image artifact is not a regular file")
    return path


__all__ = [
    "BUILD_EXECUTION_TEXT_HEAD_CHARS",
    "BUILD_EXECUTION_TEXT_TAIL_CHARS",
    "BUILD_FAILED_REASON",
    "BuildFailureInfo",
    "PreparedAttempts",
    "RecordWorkExecutor",
    "SharedBuildFailure",
    "VerifiedBundle",
    "authenticate_planning_disclosure",
    "blocked_shared_result",
    "bounded_build_execution_document",
    "build_failure_from_outcome",
    "bundle_build_attempt",
    "bundle_result",
    "bundle_verification",
    "capture_build_execution",
    "capture_bundle_evidence",
    "capture_private_image",
    "claimed_attempt_run_directory",
    "common_record_fields",
    "hash_launch_image",
    "hashed_bundle_evidence",
    "link_hook_entries",
    "observation_document",
    "publish_ready_build_result",
    "publish_shared_build_attempt",
    "publish_shared_build_failure",
    "recovered_shared_failure",
    "request_workload",
    "runtime_input_documents",
    "settled_state",
    "setup_result",
    "simulation_attempt",
    "simulation_result",
    "staged_runtime_inputs",
    "verified_before_launch",
]
