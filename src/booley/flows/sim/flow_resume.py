"""Simulation Record resume (`--resume-from`) for the Simulation Flow.

The validated manifest, never ``progress.json``, decides what resume recovers.
Per-Test-Run coverage Simulation Records resume from unfinished work items;
pre-cutover single-work-item coverage records are refused with a fresh command.
Every record resumes on the build it pinned and is refused, with a fresh command, when
that build cannot be reused.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from booley.flows.endpoint_admission import AdmissionContext
from booley.flows.endpoint_session import default_report_root
from booley.flows.test_runs import TestRun
from booley.runtime.endpoint_execution import EXIT_ERROR, EXIT_SUCCESS, EndpointOutcome
from booley.targets.domain import FuseSocError

from .execution.contract import SimulationOptions
from .execution.record_executor import verify_resumed_builds
from .record import (
    NewSimulationRecordPreviewRequest,
    SimulationRecord,
    SimulationRecordCancellationError,
    SimulationRecordManifest,
    SimulationRecordManifestView,
    SimulationRecordPlan,
    SimulationRecordRecoveryStatus,
    ValidatedResumeManifest,
    mark_resumed,
)
from .record.coverage_execution import (
    CoverageCollectorUnavailableError,
    verify_resumed_coverage_bundle,
)
from .record.model import frozen_pre_sim_commands
from .record.planning import (
    SimulationRecordWorkloadMismatchError,
    WorkloadDiagnostic,
    workload_diagnostic,
)
from .record.store_records import CoverageBundleVerificationError, ResumedBuildVerificationError
from .record_scaffold import SimulationRecordRun, SimulationRecordSteps
from .test_selection import get_test_names

if TYPE_CHECKING:
    from contextlib import ExitStack

    from booley.flows.sim.coverage_invocation import CoverageTargetPlan
    from booley.flows.sim.mode import SimulationMode
    from booley.flows.sim.request import SimRequest
    from booley.flows.sim.verilator_coverage import (
        AuthenticatedSimulationExecutionPort,
        SimulationBuildResult,
    )
    from booley.flows.target_test_plan import TargetTestPlan
    from booley.targets.domain import TargetHandle

    from .execution.record_executor import SimulationRecordExecutor
    from .flow import OrdinarySimulationRecordPlanning, PlannedTarget, PreparedSimulationEndpoint
    from .record import SimulationRecordPolicy
    from .record.checkpoint import CheckpointRecovery
    from .record.coordinator import ResumedBuildCheck
    from .record.store_records import SharedBuildRecoveryStore
    from .test_run_invocation import TestRunInvocation


def _manifest_run_groups(manifest: SimulationRecordManifest) -> tuple[tuple[TestRun, ...], ...]:
    """The Test Runs of each work item, exactly as the manifest froze them."""
    return SimulationRecordManifestView(manifest).test_run_groups


def _simulation_record_recovery_detail(
    status: SimulationRecordRecoveryStatus,
) -> dict[str, object]:
    """Translate record-owned recovery state into the endpoint's flat shape."""
    return {
        "manifest_sha256": status.manifest_sha256,
        "completed": list(status.completed),
        "interrupted": list(status.interrupted),
        "pending": list(status.pending),
    }


def _fresh_simulation_record_recovery_detail(
    validated: ValidatedResumeManifest, observed: SimulationRecordRecoveryStatus
) -> dict[str, object]:
    """Refresh failure presentation without treating the pre-run view as authority."""
    try:
        status = SimulationRecord().inspect_resume(validated)
    except (OSError, ValueError) as exc:
        detail = _simulation_record_recovery_detail(observed)
        detail["recovery_refresh_error"] = str(exc)
        return detail
    return _simulation_record_recovery_detail(status)


