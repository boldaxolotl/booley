"""Unified Simulation Record work-item executor built directly on :class:`SimulationExecution`."""

from __future__ import annotations

import functools
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from booley.flows.base import DEFAULT_TIMEOUT_S
from booley.flows.job_resources import judged_commands_failing_on_error
from booley.flows.sim.build_session import project_compile_surface
from booley.flows.sim.custom_metrics import CustomSimMetric
from booley.flows.sim.live_progress import attempt_scope, end_phase
from booley.flows.sim.record.bundle import BundleVerificationCache, verify_bundle_in_place
from booley.flows.sim.record.codec import SimulationRecordIntegrityError
from booley.flows.sim.record.coordinator import (
    SerialWorkExecutor,
    WorkExecutionRequest,
    publish_pre_sim_firing,
    simulation_options_from_policy,
)
from booley.flows.sim.record.model import (
    BundleBuildAttempt,
    BundleBuildResult,
    SimulationResult,
    SimulatorBundle,
    frozen_pre_sim_commands,
    frozen_resource_flags,
)
from booley.flows.sim.record.run_directory import RunDirectory
from booley.flows.sim.record.store_records import (
    BuildScope,
    PreparedAttempts,
    SharedBuildFailure,
    authenticate_planning_disclosure,
    blocked_shared_result,
    bundle_result,
    capture_build_execution,
    capture_bundle_evidence,
    claimed_attempt_run_directory,
    fresh_shared_failure,
    link_hook_entries,
    pre_sim_failure_outcome,
    publish_build_attempt,
    publish_build_failure,
    publish_failed_build_result,
    publish_private_build_attempt,
    publish_ready,
    recovered_shared_failure,
    refuse_stopped_pre_sim_scope,
    request_manifest_target,
    request_workload,
    setup_result,
    staged_runtime_inputs,
    verified_before_launch,
)
from booley.flows.sim.record.test_run_binding import work_item_test_runs
from booley.flows.sim.runtime_inputs import RuntimeInputBinding
from booley.flows.test_runs import TestRun
from booley.runtime.endpoint_execution import work_item_attempt_requeues
from booley.targets.catalog import TargetCatalog, TargetCompileSurface
from booley.targets.domain import TargetHandle

from .contract import PreSimEvidence, SimulationOptions
from .engine import (
    PreparedOrdinaryGroup,
    ProcessInvoker,
    SimulationExecution,
    simulation_target_environment,
)
from .pre_sim import run_immutable_pre_sim, run_pre_sim_commands


@dataclass(frozen=True, slots=True)
class _LaunchSpec:
    build_result: BundleBuildResult
    bundle: SimulatorBundle
    group: PreparedOrdinaryGroup
    handle: TargetHandle
    names: tuple[str, ...]
    options: SimulationOptions
    access: str
    run_directory: RunDirectory
    started: float
    verification_cache: BundleVerificationCache | None = None


@dataclass(frozen=True, slots=True)
class _SharedReady:
    directory: Path
    result: BundleBuildResult
    bundle: SimulatorBundle
    build_execution: Mapping[str, object]
    # The retained launch preparation every other lane of this build derives from.
    preparation: PreparedOrdinaryGroup | None = None
    verification_cache: BundleVerificationCache | None = None


@dataclass(frozen=True, slots=True)
class _GroupInputs:
    handle: TargetHandle
    names: tuple[str, ...]
    #: The work item's concrete Test Runs; ``None`` for a manifest older than v4.
    test_runs: tuple[TestRun, ...] | None
    options: SimulationOptions
    execution: SimulationExecution
    workload: Mapping[str, object]
    access: str


@dataclass(frozen=True, slots=True)
class _CapturedBuild:
    """A compiled build's image inventory and compiler evidence."""

    artifacts: list[dict[str, object]]
    execution_ref: dict[str, object]
    build_execution: Mapping[str, object]


