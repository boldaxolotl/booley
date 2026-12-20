"""Unified Simulation Record work-item executor built directly on :class:`SimulationExecution`."""

from __future__ import annotations

import functools
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from booley.flows.base import DEFAULT_TIMEOUT_S
from booley.flows.job_resources import judged_commands_failing_on_error
from booley.flows.sim.build_session import project_compile_surface
from booley.flows.sim.custom_metrics import CustomSimMetric
from booley.flows.sim.live_progress import end_phase
from booley.flows.sim.record.bundle import BundleVerificationCache, verify_bundle_in_place
from booley.flows.sim.record.codec import SimulationRecordIntegrityError
from booley.flows.sim.record.coordinator import WorkExecutionRequest, publish_pre_sim_firing
from booley.flows.sim.record.manifest_view import SimulationRecordManifestView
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
    RecordWorkExecutor,
    SharedBuildFailure,
    SharedBuildMemo,
    SharedReadyBundle,
    authenticate_planning_disclosure,
    blocked_shared_result,
    build_failure_from_outcome,
    bundle_result,
    capture_build_execution,
    capture_bundle_evidence,
    claimed_attempt_run_directory,
    link_hook_entries,
    publish_ready_build_result,
    publish_shared_build_attempt,
    publish_shared_build_failure,
    request_workload,
    setup_result,
    staged_runtime_inputs,
    verified_before_launch,
)
from booley.flows.sim.record.test_run_binding import work_item_test_runs
from booley.flows.sim.runtime_inputs import RuntimeInputBinding
from booley.flows.test_runs import TestRun
from booley.targets.catalog import TargetCatalog, TargetCompileSurface
from booley.targets.domain import TargetHandle

from .contract import SimulationOptions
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
    run_directory: RunDirectory
    started: float
    verification_cache: BundleVerificationCache | None = None


@dataclass(frozen=True, slots=True)
class _GroupInputs:
    handle: TargetHandle
    names: tuple[str, ...]
    #: The work item's concrete Test Runs; ``None`` for a manifest older than v4.
    test_runs: tuple[TestRun, ...] | None
    execution: SimulationExecution
    workload: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class _CapturedBuild:
    """A compiled build's image inventory and compiler evidence."""

    artifacts: list[dict[str, object]]
    execution_ref: dict[str, object]
    build_execution: Mapping[str, object]
    generation: Mapping[str, str]