class SimulationRecordResumeMixin:
    """Simulation Record resume paths for `SimulateFlow`."""

    if TYPE_CHECKING:
        # Host members SimulateFlow provides; Pyright checks them against the host.
        publication_resources: ExitStack[bool | None]
        endpoint_kind: str
        _args: SimRequest
        _target_handles: dict[str, TargetHandle]
        _resumed_run_cwd: Mapping[str, object] | None
        _test_runs: TestRunInvocation
        _coverage_prepared: Any

        @property
        def args(self) -> SimRequest: ...
        @property
        def _mode(self) -> SimulationMode: ...
        def _target_test_plan(self, target: str) -> TargetTestPlan: ...
        def _coverage_simulation_record_execution(
            self,
            plan: CoverageTargetPlan,
            options: SimulationOptions,
            pre_sim_commands: tuple[str, ...],
        ) -> AuthenticatedSimulationExecutionPort: ...
        def _plan_ordinary_simulation_records(
            self, targets: list[str], test_names_map: dict[str, list[str]]
        ) -> OrdinarySimulationRecordPlanning: ...
        def _coverage_simulation_record_planning(self) -> OrdinarySimulationRecordPlanning: ...
        def _ordinary_simulation_record_executor(self) -> SimulationRecordExecutor: ...
        def _target_handle(self, target: str) -> TargetHandle: ...
        def _coverage_resume_plan(
            self, planning: OrdinarySimulationRecordPlanning
        ) -> SimulationRecordPlan: ...
        def _coverage_simulation_record_run(
            self, planning: OrdinarySimulationRecordPlanning, record_directory: Path | None = None
        ) -> SimulationRecordRun: ...
        def _planning_failure(
            self, errors: Sequence[str], detail: dict[str, Any]
        ) -> EndpointOutcome: ...
        def _ordinary_simulation_record_plan(
            self,
            planned: PlannedTarget,
            test_names_map: dict[str, list[str]],
            *,
            invocation_id: int,
            execution_id: str,
        ) -> SimulationRecordPlan: ...
        def _ordinary_simulation_record_run(
            self, planning: OrdinarySimulationRecordPlanning, record_directory: Path | None = None
        ) -> SimulationRecordRun: ...
        def _simulation_record_policy(self) -> SimulationRecordPolicy: ...
        @staticmethod
        def _simulation_record_cancelled_outcome(
            error: SimulationRecordCancellationError, detail: Mapping[str, object] | None = None
        ) -> EndpointOutcome: ...

    def _refuse_coverage_resume(
        self, validated: ValidatedResumeManifest
    ) -> EndpointOutcome | None:
        """Refuse unsupported coverage Simulation Records, naming the fresh run command."""
        manifest = validated.manifest
        view = SimulationRecordManifestView(manifest)
        if not view.is_coverage:
            return None
        try:
            status = SimulationRecord().inspect_resume(validated)
        except (OSError, ValueError) as exc:
            return EndpointOutcome(
                exit_code=EXIT_ERROR, report_text=f"Simulation Record integrity failure: {exc}"
            )
        reason = _coverage_resume_refusal_reason(view, status)
        if reason is None:
            return None
        command, note = self._new_run_command(validated, view)
        return EndpointOutcome(
            exit_code=EXIT_ERROR,
            report_text=(
                f"sim: cannot resume coverage Simulation Record {status.manifest_path}: "
                f"{reason}\n  {command}\n{note}"
            ),
            detail=_simulation_record_recovery_detail(status),
        )

    def _workload_mismatch_report(
        self, validated: ValidatedResumeManifest, diagnostic: WorkloadDiagnostic
    ) -> str:
        """What changed since the original run, and the command for a new run."""
        view = SimulationRecordManifestView(validated.manifest)
        command, note = self._new_run_command(validated, view)
        return f"{diagnostic.report()}\nStart a new run instead:\n  {command}\n{note}"

    def _new_run_command(
        self, validated: ValidatedResumeManifest, view: SimulationRecordManifestView
    ) -> tuple[str, str]:
        """The command for a new run that repeats the record, and the line after it."""
        selector = view.target.selector
        coverage = " --coverage" if view.is_coverage else ""
        trace = " --trace" if view.trace else ""
        no_waivers = " --no-waivers" if view.no_waivers else ""
        tests = self._frozen_test_run_options(validated.manifest, selector)
        command = (
            f"booley flow sim --target {shlex.quote(selector)}{tests or ''}{coverage}"
            f"{trace}{no_waivers}{self._recorded_report_dir_option(validated)}"
        )
        if self._unnamed_run_is_replaced(validated.manifest, selector):
            note = (
                "This Simulation Record froze the unnamed run of a Target without registered "
                "Tests. The Target registers Tests now: remove them from tests.toml first, or "
                "the command runs them instead."
            )
        elif tests is None:
            note = "Add the original --test/--tests-file selection if you used one."
        elif tests:
            note = (
                "The command names the Test Runs this Simulation Record froze, so the new "
                "run repeats their Test Variants and seeds."
            )
        else:
            note = (
                "This Simulation Record froze the Target's whole default suite, so the "
                "command names no Test Run."
            )
        return command, note

    def _recorded_report_dir_option(self, validated: ValidatedResumeManifest) -> str:
        """`` --report-dir <root>`` unless a run without it would use the record's root."""
        root = validated.report_root
        try:
            if (
                root.resolve()
                == default_report_root(self.endpoint_kind, Path(self.args.work_dir)).resolve()
            ):
                return ""
        except (OSError, RuntimeError, ValueError):
            pass  # the default is unknown, so the command names the root
        return f" --report-dir {shlex.quote(str(root))}"

    def _unnamed_run_is_replaced(self, manifest: SimulationRecordManifest, selector: str) -> bool:
        """Whether the record froze the unnamed run and the Target now registers Tests.

        ``--test`` cannot name that run, so no command repeats it while they exist.
        """
        try:
            runs = [run for group in _manifest_run_groups(manifest) for run in group]
            return [run.test for run in runs] == [None] and bool(
                self._target_test_plan(selector).tests
            )
        except (FuseSocError, ValueError):
            return False

    def _frozen_test_run_options(
        self, manifest: SimulationRecordManifest, selector: str
    ) -> str | None:
        """``--test``/``--seed`` options that repeat the record's Test Runs in a new run.

        None when the manifest's Test Runs cannot be read.  Empty when the
        frozen Test Runs are the Target's whole default suite, in its order
        (a coverage record, planned sorted by Test, ignores order): the plain
        selection then resolves to the same runs.  Any other record (a subset,
        a reordering, a Test Variant, a pinned or drawn seed, a default that
        has since changed) is named run by run, so a new run draws no seed
        again.  The unnamed invocation is named by ``--seed``, or by nothing
        without a seed.
        """
        try:
            runs = [run for group in _manifest_run_groups(manifest) for run in group]
        except ValueError:
            return None
        try:
            defaults = self._target_test_plan(selector).default_runs()
            if SimulationRecordManifestView(manifest).is_coverage:
                whole_suite = sorted(runs, key=lambda run: run.name) == sorted(
                    defaults, key=lambda run: run.name
                )
            else:
                whole_suite = tuple(runs) == defaults
        except (FuseSocError, ValueError):
            # Nothing shows the frozen runs are the default suite, so the command
            # names each of them (test_test_run_resolution_errors).
            whole_suite = False
        if whole_suite:
            return ""
        options: list[str] = []
        for run in runs:
            if run.test is not None:
                options.append(f" {shlex.quote(f'--test={run.name}')}")
            elif run.seed is not None:
                options.append(f" --seed {run.seed}")
        return "".join(options)

    def _replay_simulation_record(
        self, validated: ValidatedResumeManifest
    ) -> tuple[tuple[str, ...], dict[str, list[str]]]:
        """Replace this resume's request with the new-run request the record froze."""
        view = SimulationRecordManifestView(validated.manifest)
        selector = view.target.selector
        runs = tuple(run for group in view.test_run_groups for run in group)
        request = replace(
            self.args,
            resume_from=None,
            target=selector,
            test=tuple(run.name for run in runs if run.test is not None) or None,
            seed=next((run.seed for run in runs if run.test is None), None),
            trace=view.trace,
            coverage=view.is_coverage,
            no_waivers=view.no_waivers,
        )
        request.slug = self.args.slug  # init=False, so replace() dropped it
        self._args = request
        # A resume never resolves tests.toml again nor draws a seed: a removed
        # frozen Test is a changed workload, not a selection error.
        self._test_runs.resolved[(str(Path(request.work_dir)), selector)] = runs
        self._target_handles = {selector: validated.target_handles[0]}
        self._resumed_run_cwd = view.run_cwd
        return (selector,), get_test_names(request.work_dir)

    def _resume_simulation_record(
        self, prepared: PreparedSimulationEndpoint
    ) -> EndpointOutcome | SimulationRecordRun:
        """Plan the replayed record as a new run: a refusal, a preview or the run."""
        validated = prepared.resume
        assert validated is not None, "only a resume reaches this path"
        try:
            observed = SimulationRecord().inspect_resume(validated)
        except (OSError, ValueError) as exc:
            return EndpointOutcome(
                exit_code=EXIT_ERROR, report_text=f"Simulation Record integrity failure: {exc}"
            )
        view = SimulationRecordManifestView(validated.manifest)
        planning = (
            self._coverage_simulation_record_planning()
            if view.is_coverage
            else self._plan_ordinary_simulation_records(
                list(prepared.selected_targets), prepared.test_names_map
            )
        )
        if planning.aggregate_errors:
            return self._planning_failure(planning.aggregate_errors, {"mode": self._mode.value})
        if self.args.dry_run:
            return self._preview_simulation_record_resume(validated, observed, planning)
        return self._resume_simulation_record_run(validated, observed, planning)

    def _preview_simulation_record_resume(
        self,
        validated: ValidatedResumeManifest,
        observed: SimulationRecordRecoveryStatus,
        planning: OrdinarySimulationRecordPlanning,
    ) -> EndpointOutcome:
        status = _simulation_record_recovery_detail(observed)
        view = SimulationRecordManifestView(validated.manifest)
        try:
            plan = (
                self._coverage_resume_plan(planning)
                if view.is_coverage
                else self._ordinary_simulation_record_plan(
                    planning.candidates[0],
                    planning.test_names_map,
                    invocation_id=1,
                    execution_id="",
                )
            )
            diagnostic = workload_diagnostic(validated.manifest, plan.manifest)
        except (OSError, ValueError, RuntimeError) as exc:
            return EndpointOutcome(
                exit_code=EXIT_ERROR,
                report_text=f"Simulation Record resume preview failed: {exc}",
                detail=status,
            )
        status.update(diagnostic.detail)
        if not diagnostic.areas and (
            refusal := self._preview_resume_preflight_refusal(
                validated, observed, plan, view, status
            )
        ):
            return refusal
        lines = _resume_preview_lines(validated, observed, diagnostic.areas)
        if diagnostic.areas:
            lines.append(self._workload_mismatch_report(validated, diagnostic))
        return EndpointOutcome(
            exit_code=EXIT_ERROR if diagnostic.areas else EXIT_SUCCESS,
            detail=status,
            report_text="\n".join(lines),
        )

    def _preview_resume_preflight_refusal(
        self,
        validated: ValidatedResumeManifest,
        observed: SimulationRecordRecoveryStatus,
        plan: SimulationRecordPlan,
        view: SimulationRecordManifestView,
        status: dict[str, object],
    ) -> EndpointOutcome | None:
        request = NewSimulationRecordPreviewRequest(
            plan,
            Path(self.args.work_dir),
            self.args.report_dir,
            self._simulation_record_policy(),
            record_directory=validated.record_directory,
            resumed_build_check=(
                None
                if view.is_coverage
                else self._resumed_build_check(self._target_handle(view.target.selector))
            ),
        )
        try:
            SimulationRecord().preflight(request)
        except ResumedBuildVerificationError as exc:
            return self._simulation_record_resume_failure(validated, observed, exc)
        except (OSError, ValueError) as exc:
            return _resume_run_cwd_refusal(exc, status)
        if view.is_coverage:
            return self._verify_coverage_resume_bundle(validated, observed, view)
        return None

    def _resumed_build_check(self, handle: TargetHandle) -> ResumedBuildCheck:
        """The check that a continued ordinary record can launch on its pinned build."""
        executor = self._ordinary_simulation_record_executor()

        def check(
            store: SharedBuildRecoveryStore,
            manifest: SimulationRecordManifest,
            recovery: CheckpointRecovery,
        ) -> None:
            trace = SimulationRecordManifestView(manifest).trace
            verify_resumed_builds(
                store,
                manifest,
                recovery,
                pinned_root=lambda generation: executor.pinned_build_root(
                    handle, generation, trace=trace
                ),
            )

        return check

    def _verify_coverage_resume_bundle(
        self,
        validated: ValidatedResumeManifest,
        observed: SimulationRecordRecoveryStatus,
        view: SimulationRecordManifestView,
    ) -> EndpointOutcome | None:
        plans = {plan.handle.identity: plan for plan in self._coverage_prepared.targets}
        target_plan = plans.get(view.target.identity)
        assert target_plan is not None, "prepared coverage resume has a target plan"
        trace = view.trace
        commands = frozen_pre_sim_commands(validated.manifest)

        def execution() -> AuthenticatedSimulationExecutionPort:
            return self._coverage_simulation_record_execution(
                target_plan, SimulationOptions(trace=trace), commands
            )

        def collector_check() -> SimulationBuildResult:
            return execution().check_collector_identity()

        def pinned_root(generation: Mapping[str, str]) -> Path:
            return execution().pinned_build_root(generation, trace=trace)

        try:
            SimulationRecord.verify_resumed_coverage_bundle(
                validated,
                lambda store, manifest, recovery: verify_resumed_coverage_bundle(
                    store,
                    manifest,
                    recovery,
                    collector_check=collector_check,
                    pinned_root=pinned_root,
                ),
            )
        except (CoverageBundleVerificationError, CoverageCollectorUnavailableError) as exc:
            return self._simulation_record_resume_failure(validated, observed, exc)
        return None

    def _resume_simulation_record_run(
        self,
        validated: ValidatedResumeManifest,
        observed: SimulationRecordRecoveryStatus,
        planning: OrdinarySimulationRecordPlanning,
    ) -> SimulationRecordRun:
        """The resumed run into the record's own directory, behind its origin lock."""
        view = SimulationRecordManifestView(validated.manifest)
        record_run = (
            self._coverage_simulation_record_run(
                planning, record_directory=validated.record_directory
            )
            if view.is_coverage
            else self._ordinary_simulation_record_run(
                planning, record_directory=validated.record_directory
            )
        )

        def start(
            admission: AdmissionContext,
            invocation: Path,
            manifest_published: Callable[[Path], None],
        ) -> SimulationRecordSteps | EndpointOutcome:
            lock_error = self._lock_simulation_record_resume_origin(validated, observed)
            if lock_error is not None:
                return lock_error
            if view.is_coverage:
                bundle_error = self._verify_coverage_resume_bundle(validated, observed, view)
                if bundle_error is not None:
                    return bundle_error
            steps = record_run.start(admission, invocation, manifest_published)
            assert isinstance(steps, SimulationRecordSteps), "a resumed start never refuses"

            def run() -> EndpointOutcome:
                result = steps.run()
                result.detail.update(_fresh_simulation_record_recovery_detail(validated, observed))
                return result

            return replace(steps, run=run)

        return replace(
            record_run,
            refusal="sim: no admission context",
            refusal_detail=_simulation_record_recovery_detail(observed),
            progress_operation="publish Simulation progress",
            start=start,
            failure=lambda error, _invocation: self._simulation_record_resume_failure(
                validated, observed, error
            ),
        )

    def _lock_simulation_record_resume_origin(
        self, validated: ValidatedResumeManifest, observed: SimulationRecordRecoveryStatus
    ) -> EndpointOutcome | None:
        # The destination lock is already held; also hold the resumed origin until final
        # publication ends.
        try:
            self.publication_resources.enter_context(
                SimulationRecord().resume_origin_lock(validated)
            )
            # Under the origin lock, so the Flow-start cleanup cannot claim the origin first.
            mark_resumed(validated.origin_invocation)
        except (OSError, ValueError) as exc:
            return EndpointOutcome(
                exit_code=EXIT_ERROR,
                report_text=f"Simulation Record resume origin is busy: {exc}",
                detail=_simulation_record_recovery_detail(observed),
                refused=True,
            )
        return None

    def _simulation_record_resume_failure(
        self,
        validated: ValidatedResumeManifest,
        observed: SimulationRecordRecoveryStatus,
        error: Exception,
    ) -> EndpointOutcome:
        detail = _fresh_simulation_record_recovery_detail(validated, observed)
        if isinstance(error, SimulationRecordCancellationError):
            return self._simulation_record_cancelled_outcome(error, detail)
        message = str(error)
        if isinstance(error, SimulationRecordWorkloadMismatchError):
            detail.update(error.diagnostic.detail)
            message = self._workload_mismatch_report(validated, error.diagnostic)
        elif isinstance(error, ResumedBuildVerificationError):
            command, note = self._new_run_command(
                validated, SimulationRecordManifestView(validated.manifest)
            )
            message = f"{error}\nStart a new run instead:\n  {command}\n{note}"
        return EndpointOutcome(
            exit_code=EXIT_ERROR,
            report_text=f"Simulation Record resume failed: {message}",
            detail=detail,
        )