class SimulationRecordExecutor(SerialWorkExecutor):
    """Execute one Simulation Record work item through :class:`SimulationExecution`."""

    def __init__(
        self,
        *,
        invoke: ProcessInvoker,
        execution_factory: Callable[[SimulationOptions], SimulationExecution] | None = None,
        custom_metrics: tuple[CustomSimMetric, ...] | None = None,
    ) -> None:
        self._invoke = invoke
        self._execution_factory = execution_factory
        self._custom_metrics = custom_metrics
        self._shared_ready: dict[tuple[Path, str, int], _SharedReady] = {}
        self._shared_failure: dict[tuple[Path, str, int], SharedBuildFailure] = {}
        self._shared_locks: dict[tuple[Path, str, int], threading.Lock] = {}
        self._shared_locks_gate = threading.Lock()
        self._attempts = PreparedAttempts()

    def prepare_attempt(self, request: WorkExecutionRequest) -> None:
        """Publish the child-bound attempt before its slot waiter becomes visible."""
        self._attempts.prepare(request)

    def execute(self, request: WorkExecutionRequest) -> SimulationResult:
        """Bind lifecycle observations to this durable work item's attempt."""
        target = request_manifest_target(request)
        with attempt_scope(
            target["selector"],
            identity=f"{target['vlnv']}#{target['name']}",
            attempt_id=request.attempt_id,
        ):
            return self._execute_observed(request)

    def _execute_observed(self, request: WorkExecutionRequest) -> SimulationResult:
        refuse_stopped_pre_sim_scope(request)
        item = request.work_item
        if item["kind"] not in {"ordinary_hdl", "cocotb_batch"}:
            raise SimulationRecordIntegrityError(
                "HDL record executor supports only ordinary or Cocotb work items"
            )
        run_directory = self._attempts.take(request)
        workload = request_workload(request)
        if workload["pre_sim_build_access"] == "immutable":
            return self._execute_shared(request, run_directory)
        build_directory, build_attempt = publish_private_build_attempt(request)
        return self._execute_group(request, build_directory, build_attempt, run_directory)

    def _execute_shared(
        self, request: WorkExecutionRequest, run_directory: RunDirectory
    ) -> SimulationResult:
        """Compile one record/invocation variant and launch one isolated item."""
        key = (
            request.bundle_store.root,
            cast(str, request.work_item["build_variant_id"]),
            request.producer_invocation_id,
        )
        started = time.monotonic()
        inputs = self._group_inputs(request)
        handle = inputs.handle
        try:
            with self._shared_lock(key):
                settled = self._settle_shared(request, key, inputs, started)
                if isinstance(settled, SimulationResult):
                    return settled
                ready, launch_group = settled
        finally:
            # The shared build is settled (built, reused, recovered or failed). Pre-Sim
            # Commands are a phase of their own, so the build's estimate ends here.
            end_phase(handle.selector, "sim_build")
        # A ready build lets the item take a claim of its own before it runs Pre-Sim
        # Commands and simulates; waiting for it holds no lock of the variant.
        if request.build_settled is not None:
            request.build_settled()
        return self._launch_shared(request, run_directory, ready, launch_group, inputs, started)

    def _settle_shared(
        self,
        request: WorkExecutionRequest,
        key: tuple[Path, str, int],
        inputs: _GroupInputs,
        started: float,
    ) -> SimulationResult | tuple[_SharedReady, PreparedOrdinaryGroup | None]:
        """Settle the build under the shared lock; the one lane that configures gets its group.

        A lane that finds the retained preparation already made gets ``None``
        and derives its launch from it without the Target slot lease.
        """
        failed = self._shared_failure.get(key)
        if failed is not None:
            return blocked_shared_result(request, failed, time.monotonic() - started)
        ready = self._recover_shared(request, key)
        recovered_failure = self._shared_failure.get(key)
        if recovered_failure is not None:
            return blocked_shared_result(request, recovered_failure, time.monotonic() - started)
        if ready is None:
            return self._build_shared(
                request,
                key,
                inputs.handle,
                inputs.names,
                inputs.execution,
                inputs.workload,
                started,
            )
        if ready.preparation is not None:
            return ready, None
        # A recovered build is configured once here, by the first lane that needs it.
        group = self._prepare_shared_launch(
            request, ready, inputs.execution, inputs.handle, inputs.names
        )
        self._shared_ready[key] = replace(ready, preparation=group)
        return self._shared_ready[key], group

    def _launch_shared(
        self,
        request: WorkExecutionRequest,
        run_directory: RunDirectory,
        ready: _SharedReady,
        launch_group: PreparedOrdinaryGroup | None,
        inputs: _GroupInputs,
        started: float,
    ) -> SimulationResult:
        if launch_group is None:
            assert ready.preparation is not None
            launch_group = ready.preparation.for_work_item(
                inputs.names, work_item_test_runs(request.work_item)
            )
            _authenticate_planning_disclosure(request, launch_group)
        spec = _LaunchSpec(
            build_result=ready.result,
            bundle=ready.bundle,
            group=launch_group,
            handle=inputs.handle,
            names=inputs.names,
            options=inputs.options,
            access=inputs.access,
            run_directory=run_directory,
            started=started,
            verification_cache=ready.verification_cache,
        )
        return self._claim_and_launch(request, ready.directory, spec)

    def _claim_and_launch(
        self,
        request: WorkExecutionRequest,
        build_directory: Path,
        spec: _LaunchSpec,
        claimed: Path | None = None,
    ) -> SimulationResult:
        """Launch *spec* in the run directory; claim it unless *claimed* is already held."""
        if claimed is not None:
            return self._run_ready_group(request, build_directory, claimed, spec)
        with claimed_attempt_run_directory(request, spec.run_directory) as run_cwd:
            return self._run_ready_group(request, build_directory, run_cwd, spec)

    def _shared_lock(self, key: tuple[Path, str, int]) -> threading.Lock:
        with self._shared_locks_gate:
            return self._shared_locks.setdefault(key, threading.Lock())

    def _recover_shared(
        self, request: WorkExecutionRequest, key: tuple[Path, str, int]
    ) -> _SharedReady | None:
        ready = self._shared_ready.get(key)
        if ready is not None:
            return ready
        recovered = request.bundle_store.recover_shared_build(key[1], key[2])
        if recovered is None:
            return None
        if recovered.result.document["state"] == "design_failure":
            self._shared_failure[key] = recovered_shared_failure(
                recovered.directory, recovered.result
            )
            return None
        assert recovered.bundle is not None and recovered.build_execution is not None
        # Reuse authenticates the bundle in place before runtime inputs are copied
        # from it (ADR 0102).
        cache = BundleVerificationCache()
        verify_bundle_in_place(recovered.bundle, recovered.result, recovered.directory, cache)
        ready = _SharedReady(
            recovered.directory,
            recovered.result,
            recovered.bundle,
            recovered.build_execution,
            verification_cache=cache,
        )
        self._shared_ready[key] = ready
        return ready

    def _build_shared(
        self,
        request: WorkExecutionRequest,
        key: tuple[Path, str, int],
        handle: TargetHandle,
        names: tuple[str, ...],
        execution: SimulationExecution,
        workload: Mapping[str, object],
        started: float,
    ) -> tuple[_SharedReady, PreparedOrdinaryGroup] | SimulationResult:
        build_id = str(uuid.uuid4())
        ordinal, directory = request.bundle_store.allocate_build_attempt_directory(
            key[1], build_id
        )
        attempt = publish_build_attempt(request, directory, BuildScope.shared(build_id, ordinal))
        with execution.ordinary_group(
            handle, names, work_item_test_runs(request.work_item)
        ) as group:
            _authenticate_planning_disclosure(request, group)
            captured = self._compile_and_capture(directory, attempt, group, workload)
            if captured is None:
                return self._shared_build_failure(request, key, directory, attempt, group, started)
        result, bundle = publish_ready(
            request,
            directory,
            attempt,
            captured.artifacts,
            captured.execution_ref,
            time.monotonic() - started,
        )
        cache = BundleVerificationCache()
        verify_bundle_in_place(bundle, result, directory, cache)
        ready = _SharedReady(
            directory, result, bundle, captured.build_execution, group, verification_cache=cache
        )
        self._shared_ready[key] = ready
        return ready, group

    def _compile_and_capture(
        self,
        directory: Path,
        attempt: BundleBuildAttempt,
        group: PreparedOrdinaryGroup,
        workload: Mapping[str, object],
    ) -> _CapturedBuild | None:
        """Compile *group* and capture its evidence; ``None`` when the compile failed."""
        if not group.compile().passed:
            return None
        build_execution = group.build_recovery_document()
        execution_ref = capture_build_execution(
            directory, cast(str, attempt.document["build_attempt_id"]), build_execution
        )
        artifacts = capture_bundle_evidence(
            group.artifact_paths, group.build_root, directory, workload
        )
        return _CapturedBuild(artifacts, execution_ref, build_execution)

    def _shared_build_failure(
        self,
        request: WorkExecutionRequest,
        key: tuple[Path, str, int],
        directory: Path,
        attempt: BundleBuildAttempt,
        group: PreparedOrdinaryGroup,
        started: float,
    ) -> SimulationResult:
        outcome = group.finish_build_failure()
        infrastructure = outcome.infrastructure_failure is not None
        result = publish_failed_build_result(
            request,
            directory,
            attempt,
            outcome,
            time.monotonic() - started,
            infrastructure=infrastructure,
        )
        failure = fresh_shared_failure(directory, result, outcome)
        if not work_item_attempt_requeues(passed=False):
            # An OOM-killed work item attempt is run again: its killed build must not block it.
            self._shared_failure[key] = failure
        return blocked_shared_result(request, failure, time.monotonic() - started)

    @staticmethod
    def _prepare_shared_launch(
        request: WorkExecutionRequest,
        ready: _SharedReady,
        execution: SimulationExecution,
        handle: TargetHandle,
        names: tuple[str, ...],
    ) -> PreparedOrdinaryGroup:
        with execution.ordinary_group(
            handle, names, work_item_test_runs(request.work_item)
        ) as group:
            _authenticate_planning_disclosure(request, group)
            group.bind_authenticated_bundle(ready.build_execution)
        return group

    def _execute_group(
        self,
        request: WorkExecutionRequest,
        build_directory: Path,
        build_attempt: BundleBuildAttempt,
        run_directory: RunDirectory,
    ) -> SimulationResult:
        """Build one work item privately and launch it; an owned run directory spans both.

        The Pre-Sim Command writes into the run directory, so an owned one is claimed before
        it runs. A literal one is only claimed around the launch.
        """
        if not run_directory.owned:
            return self._execute_claimed_group(
                request, build_directory, build_attempt, run_directory, None
            )
        with claimed_attempt_run_directory(request, run_directory) as run_cwd:
            return self._execute_claimed_group(
                request, build_directory, build_attempt, run_directory, run_cwd
            )

    def _execute_claimed_group(
        self,
        request: WorkExecutionRequest,
        build_directory: Path,
        build_attempt: BundleBuildAttempt,
        run_directory: RunDirectory,
        claimed_run_cwd: Path | None,
    ) -> SimulationResult:
        """Build and launch; *claimed_run_cwd* is the claimed owned directory, else ``None``."""
        started = time.monotonic()
        inputs = self._group_inputs(request)
        runs = work_item_test_runs(request.work_item)
        with inputs.execution.ordinary_group(inputs.handle, inputs.names, runs) as group:
            prepared = self._prepare_bundle_artifacts(
                request,
                build_directory,
                build_attempt,
                group,
                inputs,
                started,
                claimed_run_cwd or run_directory.path,
            )
            if isinstance(prepared, SimulationResult):
                return prepared
        build_result, bundle = publish_ready(
            request,
            build_directory,
            build_attempt,
            prepared.artifacts,
            prepared.execution_ref,
            time.monotonic() - started,
        )
        spec = _LaunchSpec(
            build_result=build_result,
            bundle=bundle,
            group=group,
            handle=inputs.handle,
            names=inputs.names,
            options=inputs.options,
            access=inputs.access,
            run_directory=run_directory,
            started=started,
        )
        return self._claim_and_launch(request, build_directory, spec, claimed_run_cwd)

    def _prepare_bundle_artifacts(
        self,
        request: WorkExecutionRequest,
        build_directory: Path,
        build_attempt: BundleBuildAttempt,
        group: PreparedOrdinaryGroup,
        inputs: _GroupInputs,
        started: float,
        run_cwd: Path,
    ) -> _CapturedBuild | SimulationResult:
        """Compile the private build; return its captured evidence or the terminal failure."""
        _authenticate_planning_disclosure(request, group)
        if inputs.access == "legacy-per-test":
            failure = self._legacy_hook_failure(
                request,
                build_directory,
                build_attempt,
                inputs.handle,
                group,
                inputs.names,
                inputs.options,
                started,
                run_cwd,
            )
            if failure is not None:
                return failure
        captured = self._compile_and_capture(
            build_directory, build_attempt, group, inputs.workload
        )
        if captured is None:
            return self._compile_failure(request, build_directory, build_attempt, group, started)
        return captured

    def _group_inputs(self, request: WorkExecutionRequest) -> _GroupInputs:
        target = request_manifest_target(request)
        handle = request.target_handle or TargetCatalog.build(request.project_root).select(
            target["selector"], for_flow="sim"
        )
        if handle.identity != f"{target['vlnv']}#{target['name']}":
            raise SimulationRecordIntegrityError(
                "current Target identity disagrees with record manifest"
            )
        selection = cast(Mapping[str, object], request.work_item["selection"])
        names = cast(tuple[str, ...], selection["names"])
        workload = request_workload(request)
        options = replace(
            simulation_options_from_policy(request.policy, trace=cast(bool, workload["trace"])),
            custom_metrics=self._custom_metrics or None,
        )
        # Build and launch commands name paths relative to the record's Project Root,
        # so they run there.
        execution = (
            self._execution_factory(options)
            if self._execution_factory
            else SimulationExecution(
                invoke=functools.partial(self._invoke, cwd=request.project_root), options=options
            )
        )
        return _GroupInputs(
            handle,
            names,
            work_item_test_runs(request.work_item),
            options,
            execution,
            workload,
            cast(str, workload["pre_sim_build_access"]),
        )

    def _legacy_hook_failure(
        self,
        request: WorkExecutionRequest,
        build_directory: Path,
        build_attempt: BundleBuildAttempt,
        handle: TargetHandle,
        group: PreparedOrdinaryGroup,
        names: tuple[str, ...],
        options: SimulationOptions,
        started: float,
        run_cwd: Path,
    ) -> SimulationResult | None:
        pre_sim = _run_hook(
            handle,
            group.build_root,
            names,
            options,
            run_cwd,
            True,
            commands=frozen_pre_sim_commands(request.manifest),
            test_runs=work_item_test_runs(request.work_item),
            resource_flags=frozen_resource_flags(request.manifest),
        )
        if pre_sim is not None:
            publish_pre_sim_firing(request, pre_sim)
        if pre_sim is None or pre_sim.status == "passed":
            return None
        outcome = pre_sim_failure_outcome(handle.selector, names, pre_sim)
        elapsed = time.monotonic() - started
        return publish_build_failure(request, build_directory, build_attempt, outcome, elapsed)

    def _compile_failure(
        self,
        request: WorkExecutionRequest,
        build_directory: Path,
        build_attempt: BundleBuildAttempt,
        group: PreparedOrdinaryGroup,
        started: float,
    ) -> SimulationResult:
        outcome = group.finish_build_failure()
        elapsed = time.monotonic() - started
        return publish_build_failure(request, build_directory, build_attempt, outcome, elapsed)

    def _run_ready_group(
        self,
        request: WorkExecutionRequest,
        build_directory: Path,
        run_cwd: Path,
        spec: _LaunchSpec,
    ) -> SimulationResult:
        token = request.attempt_id.replace("-", "")
        # Only a group that owns a runtime view has this method (the engine's PreparedOrdinaryGroup).
        runtime_view: Callable[[Path, str], AbstractContextManager[Path]] | None = getattr(
            spec.group, "runtime_view", None
        )
        view = runtime_view(run_cwd, token) if runtime_view is not None else nullcontext(run_cwd)
        with view as effective_cwd:
            return self._run_ready_group_in_view(request, build_directory, effective_cwd, spec)

    def _run_ready_group_in_view(
        self,
        request: WorkExecutionRequest,
        build_directory: Path,
        run_cwd: Path,
        spec: _LaunchSpec,
    ) -> SimulationResult:
        with staged_runtime_inputs(
            request, build_directory, run_cwd, spec.run_directory
        ) as bindings:
            failure = _immutable_hook_failure(request, build_directory, spec, run_cwd, bindings)
            if failure is not None:
                return failure
            link_hook_entries(request, spec.run_directory.path)
            return launch_bundle_attempt(
                request,
                build_directory,
                spec.build_result,
                spec.bundle,
                spec.group,
                run_cwd,
                bindings,
                spec.started,
                cache=spec.verification_cache,
            )


