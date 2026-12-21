"""Unified Simulation Record work-item executor built directly on :class:`SimulationExecution`."""

from __future__ import annotations

import functools
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from booley.flows.base import DEFAULT_TIMEOUT_S
from booley.flows.sim.build_session import SimulationBuildSlotError, project_compile_surface
from booley.flows.sim.custom_metrics import CustomSimMetric
from booley.flows.sim.live_progress import end_phase
from booley.flows.sim.record.bundle import (
    recorded_generation,
    verify_build_record,
    verify_pinned_image,
)
from booley.flows.sim.record.bundle_store import SharedBuildRecovery, SimulatorBundleStore
from booley.flows.sim.record.checkpoint import CheckpointRecovery
from booley.flows.sim.record.codec import SimulationRecordIntegrityError
from booley.flows.sim.record.coordinator import WorkExecutionRequest, publish_pre_sim_firing
from booley.flows.sim.record.manifest_view import SimulationRecordManifestView
from booley.flows.sim.record.model import (
    BundleBuildAttempt,
    BundleBuildResult,
    SimulationRecordManifest,
    SimulationResult,
    SimulatorBundle,
    frozen_pre_sim_commands,
    frozen_resource_flags,
)
from booley.flows.sim.record.run_directory import RunDirectory
from booley.flows.sim.record.store_records import (
    RecordWorkExecutor,
    ResumedBuildVerificationError,
    SharedBuildFailure,
    SharedBuildMemo,
    SharedReadyBundle,
    authenticate_planning_disclosure,
    blocked_shared_result,
    build_failure_from_outcome,
    bundle_result,
    capture_build_execution,
    claimed_attempt_run_directory,
    hashed_bundle_evidence,
    link_hook_entries,
    publish_ready_build_result,
    publish_shared_build_attempt,
    publish_shared_build_failure,
    request_workload,
    setup_result,
    staged_runtime_inputs,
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
        return SharedReadyBundle(directory, result, bundle, captured.build_execution, group)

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
        artifacts = hashed_bundle_evidence(group.artifact_paths, group.build_root, workload)
        # After the hashing, which refuses a build that authorized no image.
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
            try:
                group.bind_pinned_generation(
                    cast(Mapping[str, str], ready.result.document["build_generation"])
                )
            except SimulationBuildSlotError as exc:
                raise SimulationRecordIntegrityError(str(exc)) from exc
        return group

    def _execution(
        self, options: SimulationOptions, invoke: ProcessInvoker
    ) -> SimulationExecution:
        if self._execution_factory:
            return self._execution_factory(options)
        return SimulationExecution(invoke=invoke, options=options)

    def pinned_build_root(
        self, handle: TargetHandle, generation: Mapping[str, str], *, trace: bool
    ) -> Path:
        """Return the build root of *generation* as this executor would launch it."""
        execution = self._execution(SimulationOptions(trace=trace), self._invoke)
        return execution.pinned_build_root(handle, generation)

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
        # Build and launch commands name paths relative to the record's Project Root,
        # so they run there.
        execution = self._execution(
            self.simulation_options(request),
            functools.partial(self._invoke, cwd=request.project_root),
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
        with staged_runtime_inputs(
            request, spec.group.build_root, run_cwd, spec.run_directory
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
) -> SimulationResult:
    """Launch the build the record pinned in place; its generation is read-only."""
    evidence_root = request.attempt_directory / "execution-evidence"
    outcome = group.launch_bundle(group.build_root, evidence_root, run_cwd)
    return bundle_result(
        request,
        build_directory,
        build_result,
        bundle,
        None,
        outcome,
        bindings,
        time.monotonic() - started,
        run_cwd,
    )


def _resume_refusal(variant_id: str, reason: str) -> ResumedBuildVerificationError:
    label = f" of variant {variant_id!r}" if variant_id else ""
    return ResumedBuildVerificationError(f"original build{label} cannot be reused: {reason}")


def _check_generations(
    variant_id: str,
    recovered: SharedBuildRecovery,
    recovery: CheckpointRecovery,
    ran: tuple[Mapping[str, object], ...],
) -> tuple[str, str]:
    """Return the generation *recovered* pinned once the record agrees on it."""
    pinned = recorded_generation(recovered.result.document)
    if pinned is None:
        raise _resume_refusal(variant_id, "the build records no build generation")
    if any(recorded_generation(result) is None for result in ran):
        raise _resume_refusal(variant_id, "finished results record no build generation")
    if any(recorded_generation(result) != pinned for result in ran):
        raise _resume_refusal(variant_id, "finished results ran on a different build generation")
    kept = cast(Mapping[str, object], recovery.document.get("build_generations", {}))
    if (
        variant_id in kept
        and recorded_generation({"build_generation": kept[variant_id]}) != pinned
    ):
        raise _resume_refusal(variant_id, "the checkpoint records a different build generation")
    return pinned


def _verify_variant(
    store: SimulatorBundleStore,
    variant_id: str,
    recovery: CheckpointRecovery,
    ran: tuple[Mapping[str, object], ...],
    pinned_root: Callable[[Mapping[str, str]], Path],
) -> None:
    recovered = store.recover_shared_build(variant_id, None)
    if recovered is None:
        if ran:
            raise _resume_refusal(variant_id, "the record no longer holds its build")
        return  # Never built: the resume builds it once.
    if recovered.bundle is None:
        return  # A design failure launches nothing.
    verify_build_record(recovered.result, recovered.directory)
    generation, key = _check_generations(variant_id, recovered, recovery, ran)
    try:
        root = pinned_root({"generation": generation, "build_identity_key": key})
    except SimulationBuildSlotError as exc:
        raise SimulationRecordIntegrityError(str(exc)) from exc
    verify_pinned_image(recovered.bundle, root)


def verify_resumed_builds(
    store: SimulatorBundleStore,
    manifest: SimulationRecordManifest,
    recovery: CheckpointRecovery,
    *,
    pinned_root: Callable[[Mapping[str, str]], Path],
) -> None:
    """Refuse a resume that cannot launch every remaining work item on its original build.

    Each build variant with unfinished work must hold one ready build whose pinned generation
    still holds the recorded launch image, and every finished result must have run on it. A
    variant the record never built passes: the resume builds it once. *pinned_root* finds the
    build root of a recorded generation.
    """
    states = {item.work_item_id: item for item in recovery.items}
    unfinished: dict[str, None] = {}
    ran: dict[str, list[Mapping[str, object]]] = {}
    for work_item in cast(tuple[Mapping[str, object], ...], manifest.document["work_items"]):
        variant_id = cast(str, work_item["build_variant_id"])
        item = states[cast(str, work_item["work_item_id"])]
        if item.state != "complete":
            unfinished[variant_id] = None
        elif item.result is not None and item.result.get("bundle_id") is not None:
            ran.setdefault(variant_id, []).append(item.result)
    for variant_id in unfinished:
        try:
            _verify_variant(
                store, variant_id, recovery, tuple(ran.get(variant_id, ())), pinned_root
            )
        except (SimulationRecordIntegrityError, SimulationBuildSlotError) as exc:
            if isinstance(exc, ResumedBuildVerificationError):
                raise
            raise _resume_refusal(variant_id, str(exc)) from exc


__all__ = [
    "SimulationRecordExecutor",
    "compile_surface_guard",
    "launch_bundle_attempt",
    "verify_resumed_builds",
]