def _coverage_resume_refusal_reason(
    view: SimulationRecordManifestView, status: SimulationRecordRecoveryStatus
) -> str | None:
    if view.work_item_kind == "coverage_test_run" and view.coverage_merge_work_item_ids:
        return None
    unfinished = view.unfinished_work_item_ids(status)
    if unfinished:
        item_id = unfinished[0]
        state = "interrupted" if item_id in status.interrupted else "pending"
        return (
            f"it was recorded as one whole-Target coverage work item with no recorded result "
            f"(work item {item_id} is {state}; the run was interrupted or is still running). "
            "Resuming would rebuild and re-run every test, so start a new run instead:"
        )
    return (
        "it was recorded as one whole-Target coverage work item and cannot be resumed; "
        "start a new run instead:"
    )


def _resume_preview_lines(
    validated: ValidatedResumeManifest,
    observed: SimulationRecordRecoveryStatus,
    areas: Sequence[str],
) -> list[str]:
    return [
        f"manifest: {validated.path}",
        f"completed: {len(observed.completed)}",
        f"interrupted: {len(observed.interrupted)}",
        *_unfinished_test_run_lines(validated.manifest, observed.interrupted),
        f"pending: {len(observed.pending)}",
        *_unfinished_test_run_lines(validated.manifest, observed.pending),
        f"mismatches: {len(areas)}",
    ]


def _unfinished_test_run_lines(
    manifest: SimulationRecordManifest, work_item_ids: tuple[str, ...]
) -> list[str]:
    """One line per Test Run of the named work items, in manifest order."""
    view = SimulationRecordManifestView(manifest)
    return [
        f"  {run.name}"
        for item_id, group in zip(view.work_item_ids, view.test_run_groups, strict=True)
        if item_id in work_item_ids
        for run in group
    ]


def _resume_run_cwd_refusal(error: Exception, status: dict[str, object]) -> EndpointOutcome:
    """Return the real run's failure for a record with work left and an unusable run_cwd."""
    return EndpointOutcome(
        exit_code=EXIT_ERROR,
        report_text=f"Simulation Record resume failed: {error}",
        detail=status,
    )