def _authenticate_planning_disclosure(
    request: WorkExecutionRequest, group: PreparedOrdinaryGroup
) -> None:
    authenticate_planning_disclosure(request, group.planning_disclosure)


def _immutable_hook_failure(
    request: WorkExecutionRequest,
    build_directory: Path,
    spec: _LaunchSpec,
    run_cwd: Path,
    bindings: tuple[RuntimeInputBinding, ...],
) -> SimulationResult | None:
    if spec.access != "immutable":
        return None
    fire = functools.partial(
        _run_hook,
        spec.handle,
        spec.group.build_root,
        spec.names,
        spec.options,
        run_cwd,
        commands=frozen_pre_sim_commands(request.manifest),
        test_runs=work_item_test_runs(request.work_item),
        resource_flags=frozen_resource_flags(request.manifest),
    )
    pre_sim = run_immutable_pre_sim(
        fire,
        publish=functools.partial(publish_pre_sim_firing, request),
        guard=functools.partial(compile_surface_guard, spec.group.compile_surface),
    )
    if pre_sim is None or pre_sim.status == "passed":
        return None
    if pre_sim.status == "spawn_error":
        raise SimulationRecordIntegrityError(pre_sim.detail or "Pre-Sim Commands could not start")
    return setup_result(
        request,
        build_directory,
        spec.build_result,
        spec.bundle,
        spec.names,
        bindings,
        pre_sim.detail,
        time.monotonic() - spec.started,
    )