class SimulationRecordExecutor(RecordWorkExecutor):
    """Execute one Simulation Record work item through :class:`SimulationExecution`."""

    _supported_kinds = frozenset({"ordinary_hdl", "cocotb_batch"})
    _unsupported_kind_message = "HDL record executor supports only ordinary or Cocotb work items"

    def __init__(
        self,
        *,
        invoke: ProcessInvoker,
        execution_factory: Callable[[SimulationOptions], SimulationExecution] | None = None,
        custom_metrics: tuple[CustomSimMetric, ...] | None = None,
    ) -> None:
        super().__init__(custom_metrics=custom_metrics)
        self._invoke = invoke
        self._execution_factory = execution_factory
        self._shared: SharedBuildMemo[PreparedOrdinaryGroup] = SharedBuildMemo()

    def _execute_item(
        self, request: WorkExecutionRequest, run_directory: RunDirectory
    ) -> SimulationResult:
        """Compile one record/invocation variant and launch one isolated item."""
        started = time.monotonic()
        inputs = self._group_inputs(request)
        handle = inputs.handle
        try:
            settled = self._settle_shared(request, inputs, started)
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
        self, request: WorkExecutionRequest, inputs: _GroupInputs, started: float
    ) -> (
        SimulationResult
        | tuple[SharedReadyBundle[PreparedOrdinaryGroup], PreparedOrdinaryGroup | None]
    ):
        """Settle the build through the shared memo; the one lane that configures gets its group."""
        settled = self._shared.settle(
            request,
            build=lambda: self._build_shared(request, inputs, started),
            recover=lambda base: base.with_state(
                self._prepare_shared_launch(
                    request, base, inputs.execution, inputs.handle, inputs.names
                )
            ),
            cross_invocation=False,
        )
        if settled.failure is not None:
            return blocked_shared_result(request, settled.failure, time.monotonic() - started)
        assert settled.ready is not None
        return settled.ready, settled.ready.state if settled.fresh else None

    def _launch_shared(
        self,
        request: WorkExecutionRequest,
        run_directory: RunDirectory,
        ready: SharedReadyBundle[PreparedOrdinaryGroup],
        launch_group: PreparedOrdinaryGroup | None,
        inputs: _GroupInputs,
        started: float,
    ) -> SimulationResult:
        if launch_group is None:
            launch_group = ready.state.for_work_item(
                inputs.names, work_item_test_runs(request.work_item)
            )
            authenticate_planning_disclosure(request, launch_group.planning_disclosure)
        spec = _LaunchSpec(
            build_result=ready.result,
            bundle=ready.bundle,
            group=launch_group,
            handle=inputs.handle,
            names=inputs.names,
            run_directory=run_directory,
            started=started,
            verification_cache=ready.verification_cache,
        )
        with claimed_attempt_run_directory(request, spec.run_directory) as run_cwd:
            return self._run_ready_group(request, ready.directory, run_cwd, spec)

    def _build_shared(
        self, request: WorkExecutionRequest, inputs: _GroupInputs, started: float
    ) -> SharedReadyBundle[PreparedOrdinaryGroup] | SharedBuildFailure:
        directory, attempt = publish_shared_build_attempt(request)
        with inputs.execution.ordinary_group(
            inputs.handle, inputs.names, work_item_test_runs(request.work_item)
        ) as group:
            authenticate_planning_disclosure(request, group.planning_disclosure)
            captured = self._compile_and_capture(directory, attempt, group, inputs.workload)
            if captured is None:
                return publish_shared_build_failure(
                    request,
                    directory,
                    attempt,
                    build_failure_from_outcome(group.finish_build_failure()),
                    time.monotonic() - started,
                )
        result, bundle = publish_ready_build_result(
            request,
            directory,
            attempt,
            captured.artifacts,
            captured.execution_ref,
            time.monotonic() - started,
            generation=captured.generation,
        )
        cache = BundleVerificationCache()
        verify_bundle_in_place(bundle, result, directory, cache)
        return SharedReadyBundle(
            directory, result, bundle, captured.build_execution, group, verification_cache=cache
        )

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
        # After the capture, which refuses a build that authorized no image.
        generation = group.pin_generation(directory)
        return _CapturedBuild(artifacts, execution_ref, build_execution, generation)

    @staticmethod
    def _prepare_shared_launch(
        request: WorkExecutionRequest,
        ready: SharedReadyBundle[None],
        execution: SimulationExecution,
        handle: TargetHandle,
        names: tuple[str, ...],
    ) -> PreparedOrdinaryGroup:
        with execution.ordinary_group(
            handle, names, work_item_test_runs(request.work_item)
        ) as group:
            authenticate_planning_disclosure(request, group.planning_disclosure)
            group.bind_authenticated_bundle(ready.build_execution)
        return group

    def _group_inputs(self, request: WorkExecutionRequest) -> _GroupInputs:
        target = SimulationRecordManifestView(request.manifest).target
        handle = request.target_handle or TargetCatalog.build(request.project_root).select(
            target.selector, for_flow="sim"
        )
        if handle.identity != target.identity:
            raise SimulationRecordIntegrityError(
                "current Target identity disagrees with record manifest"
            )
        selection = cast(Mapping[str, object], request.work_item["selection"])
        names = cast(tuple[str, ...], selection["names"])
        workload = request_workload(request)
        options = self.simulation_options(request)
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
            handle, names, work_item_test_runs(request.work_item), execution, workload
        )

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


def _immutable_hook_failure(
    request: WorkExecutionRequest,
    build_directory: Path,
    spec: _LaunchSpec,
    run_cwd: Path,
    bindings: tuple[RuntimeInputBinding, ...],
) -> SimulationResult | None:
    fire = functools.partial(
        run_pre_sim_commands,
        spec.handle,
        test_names=spec.names,
        build_root=spec.group.build_root,
        eda_tool=cast(str, getattr(spec.handle, "eda_tool", "")),
        timeout_s=DEFAULT_TIMEOUT_S,
        simulator_environment=simulation_target_environment(spec.handle),
        run_cwd=run_cwd,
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


__all__ = ["SimulationRecordExecutor", "compile_surface_guard", "launch_bundle_attempt"]