def compile_surface_guard(surface: TargetCompileSurface) -> Callable[[], None]:
    """Snapshot the compile inputs an immutable firing must leave unchanged."""
    before = project_compile_surface(surface)

    def check() -> None:
        if project_compile_surface(surface) != before:
            raise SimulationRecordIntegrityError(
                "Project compile inputs changed during immutable Pre-Sim Commands"
            )

    return check


def launch_bundle_attempt(
    request: WorkExecutionRequest,
    build_directory: Path,
    build_result: BundleBuildResult,
    bundle: SimulatorBundle,
    group: PreparedOrdinaryGroup,
    run_cwd: Path,
    bindings: tuple[RuntimeInputBinding, ...],
    started: float,
    *,
    cache: BundleVerificationCache | None = None,
) -> SimulationResult:
    """Launch the record's bundle in place, verifying it before launch and after exit."""
    checked = verified_before_launch(build_directory, build_result, bundle, cache)
    evidence_root = request.attempt_directory / "execution-evidence"
    # The run's recorded outcome waits for the post-exit check: a bundle changed
    # by the run is refused there, after the run's own verdict.
    with judged_commands_failing_on_error(joinable=True):
        outcome = group.launch_bundle(build_directory, evidence_root, run_cwd)
        verification = checked.after_exit()
    return bundle_result(
        request,
        build_directory,
        build_result,
        bundle,
        verification,
        outcome,
        bindings,
        time.monotonic() - started,
        run_cwd,
    )


def _run_hook(
    handle: TargetHandle,
    build_root: Path,
    names: tuple[str, ...],
    _options: SimulationOptions,
    run_cwd: Path,
    expose_build_root: bool,
    *,
    resource_flags: tuple[str, ...],
    commands: tuple[str, ...] | None = None,
    test_runs: tuple[TestRun, ...] = (),
) -> PreSimEvidence | None:
    return run_pre_sim_commands(
        handle,
        test_names=names,
        build_root=build_root,
        eda_tool=cast(str, getattr(handle, "eda_tool", "")),
        timeout_s=DEFAULT_TIMEOUT_S,
        simulator_environment=simulation_target_environment(handle),
        run_cwd=run_cwd,
        expose_build_root=expose_build_root,
        commands=commands,
        test_runs=test_runs,
        resource_flags=resource_flags,
    )


__all__ = ["SimulationRecordExecutor", "compile_surface_guard", "launch_bundle_attempt"]
