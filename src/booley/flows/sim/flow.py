# pyright: reportIncompatibleMethodOverride=true, reportIncompatibleVariableOverride=true
# The directive makes a mismatch between SimulateFlow and the host declarations in
# elab_only.py, flow_resume.py, standalone.py and test_selection.py a type error; keep it.
"""SimulateFlow — BooleyFlow for running RTL simulation.

Runs RTL simulation for one or more configs via the Edalize sim flow + a
EDA-tool-specific run-half (sim.verilator_run / sim.iverilog_run).
Supports multi-config sequential execution, per-test filtering, dry-run mode,
cycle count extraction, and structured JSON reporting.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, ClassVar, cast

from booley.config.project_config import lookup_target_section
from booley.core.boundary import BoundaryError
from booley.core.build_paths import work_root_for
from booley.core.directories import make_directories
from booley.core.file_lock import LockContentionError
from booley.flows import flow_inputs, state_retention
from booley.flows.base import ResultCardLink
from booley.flows.cli_help import CliHelp
from booley.flows.display import format_flow_display_label
from booley.flows.endpoint_admission import AdmissionContext
from booley.flows.job_estimates import JobRequest, sim_job_request, sim_resource_flags
from booley.flows.prepared_invocation import PreparedExecution, PreparedInvocation
from booley.flows.progress_lifecycle import (
    ProgressLifecycle,
    ProgressPublicationError,
    progress_document,
)
from booley.flows.request import FlowRequest
from booley.flows.sim.acceptance import publish_simulation_record_projections
from booley.flows.sim.bwave_registration import register_trace_sessions
from booley.flows.sim.cli import SimArguments
from booley.flows.sim.config import (
    resolve_pre_sim_build_access,
    resolve_pre_sim_commands,
    resolve_pre_sim_concurrency,
    resolve_sim_build_timeout_ms,
    resolve_sim_trace_convert_timeout_ms,
)
from booley.flows.sim.coverage_invocation import CoverageTargetPlan
from booley.flows.sim.custom_metrics import CustomSimMetric, load_custom_sim_metrics
from booley.flows.sim.live_progress import (
    LiveProgressSink,
    current_progress,
    install_progress,
    publish_checkpoint,
)
from booley.flows.sim.record.run_directory_sweep import sweep_dead_run_directories
from booley.flows.sim.record_reports import sim_result_card_links
from booley.flows.sim.request import SimRequest
from booley.flows.sim.verilator_coverage import AuthenticatedSimulationExecutionPort
from booley.flows.target_test_plan import TargetTestPlan
from booley.flows.target_test_suite import resolve_target_test_suite
from booley.flows.test_runs import TestRun
from booley.runtime import job_slots
from booley.runtime.endpoint_execution import (
    EXIT_CANCELLED,
    EXIT_ERROR,
    EXIT_SUCCESS,
    EndpointOutcome,
    ExecutionResult,
    normalize_completion_error,
)
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import FuseSocError, TargetHandle

from ..base import BuiltinFlow
from ..baseline_worktree import git_full_sha
from ..invocation import default_timeout_ms
from .build import SimulationBuildPreparationError
from .coverage_provenance import coverage_preflight_digest
from .coverage_transaction import (
    CoverageProgress,
    coverage_evaluation_digest,
    freeze_coverage_evaluation,
)
from .elab_only import ElabOnlyMixin
from .execution import SimulationExecution, SimulationOptions
from .execution.contract import SelectedTestRuns, SimulationPreview, SimulationSelection
from .execution.engine import TRACE_CLEANUP_MARGIN_S, simulation_target_slots
from .execution.record_executor import SimulationRecordExecutor
from .flow_resume import SimulationRecordResumeMixin
from .mode import SimulationMode
from .pre_sim_presentation import pre_sim_integrity_failure, published_pre_sim_outcome
from .record import (
    ManifestTarget,
    NewSimulationRecordPreview,
    NewSimulationRecordPreviewRequest,
    NewSimulationRecordRunRequest,
    SimulationRecord,
    SimulationRecordBatchError,
    SimulationRecordCancellationError,
    SimulationRecordIntegrityError,
    SimulationRecordManifest,
    SimulationRecordManifestView,
    SimulationRecordOutcome,
    SimulationRecordOutcomeView,
    SimulationRecordPlan,
    SimulationRecordPolicy,
    ValidatedResumeManifest,
    simulation_run_kept,
    validate_resume_manifest,
)
from .record.coverage_execution import CoverageAggregateError, CoverageAggregateExecutor
from .record.flow_planning import (
    plan_coarse_simulation_record,
    plan_ordinary_hdl_simulation_record,
)
from .record.planning import SimulationRecordWorkloadMismatchError
from .record.store_records import CoverageBundleVerificationError
from .record_presentation import (
    FailedCoverageTarget,
    coverage_failure_outcome,
    coverage_target_outcome,
    simulation_record_detail,
    simulation_record_report,
)
from .record_scaffold import SimulationRecordRun, SimulationRecordSteps, group_disclosures
from .standalone import StandaloneMixin
from .test_run_invocation import TestRunInvocation
from .test_selection import SimulationTestSelectionMixin, get_test_names, get_test_skips
from .watchdog_sizing import simulation_job_time_budget_s

logger = logging.getLogger(__name__)


def _coverage_request_target(request: NewSimulationRecordPreviewRequest) -> ManifestTarget:
    """Expose the typed Target projection from one immutable record request."""
    manifest_view = SimulationRecordManifestView(request.plan.manifest)
    return manifest_view.target


def _coverage_request_selector(request: NewSimulationRecordPreviewRequest) -> str:
    return _coverage_request_target(request).selector


def _coverage_preflight_findings_outcome(findings: Sequence[Any]) -> EndpointOutcome:
    """Exit-2 outcome that reports every atomic coverage preflight finding."""
    return EndpointOutcome(
        exit_code=2,
        report_text="\n".join(item.message for item in findings),
        detail={
            "findings": [
                {"code": item.code, "pointer": item.pointer, "message": item.message}
                for item in findings
            ]
        },
    )


def _simulation_record_preview_entry(preview: NewSimulationRecordPreview) -> dict[str, object]:
    """Summarize one new-record preview for the dry-run report and detail."""
    entry: dict[str, object] = {
        "target": dict(preview.target),
        "work_items": len(preview.work_items),
        "build_variants": len(preview.build_variants),
        "prerequisites": len(preview.prerequisites),
    }
    if preview.diagnostics:
        entry["warnings"] = list(preview.diagnostics)
    return entry


def _simulation_record_preview_outcome(
    previews: Sequence[dict[str, object]], planning_errors: Sequence[str] = ()
) -> EndpointOutcome:
    """Build the non-mutating dry-run outcome for *previews* and any planning errors."""
    detail: dict[str, Any] = {"record_preview": list(previews), "mutated": False}
    lines: list[str] = []
    for item in previews:
        lines.append(
            f"{cast(Mapping[str, object], item['target'])['selector']}: "
            f"{item['work_items']} pending work item(s)"
        )
        for warning in cast(Sequence[str], item.get("warnings") or ()):
            lines.append(f"  warning: {warning}")
    if planning_errors:
        detail["aggregate_errors"] = list(planning_errors)
        lines.append("Dry-run planning failed: " + "; ".join(planning_errors))
    return EndpointOutcome(
        exit_code=EXIT_ERROR if planning_errors else EXIT_SUCCESS,
        detail=detail,
        report_text="\n".join(lines),
    )


@dataclass(frozen=True, slots=True)
class PreparedSimulationEndpoint:
    """Read-only all-Target preflight retained through endpoint execution."""

    targets: tuple[TargetHandle, ...]
    resume: ValidatedResumeManifest | None
    selected_targets: tuple[str, ...]
    test_names_map: dict[str, list[str]]


@dataclass(frozen=True, slots=True)
class PlannedTarget:
    """One Target previewed once for this invocation, in the checkout it runs in."""

    selector: str
    handle: TargetHandle
    preview: SimulationPreview


@dataclass(frozen=True, slots=True)
class OrdinarySimulationRecordPlanning:
    """What an ordinary run resolved before reserving anything; its run and dry run reuse it."""

    candidates: tuple[PlannedTarget, ...]
    test_names_map: dict[str, list[str]]
    aggregate_errors: tuple[str, ...] = ()


_DEFAULT_TIMEOUT_MS = default_timeout_ms("sim")


@dataclass(frozen=True)
class SimulationRecordInvocation(PreparedInvocation):
    """A Simulation run whose Targets were prepared and authorized before admission."""

    flow: SimulateFlow
    prepared: PreparedSimulationEndpoint

    borrows_admission: ClassVar[bool] = True

    def run(self, admission: object | None) -> EndpointOutcome:
        return self.flow.run_prepared_simulation(self.prepared, admission)

    def job_requests(self) -> tuple[JobRequest, ...] | None:
        return self.flow.simulation_record_job_requests(self.prepared)


class SimulateFlow(
    ElabOnlyMixin,
    SimulationRecordResumeMixin,
    SimulationTestSelectionMixin,
    StandaloneMixin,
    BuiltinFlow[SimRequest],
):
    """Run RTL simulation for one or more Targets."""

    target_help: str = flow_inputs.SIM_TARGET_HELP

    def __init__(
        self,
        *,
        coverage_execution: Callable[
            [TargetHandle, SimulationOptions, tuple[str, ...]],
            AuthenticatedSimulationExecutionPort,
        ]
        | None = None,
    ) -> None:
        super().__init__()
        self._coverage_execution_factory = coverage_execution

    @classmethod
    def result_card_links(
        cls,
        worktree: Path,
        report_path: Path | None,
        report: Mapping[str, Any] | None,  # noqa: ARG003
        *,
        features: frozenset[str] = frozenset(),  # noqa: ARG003 — required by BuiltinFlow.result_card_links
    ) -> tuple[ResultCardLink, ...]:
        """Waveform links or unbuilt-store notes for this finished Simulation Job."""
        return sim_result_card_links(worktree, report_path)

    def _start_invocation(self, request: FlowRequest | None = None) -> None:
        """Start an invocation with no Simulation Record outcomes: only this Flow keeps them."""
        super()._start_invocation(request)
        self._simulation_record_outcomes: tuple[Any, ...] = ()
        # Targets whose projection could not be published, with the error: they stay pending.
        self._projection_failures: list[tuple[SimulationRecordOutcome, Exception]] = []

    def begin_invocation(self) -> None:
        """Start this invocation's Test Run decisions afresh.

        Resolved Test Runs (drawn seeds included) belong to one request. A reused Flow
        object must resolve the next request itself, never reuse these. The
        Flow's other per-request state restarts here too, so no invocation reads
        what an earlier one prepared.
        """
        self._test_runs = TestRunInvocation()
        self._current_published_pre_sim_keys: set[tuple[str, str, str, int]] = set()
        self._coverage_prepared: Any = None
        self._test_names_map: dict[str, list[str]] = {}
        self._resolved_build_timeout_ms: int | None = None
        self._target_handles: dict[str, TargetHandle] = {}
        self._resumed_run_cwd: Mapping[str, object] | None = None
        self._work_item_plans: dict[str, TargetTestPlan] = {}
        self._standalone_plan_recipe = None
        self._custom_sim_metrics: tuple[CustomSimMetric, ...] = ()

    request_type = SimRequest
    argument_adapter = SimArguments
    report_schema = "booley.simulation-report/v3"
    target_required = False

    name: str = "sim"
    description: str = (
        "Run RTL simulation for one or more Targets. Set mode=elab_only to "
        "compile, elaborate, and link the ordinary untraced simulator image "
        "without running tests, or mode=elab_only_standalone to add the "
        "reusable-module sweep. "
        "Do NOT use --trace for initial pass/fail checks — tracing adds "
        "overhead and is only useful after a failure, when you need waveforms "
        "for debugging via the B-Wave (`bwave`) MCP tool."
    )
    cli_help: ClassVar[CliHelp | None] = CliHelp(
        summary=(
            "Compile and run the RTL simulation tests of one or more Targets and report "
            "pass or fail for each test. Use it to check that a change still passes its tests. "
            "Add --mode elab-only to check that the design compiles and elaborates "
            "without running tests, or --mode elab-only-standalone to also sweep the "
            "reusable modules on their own. Leave --trace off for pass/fail runs: "
            "tracing slows simulation, so enable it only to capture waveforms of a "
            "failing test, then inspect them with `bwave`."
        ),
        example="booley flow sim --target sim_soc --test reset",
    )
    code_modifying: bool = False

    # Simulation is memory-admitted as a Sandbox job.
    def _resolve_job_class(self) -> str:
        """Simulation is a memory-admitted Sandbox workload."""
        return job_slots.CLASS_MEMORY

    def report_run_kept(self, run: state_retention.HeldRun) -> bool:
        """Keep an unfinished or resumed Simulation run folder from the Flow-start cleanup."""
        return simulation_run_kept(run)

    def own_build_trees(self) -> frozenset[Path] | None:
        """Every build tree this Simulation run can lease; the Flow-start cleanup keeps them."""
        slots = self._selected_build_trees(simulation_target_slots)
        if slots is None:
            return None
        if not self._standalone_requested():
            return slots
        return slots | {work_root_for(self.args.work_dir, "sim", "standalone", variant="sweep")}

    def _next_invocation_dir(self, report_dir: Path) -> Path:
        """Acquire the Simulation producer lock before publishing its directory."""
        from .record_reports import simulation_record_invocation_lock

        endpoint_dir = report_dir / self.name
        make_directories(endpoint_dir)
        existing = (
            int(path.name.removeprefix(".pruned-"))
            for path in endpoint_dir.iterdir()
            if path.name.removeprefix(".pruned-").isdigit()
        )
        number = max(existing, default=0) + 1
        while number <= 1_000_000:
            invocation = endpoint_dir / str(number)
            # The attempt stack releases the lock on every exit that does not
            # publish the directory: a raced number or any mkdir failure.
            with ExitStack() as attempt:
                try:
                    attempt.enter_context(simulation_record_invocation_lock(invocation))
                    invocation.mkdir()
                except (LockContentionError, FileExistsError):
                    number += 1
                    continue
                self.publication_resources.push(attempt.pop_all())
                return invocation
        raise RuntimeError("Simulation invocation reservation ceiling exceeded")

    def _publish_projection(self, outcome: SimulationRecordOutcome) -> bool:
        """Publish one Target's ``simulation.json`` before anything reports the Target complete.

        A failure keeps the Target pending: it is recorded for the run's completion errors and
        the caller leaves the Target out of progress and the card.
        """
        try:
            publish_simulation_record_projections((outcome,))
        except (OSError, ValueError, RuntimeError) as error:
            self._projection_failures.append((outcome, error))
            return False
        return True

    def _with_projection_failures(self, result: EndpointOutcome) -> EndpointOutcome:
        """Report each Target whose projection failed: a completion error and a pending Target."""
        if not self._projection_failures:
            return result
        for outcome, error in self._projection_failures:
            view = SimulationRecordOutcomeView(outcome)
            normalize_completion_error(
                result,
                error,
                "publish Simulation Record projections",
                path=view.simulation_report_path,
            )
        pending = result.detail.get("pending_targets")
        failed_views = [SimulationRecordOutcomeView(item) for item, _ in self._projection_failures]
        result.detail["pending_targets"] = [
            *(cast(list[str], pending) if isinstance(pending, list) else []),
            *(view.target.selector for view in failed_views),
        ]
        return result

    def finish_execution(
        self, prepared: PreparedExecution, outcome: EndpointOutcome
    ) -> ExecutionResult:
        """Register the published Targets' bwave traces, then report: the invocation's final step.

        ``work_dir`` is the candidate checkout, never the cwd or BOOLEY_DIR.
        """
        if self._simulation_record_outcomes:
            register_trace_sessions(self._simulation_record_outcomes, Path(self.args.work_dir))
        return super().finish_execution(prepared, outcome)

    def _capture_cycle_report(self, outcomes: Sequence[SimulationRecordOutcome]) -> None:
        if self.cycle_report_json is not None:
            return
        try:
            # A Target whose projection failed keeps its measured counts.
            views = [
                SimulationRecordOutcomeView(outcome)
                for outcome in (*outcomes, *(failed for failed, _ in self._projection_failures))
            ]
            rows = {
                view.target.selector: [
                    {"test": item.test, "cycle_count": item.cycle_count}
                    for item in view.observations
                ]
                for view in views
            }
            self.cycle_report_json = json.dumps({"cycle_counts": rows}) if rows else "{}"
        except Exception:  # optional metadata cannot change verdict or acceptance
            logger.warning("Simulation cycle count metadata unavailable", exc_info=True)
            self.cycle_report_json = '{"cycle_counts_error":"unavailable"}'

    def refresh_report_detail(self, result: EndpointOutcome) -> None:
        """Bind the records' artifact references to this invocation's directory."""
        outcomes = self._simulation_record_outcomes
        invocation = self._reserved_invocation_dir
        if outcomes and invocation is not None:
            result.detail["records"] = simulation_record_detail(
                outcomes, invocation, custom_metrics=self._custom_sim_metrics
            )

    def prepare_endpoint_invocation(self) -> PreparedInvocation | EndpointOutcome:
        """Prepare a Simulation Record; elaboration-only modes keep the Target-selection invocation."""
        if self._mode.elaborates_only:
            return super().prepare_endpoint_invocation()
        prepared = self.prepare_simulation_endpoint()
        if isinstance(prepared, EndpointOutcome):
            return prepared
        return SimulationRecordInvocation(self, prepared)

    def memory_job_requests(self, handles: tuple[TargetHandle, ...]) -> tuple[JobRequest, ...]:
        """An elaboration-only Job runs no simulator process: its preparation and build are sized."""
        flags = self._resource_flags()
        return tuple(
            JobRequest("sim", handle.selector, test_runs=(), flags=flags) for handle in handles
        )

    def simulation_record_job_requests(
        self, prepared: PreparedSimulationEndpoint
    ) -> tuple[JobRequest, ...] | None:
        """What a prepared Simulation Record runs; ``None`` when that is not known yet.

        A resume is not sized from its Test Runs before admission.
        """
        if prepared.resume is not None:
            return None
        flags = self._resource_flags()
        try:
            pre_sim_commands = bool(resolve_pre_sim_commands(self.args.work_dir))
            return tuple(
                sim_job_request(
                    self._registered_test_plan(target, prepared.test_names_map),
                    self._resolve_test_runs(target, prepared.test_names_map),
                    flags=flags,
                    pre_sim_commands=pre_sim_commands,
                )
                for target in prepared.selected_targets
            )
        except (FuseSocError, OSError, ValueError):
            return None

    def work_item_job_request(
        self, selector: str, runs: Sequence[TestRun], flags: tuple[str, ...]
    ) -> JobRequest | None:
        """What one Simulation Record work item runs, to size its own Memory Reservation.

        *flags* come from the frozen manifest, never from ``args`` (a resume
        reads them there). ``None`` when the Target does not resolve.
        """
        try:
            if selector not in self._work_item_plans:
                self._work_item_plans[selector] = self._target_test_plan(selector)
            return sim_job_request(self._work_item_plans[selector], runs, flags=flags)
        except (FuseSocError, OSError, ValueError):
            return None

    def manifest_names_targets(self) -> bool:
        """An explicit resume reads its Targets from the manifest."""
        return self.args.resume_from is not None

    def prepare_simulation_endpoint(self) -> PreparedSimulationEndpoint | EndpointOutcome:
        """Resolve every Target before reservation or admission."""
        try:
            if self.args.resume_from is not None:
                return self._prepare_resume(self.args.resume_from)
            handles = self._refuse_before_planning()
            if isinstance(handles, EndpointOutcome):
                handles.detail["mode"] = self._mode.value
                return handles
            selected = tuple(handle.selector for handle in handles)
            return PreparedSimulationEndpoint(handles, None, selected, self._test_names_map)
        except (FuseSocError, OSError, ValueError) as exc:
            return EndpointOutcome(
                exit_code=EXIT_ERROR, report_text=f"sim Simulation Record preflight failed: {exc}"
            )

    def _prepare_resume(self, manifest: Path) -> PreparedSimulationEndpoint | EndpointOutcome:
        """A resume replays its manifest instead of running the shared preamble."""
        if (refusal := self._build_access_refusal()) is not None:
            return refusal
        resume = validate_resume_manifest(manifest, project_root=Path(self.args.work_dir))
        if (refusal := self._refuse_coverage_resume(resume)) is not None:
            return refusal
        selected, test_names_map = self._replay_simulation_record(resume)
        self._validate_simulation_knobs()
        if (
            SimulationRecordManifestView(resume.manifest).is_coverage
            and (refusal := self._prepare_coverage()) is not None
        ):
            return refusal
        return PreparedSimulationEndpoint(resume.target_handles, resume, selected, test_names_map)

    def _build_access_refusal(self) -> EndpointOutcome | None:
        """Refuse the Pre-Sim build access Doctor fails, before any mode or resume builds."""
        try:
            resolve_pre_sim_build_access(self.args.work_dir)
        except BoundaryError as exc:
            return EndpointOutcome(exit_code=EXIT_ERROR, report_text=f"sim: {exc}", refused=True)
        return None

    def _validate_simulation_knobs(self) -> None:
        """Raise on a malformed budget, Pre-Sim Commands, or custom-metrics knob before any spawn."""
        self._effective_build_timeout_ms()
        resolve_sim_trace_convert_timeout_ms(self.args.work_dir)
        resolve_pre_sim_commands(self.args.work_dir)
        resolve_pre_sim_concurrency(self.args.work_dir)
        self._custom_sim_metrics = load_custom_sim_metrics(Path(self.args.work_dir))

    def _selected_target_handles(self) -> tuple[TargetHandle, ...]:
        """The selection, remembered for this checkout's per-Target lookups."""
        handles = super()._selected_target_handles()
        self._target_handles = {handle.selector: handle for handle in handles}
        return handles

    def _no_target_text(self) -> str:
        return (
            "sim: --target is required. Pass --target <name> (or a "
            "comma-separated list); list available Targets with `booley targets`."
        )

    def _refuse_request(self, handles: tuple[TargetHandle, ...]) -> EndpointOutcome | None:
        """Mode arguments, then a simulate run's test selection, knobs and coverage preflight."""
        if (refusal := self._build_access_refusal()) is not None:
            return refusal
        coverage = getattr(self.args, "coverage", False)
        simulates = self._mode is SimulationMode.SIMULATE
        if coverage and not simulates:
            return EndpointOutcome(
                exit_code=EXIT_ERROR, report_text="Coverage requires simulation mode", refused=True
            )
        if not coverage and (refusal := self._validate_mode_args()) is not None:
            return refusal
        if not simulates:
            return None
        targets = [handle.selector for handle in handles]
        self.set_report_targets(targets)
        self._test_names_map = get_test_names(self.args.work_dir)
        if (
            refusal := self._validate_prepared_selection(targets, self._test_names_map)
        ) is not None:
            return refusal
        self._validate_simulation_knobs()
        return self._prepare_coverage() if coverage else None

    def run_prepared_simulation(
        self, prepared: PreparedSimulationEndpoint, admission: object | None
    ) -> EndpointOutcome:
        """Run one immutable preflight with its explicitly borrowed admission."""
        if prepared.resume is not None:
            simulation_record = self._resume_simulation_record(prepared)
        elif getattr(self.args, "coverage", False):
            simulation_record = self._coverage_simulation_record()
        else:
            simulation_record = self._ordinary_simulation_record(prepared)
        # Refusals and dry runs are answered first: they reserve no invocation.
        result = (
            simulation_record
            if isinstance(simulation_record, EndpointOutcome)
            else self._with_live_progress(
                lambda: self._execute_simulation_record(admission, simulation_record)
            )
        )
        if prepared.resume is not None:
            origin_report = prepared.resume.path
            return self._attach_published_pre_sim(
                result, origin_report if origin_report.is_file() else None
            )
        result.detail["mode"] = self._mode.value
        return self._attach_published_pre_sim(result)

    def _record_pre_sim_firing(self, key: tuple[str, str, str, int]) -> None:
        """Record only the firings durably published by this execution."""
        self._current_published_pre_sim_keys.add(key)

    def _attach_published_pre_sim(
        self, result: EndpointOutcome, origin_report: Path | None = None
    ) -> EndpointOutcome:
        """Attach hook evidence even when no terminal Simulation Record outcome exists."""
        from .record import collect_pre_sim_firings

        invocation = self._reserved_invocation_dir
        if invocation is None:
            return result
        try:
            paths = sorted((invocation / "targets").glob("*/simulation.json"))
            if len(paths) > 4000:
                raise SimulationRecordIntegrityError(
                    "invocation Simulation Record count exceeds bound"
                )
            if origin_report is not None:
                paths.append(origin_report)
            firings = collect_pre_sim_firings(*paths)
        except (OSError, ValueError) as exc:
            return self._retain_pre_sim_after_scan_error(result, exc)
        return self._project_published_pre_sim(result, firings, invocation)

    def _project_published_pre_sim(self, result, firings, invocation) -> EndpointOutcome:
        if not firings:
            return result
        firings = {firing.key: firing for firing in firings}
        keys = frozenset(self._current_published_pre_sim_keys)
        return published_pre_sim_outcome(result, firings, keys, invocation)

    def _retain_pre_sim_after_scan_error(
        self, result: EndpointOutcome, error: Exception
    ) -> EndpointOutcome:
        # A failed scan cannot vouch for a terminal result.
        firings = tuple(
            replace(firing, terminal=False)
            for outcome in self._simulation_record_outcomes
            for firing in outcome.pre_sim_firings
        )
        retained = False
        if firings:
            try:
                result = self._project_published_pre_sim(
                    result, firings, self._reserved_invocation_dir
                )
                retained = True
            except (OSError, ValueError):
                pass
        self._simulation_record_outcomes = ()
        return pre_sim_integrity_failure(result, error, retain_hook_evidence=retained)

    # The definition's floor under ``job_time_budget_s``.
    default_timeout: ClassVar[int] = (_DEFAULT_TIMEOUT_MS // 1000) * 2 + TRACE_CLEANUP_MARGIN_S

    @classmethod
    def job_time_budget_s(cls, arguments: Mapping[str, Any], work_dir: Path | None) -> int:
        """Whole-invocation Simulation budget with mode-aware stage budgets."""
        work_dir = Path.cwd() if work_dir is None else work_dir
        return simulation_job_time_budget_s(
            arguments,
            work_dir,
            timeout_ms=cls._call_timeout_ms(arguments, work_dir),
            target_count=cls._requested_target_count(arguments),
        )

    @property
    def _mode(self) -> SimulationMode:
        """Effective mode without erasing whether the caller supplied it."""
        return self.args.mode or SimulationMode.SIMULATE

    def _effective_timeout_ms(self) -> int:
        """Resolve the per-test timeout in ms.

        Precedence: explicit ``--timeout-ms`` CLI/MCP arg > ``[flows.sim]``
        ``timeout_ms`` in booley.toml (F4) > :data:`_DEFAULT_TIMEOUT_MS`. Mirrors
        ``AsicSynthesizeFlow._timeout_ms`` so a large core can persist a higher
        sim budget instead of passing ``--timeout-ms`` on every call.
        """
        return self._timeout_ms()

    def _effective_build_timeout_ms(self) -> int:
        """Resolve and freeze the invocation-wide simulator-image build budget."""
        if self._resolved_build_timeout_ms is None:
            self._resolved_build_timeout_ms = resolve_sim_build_timeout_ms(self.args.work_dir)
        return self._resolved_build_timeout_ms

    def _resource_flags(self) -> tuple[str, ...]:
        """Coverage and tracing change a simulation's footprint; key history by them."""
        return sim_resource_flags(coverage=self.args.coverage, trace=self.args.trace)

    def _get_timeout(self) -> int:
        """Wrapper timeout in seconds, derived from the effective timeout (ms).

        The child runner owns the actual simulator wall-clock budget. Every
        caller that spawns a traced simulation passes its own explicit timeout.
        """
        return self._effective_timeout_ms() // 1000

    def _cocotb_module_for_target(self, target: str) -> str | None:
        """The Target's declared ``cocotb_module``, from a cheap ``.core`` read.

        Cocotb-ness is detected from the Target's flow options, never marked
        in tests.toml.
        This cheap read backs validation, dry-run previews and the batch-vs-loop
        dispatch *before* resolution; the run itself re-reads the *resolved*
        flow options (``ResolvedTarget.cocotb_module``) as the authority
        (keeping enumeration cheap and resolution authoritative). ``None`` for a
        non-cocotb Target or when the read fails (degrades to the SV path).
        """
        try:
            handle = self._target_handle(target)
            options = TargetCatalog.build(self.args.work_dir).inspect(handle).flow_options
        except Exception:  # noqa: BLE001 — best-effort cheap read; degrades to non-cocotb
            return None
        module = options.get("cocotb_module")
        return module if isinstance(module, str) and module else None

    def is_cocotb_target(self, target: str) -> bool:
        """True when *target* declares a ``cocotb_module`` (a Cocotb Target)."""
        return self._cocotb_module_for_target(target) is not None

    def _plan_ordinary_simulation_records(
        self, targets: list[str], test_names_map: dict[str, list[str]]
    ) -> OrdinarySimulationRecordPlanning:
        """Preview every Target before anything is reserved."""
        candidates, errors = self._preview_targets(
            targets, lambda target: self._test_run_selection(target, test_names_map)
        )
        return OrdinarySimulationRecordPlanning(tuple(candidates), test_names_map, tuple(errors))

    def _preview_targets(
        self, targets: Sequence[str], selection: Callable[[str], SimulationSelection]
    ) -> tuple[list[PlannedTarget], list[str]]:
        """Preview one checkout's selected Simulation Targets, once each."""
        planned: list[PlannedTarget] = []
        errors: list[str] = []
        execution = self._simulation_execution()
        for target in targets:
            try:
                handle = self._target_handle(target)
                preview = execution.preview(handle, selection(target))
            except (FuseSocError, SimulationBuildPreparationError, OSError, ValueError) as exc:
                errors.append(f"{target}: {exc}")
                continue
            planned.append(PlannedTarget(target, handle, preview))
        return planned, errors

    def _run(self) -> EndpointOutcome:
        """Run an elaboration-only mode; simulate mode always runs a prepared Simulation Record."""
        # prepare_endpoint_invocation sends every simulate-mode coverage run to
        # run_prepared_simulation; only elaboration-only modes reach this path.
        result = self._run_elab_only()
        result.detail["mode"] = self._mode.value
        return result

    def _prepare_coverage(self) -> EndpointOutcome | None:
        from booley.flows.sim.coverage_invocation import (
            CoverageInvocationRequest,
            coverage_project_context,
            prepare_coverage_invocation,
        )

        try:
            context = coverage_project_context(self.args.work_dir)
            selection = self._selected_target_selection()
            prepared = prepare_coverage_invocation(
                CoverageInvocationRequest(
                    tuple(self._requested_targets()),
                    tests=self.args.test or None,
                    test_runs=self._coverage_test_runs(selection.handles),
                    trace=self.args.trace,
                    no_waivers=self.args.no_waivers,
                ),
                context,
                selection=selection,
            )
        except (ValueError, OSError, FuseSocError) as exc:
            return EndpointOutcome(exit_code=2, report_text=f"Coverage Preflight: {exc}")
        if prepared.plan is None:
            return _coverage_preflight_findings_outcome(prepared.findings)
        self._coverage_prepared = prepared.plan
        for plan in prepared.plan.targets:
            self._record_eda_tool(plan.handle.selector, plan.handle.eda_tool)
        return None

    def _coverage_test_runs(
        self, handles: Sequence[TargetHandle]
    ) -> dict[str, tuple[TestRun, ...]]:
        """The Test Runs this invocation resolved for each coverage Target.

        Every selector form is collected: several Test Variants of one Test,
        pinned seeds and ``test@xN``. A request the Target cannot run raises
        (``ValueError`` or ``FuseSocError``), and coverage preflight reports
        it: collecting the Tests' defaults instead would ignore the request.
        """
        test_names_map = get_test_names(self.args.work_dir)
        resolved: dict[str, tuple[TestRun, ...]] = {}
        for handle in handles:
            cached = self._test_runs.resolved.get((str(Path(self.args.work_dir)), handle.selector))
            runs = (
                cached
                if cached is not None
                else self._resolve_test_runs(handle.selector, test_names_map)
            )
            if all(run.test is not None for run in runs):
                resolved[handle.selector] = runs
        return resolved

    def _coverage_simulation_record_planning(self) -> OrdinarySimulationRecordPlanning:
        """Preview every prepared coverage Target before anything is reserved."""
        plans = {plan.handle.selector: plan for plan in self._coverage_prepared.targets}
        # Each coverage Test Run gets its own work item, in collection order,
        # so each observation binds to its own run.
        candidates, errors = self._preview_targets(
            list(plans), lambda target: SelectedTestRuns(plans[target].test_runs)
        )
        return OrdinarySimulationRecordPlanning(tuple(candidates), {}, tuple(errors))

    def _coverage_resume_plan(
        self, planning: OrdinarySimulationRecordPlanning
    ) -> SimulationRecordPlan:
        plans = {plan.handle.identity: plan for plan in self._coverage_prepared.targets}
        planned = planning.candidates[0]
        return self._coverage_simulation_record_plan(
            plans[planned.handle.identity], planned.preview, invocation_id=1, execution_id=""
        )

    def _coverage_simulation_record(self) -> EndpointOutcome | SimulationRecordRun:
        """Plan the prepared coverage run: a refusal, a preview or the run."""
        planning = self._coverage_simulation_record_planning()
        outcome = self._finish_planning(
            planning.aggregate_errors,
            lambda: self._preview_coverage_simulation_records(planning),
            {},
        )
        return outcome or self._coverage_simulation_record_run(planning)

    def _preview_coverage_simulation_records(
        self, planning: OrdinarySimulationRecordPlanning
    ) -> EndpointOutcome:
        """Preview one coverage Simulation Record per planned Target.

        Reserves no invocation directory, publishes no manifest, registers no
        record with the execution adapter, and builds or simulates nothing.
        """
        plans = {plan.handle.identity: plan for plan in self._coverage_prepared.targets}
        simulation_record = SimulationRecord()
        try:
            requests = [
                NewSimulationRecordPreviewRequest(
                    # Placeholder ids: a preview reserves no invocation and
                    # starts no execution, so neither is ever read.
                    self._coverage_simulation_record_plan(
                        plans[planned.handle.identity],
                        planned.preview,
                        invocation_id=1,
                        execution_id="",
                    ),
                    Path(self.args.work_dir),
                    self.args.report_dir,
                    self._simulation_record_policy(),
                )
                for planned in planning.candidates
            ]
            previews = [
                _simulation_record_preview_entry(simulation_record.preview(request))
                for request in requests
            ]
        except (OSError, ValueError, RuntimeError) as exc:
            return EndpointOutcome(
                exit_code=EXIT_ERROR,
                report_text=f"Simulation Record coverage preview failed: {exc}",
            )
        try:
            for request in requests:
                simulation_record.preflight(request)
        except (OSError, ValueError) as exc:
            # The real run's failure, with every Target still pending.
            return coverage_failure_outcome(
                (),
                exc,
                pending=[_coverage_request_selector(item) for item in requests],
                custom_metrics=self._custom_sim_metrics,
            )
        outcome = _simulation_record_preview_outcome(previews, planning.aggregate_errors)
        outcome.detail["coverage"] = True
        return outcome

    def _coverage_simulation_record_run(
        self, planning: OrdinarySimulationRecordPlanning, record_directory: Path | None = None
    ) -> SimulationRecordRun:
        """Describe running each native coverage selection as per-Test-Run items plus merge."""
        prepared = self._coverage_prepared
        assert self.args.report_dir is not None, "prepared Flow requires a report root"

        def start(
            admission: AdmissionContext,
            invocation: Path,
            manifest_published: Callable[[Path], None],
        ) -> SimulationRecordSteps:
            progress = CoverageProgress(
                invocation, tuple(plan.handle.selector for plan in prepared.targets)
            )

            def run() -> EndpointOutcome:
                progress.checkpoint()
                simulation_record, requests = self._coverage_simulation_record_session(
                    planning,
                    admission,
                    invocation,
                    manifest_published,
                    record_directory=record_directory,
                )
                return self._execute_coverage_simulation_record_requests(
                    simulation_record, requests, progress
                )

            return SimulationRecordSteps(
                lambda phase: progress.checkpoint(complete=True, phase=phase),
                run,
                finished=lambda result: (
                    result.exit_code != EXIT_ERROR
                    and len(progress.outcomes) == len(progress.targets)
                ),
            )

        return SimulationRecordRun(
            refusal="sim: coverage Simulation Record has no borrowed admission context",
            refusal_detail={},
            progress_operation="publish coverage progress",
            start=start,
            failure=lambda error, _invocation: EndpointOutcome(
                exit_code=EXIT_ERROR,
                report_text=f"Simulation Record coverage planning failed: {error}",
            ),
            paths_on_success=True,
        )

    def _coverage_simulation_record_session(
        self,
        planning: OrdinarySimulationRecordPlanning,
        admission: AdmissionContext,
        invocation: Path,
        manifest_published: Callable[[Path], None] | None = None,
        *,
        record_directory: Path | None = None,
    ) -> tuple[SimulationRecord, list[NewSimulationRecordRunRequest]]:
        """Build the coverage coordinator and its planned Target requests."""
        prepared = self._coverage_prepared
        plans = {
            plan.handle.identity: freeze_coverage_evaluation(plan) for plan in prepared.targets
        }
        executor = CoverageAggregateExecutor(
            plans=plans,
            execution_factory=self._coverage_simulation_record_execution,
            custom_metrics=self._custom_sim_metrics or None,
        )
        simulation_record = SimulationRecord(
            executor,
            manifest_published=manifest_published,
            work_item_request=self.work_item_job_request,
        )
        execution_id = str(admission.execution_id or "")
        previews = {planned.handle.identity: planned.preview for planned in planning.candidates}
        requests = [
            NewSimulationRecordRunRequest(
                self._coverage_simulation_record_plan(
                    plan, previews[identity], int(invocation.name), execution_id
                ),
                Path(self.args.work_dir),
                self.args.report_dir,
                self._simulation_record_policy(),
                invocation,
                admission,
                record_directory=record_directory,
                pre_sim_firing_published=self._record_pre_sim_firing,
            )
            for identity, plan in plans.items()
        ]
        return simulation_record, requests

    def _execute_coverage_simulation_record_requests(
        self,
        simulation_record: SimulationRecord,
        requests: list[NewSimulationRecordRunRequest],
        progress: CoverageProgress,
    ) -> EndpointOutcome:
        """Preflight, publish, and execute coverage Simulation Records in Target order."""
        outcomes: list[SimulationRecordOutcome] = []
        try:
            for index, outcome in enumerate(simulation_record.iter_batch(requests)):
                request = requests[index]
                try:
                    target = coverage_target_outcome(outcome)
                except (OSError, ValueError) as exc:
                    return self._coverage_simulation_record_failure(
                        outcomes, requests, index, request, exc, failed_outcome=outcome
                    )
                if not self._publish_projection(outcome):
                    continue
                outcomes.append(outcome)
                progress.outcomes.append(target)
                try:
                    progress.checkpoint()
                except (OSError, ValueError) as exc:
                    return self._coverage_progress_failure(
                        outcomes, requests, index, progress, exc
                    )
        except SimulationRecordBatchError as exc:
            return self._coverage_batch_error(outcomes, requests, exc)
        return self._simulation_record_endpoint_outcome(outcomes)

    def _coverage_batch_error(
        self,
        outcomes: list[SimulationRecordOutcome],
        requests: list[NewSimulationRecordRunRequest],
        error: SimulationRecordBatchError,
    ) -> EndpointOutcome:
        if error.phase == "publish":
            raise error.cause from error.cause.__cause__
        if error.request.record_directory is not None and isinstance(
            error.cause, (SimulationRecordWorkloadMismatchError, CoverageBundleVerificationError)
        ):
            raise error.cause from error.cause.__cause__
        if error.phase == "preflight":
            return coverage_failure_outcome(
                (),
                error.cause,
                invocation=self._reserved_invocation_dir,
                pending=[_coverage_request_selector(item) for item in requests],
                custom_metrics=self._custom_sim_metrics,
            )
        if isinstance(error.cause, SimulationRecordCancellationError):
            self._capture_cycle_report(outcomes)
            return coverage_failure_outcome(
                outcomes, error.cause, custom_metrics=self._custom_sim_metrics
            )
        return self._coverage_simulation_record_failure(
            outcomes, requests, error.index, error.request, error.cause
        )

    def _coverage_progress_failure(
        self,
        outcomes: list[SimulationRecordOutcome],
        requests: list[NewSimulationRecordRunRequest],
        index: int,
        progress: CoverageProgress,
        error: Exception,
    ) -> EndpointOutcome:
        result = self._simulation_record_endpoint_outcome(outcomes)
        result.detail = dict(result.detail)
        result.detail["pending_targets"] = [
            _coverage_request_selector(item) for item in requests[index + 1 :]
        ]
        return normalize_completion_error(
            result,
            error,
            "publish coverage progress",
            path=progress.invocation_dir / "progress.json",
        )

    def _coverage_simulation_record_failure(
        self,
        outcomes: list[SimulationRecordOutcome],
        requests: list[NewSimulationRecordRunRequest],
        index: int,
        request: NewSimulationRecordRunRequest,
        error: Exception,
        *,
        failed_outcome: SimulationRecordOutcome | None = None,
    ) -> EndpointOutcome:
        """Report a fatal coverage run without inventing a terminal Simulation result."""
        self._simulation_record_outcomes = tuple(outcomes)
        self._capture_cycle_report(
            (*outcomes, failed_outcome) if failed_outcome is not None else outcomes
        )
        failed = FailedCoverageTarget(
            _coverage_request_selector(request),
            self._coverage_failure_evaluation(request, error),
            failed_outcome,
        )
        return coverage_failure_outcome(
            outcomes,
            error,
            invocation=self._reserved_invocation_dir,
            pending=[_coverage_request_selector(item) for item in requests[index + 1 :]],
            failed=failed,
            custom_metrics=self._custom_sim_metrics,
        )

    def _coverage_failure_evaluation(
        self, request: NewSimulationRecordRunRequest, error: Exception
    ) -> str | None:
        """Preserve nested evaluation or derive policy before an outcome exists."""
        if isinstance(error, CoverageAggregateError):
            return cast(str, error.detail["evaluation"])
        identity = _coverage_request_target(request).identity
        matches = [
            plan for plan in self._coverage_prepared.targets if plan.handle.identity == identity
        ]
        if len(matches) != 1:
            return None
        return "not_requested" if matches[0].criterion is None else "blocked"

    def _coverage_simulation_record_execution(
        self,
        plan: CoverageTargetPlan,
        options: SimulationOptions,
        pre_sim_commands: tuple[str, ...],
    ) -> AuthenticatedSimulationExecutionPort:
        from booley.flows.sim.verilator_coverage_execution import VerilatorCoverageExecution

        return (
            self._coverage_execution_factory(plan.handle, options, pre_sim_commands)
            if self._coverage_execution_factory is not None
            else VerilatorCoverageExecution(
                plan.handle,
                invoke=self._execute_boundary,
                options=options,
                pre_sim_commands=pre_sim_commands,
            )
        )

    def _coverage_simulation_record_plan(
        self,
        plan: CoverageTargetPlan,
        preview: SimulationPreview,
        invocation_id: int,
        execution_id: str,
    ) -> SimulationRecordPlan:
        inspection = TargetCatalog.build(plan.handle.project_root).inspect(plan.handle)
        preview = replace(preview, groups=(plan.selected_tests,), run_groups=(plan.test_runs,))
        return plan_coarse_simulation_record(
            handle=plan.handle,
            inspection=inspection,
            preview=preview,
            selected_tests=plan.selected_tests,
            required_suite=plan.declared_tests,
            revision=git_full_sha("HEAD", plan.handle.project_root) or "unversioned",
            invocation_id=invocation_id,
            execution_id=execution_id,
            trace=self.args.trace,
            kind="coverage_test_run",
            required_suite_catalog_backed=True,
            no_waivers=self.args.no_waivers,
            evaluation_sha256=coverage_evaluation_digest(plan),
            coverage_preflight_sha256=coverage_preflight_digest(plan),
            recorded_run_cwd=self._resumed_run_cwd,
        )

    def _ordinary_simulation_record(
        self, prepared: PreparedSimulationEndpoint
    ) -> EndpointOutcome | SimulationRecordRun:
        """Plan the prepared simulate-mode Simulation Record: a refusal, a preview or the run."""
        planning = self._plan_ordinary_simulation_records(
            list(prepared.selected_targets), prepared.test_names_map
        )
        outcome = self._finish_planning(
            planning.aggregate_errors,
            lambda: self._preview_ordinary_simulation_records(planning),
            {},
        )
        if outcome is not None:
            return outcome
        assert self.args.report_dir is not None, "prepared Flow requires a report root"
        return self._ordinary_simulation_record_run(planning)

    def _execute_simulation_record(
        self, admission: object | None, simulation_record: SimulationRecordRun
    ) -> EndpointOutcome:
        """Run one Simulation Record kind through the steps every kind shares.

        Admission check, invocation reservation, published-manifest tracking,
        the progress lifecycle and failure normalization live here; a kind
        supplies only what differs. Each Target's projection is published as its
        run returns, so progress lists a Target complete only once its
        ``simulation.json`` exists; a Target whose projection failed stays pending
        and the run ends ``aborted`` with a completion error.
        """
        if not isinstance(admission, AdmissionContext):
            return EndpointOutcome(
                exit_code=EXIT_ERROR,
                report_text=simulation_record.refusal,
                detail=dict(simulation_record.refusal_detail),
            )
        invocation = self.reserve_invocation_dir()
        assert invocation is not None
        sweep_dead_run_directories(invocation, Path(self.args.work_dir))
        published: list[Path] = []
        result: EndpointOutcome | None = None
        try:
            started = simulation_record.start(
                admission, invocation, self._manifest_publisher(published)
            )
            if isinstance(started, EndpointOutcome):
                return started
            with ProgressLifecycle(started.terminal) as lifecycle:
                result = self._with_projection_failures(started.run())
                if started.finished(result) and not self._projection_failures:
                    lifecycle.complete()
                return (
                    self._with_simulation_record_paths(result, published)
                    if simulation_record.paths_on_success or self._projection_failures
                    else result
                )
        except (OSError, ValueError, RuntimeError) as exc:
            if result is not None and isinstance(exc, ProgressPublicationError):
                # The result exists; only publishing its terminal progress failed.
                result = normalize_completion_error(
                    result,
                    exc.__cause__ if isinstance(exc.__cause__, Exception) else exc,
                    simulation_record.progress_operation,
                    path=invocation / "progress.json",
                )
            else:
                result = self._with_projection_failures(simulation_record.failure(exc, invocation))
            return self._with_simulation_record_paths(result, published)

    def _with_live_progress(self, run: Callable[[], EndpointOutcome]) -> EndpointOutcome:
        """Bind execution observations to the original destination invocation."""
        args = self._args
        if args is None or getattr(args, "dry_run", False) or current_progress() is not None:
            return run()
        if not hasattr(args, "work_dir"):
            return run()
        invocation = self.reserve_invocation_dir()
        if invocation is None:
            return run()
        sink = LiveProgressSink(
            invocation / "progress.json",
            Path(self.args.work_dir),
            os.environ.get("BOOLEY_RUN_ID", ""),
        )
        with install_progress(sink):
            result = run()
        if sink.error is not None:
            result.detail["observation_error"] = sink.error
        return result

    def _manifest_publisher(self, published: list[Path]) -> Callable[[Path], None]:
        """Retain committed paths even when console publication is unavailable."""

        def publish(path: Path) -> None:
            path = path.resolve()
            if path in published:
                return
            published.append(path)
            if self._console_publication_requested:
                with suppress(OSError, ValueError):
                    print(
                        f"Simulation Record manifest: {path.resolve()}",
                        file=sys.stderr,
                        flush=True,
                    )

        return publish

    def _report_destination(self) -> Path | None:
        """Reserve and name this run's ``report.json``; call it only before ``write_report``."""
        args = self._args
        if args is None or getattr(args, "dry_run", False):
            return None
        if getattr(args, "report_dir", None) is None:
            return None
        try:
            # Reserves the directory write_report later fills, so the path is this run's report.
            invocation = self.reserve_invocation_dir()
        except (OSError, ValueError, RuntimeError):
            return None
        return None if invocation is None else (invocation / "report.json").resolve()

    def _with_simulation_record_paths(
        self, result: EndpointOutcome, published: Sequence[Path] = ()
    ) -> EndpointOutcome:
        lines = [result.report_text] if result.report_text else []
        existing = set(result.report_text.splitlines())
        for path in published:
            line = f"  manifest: {path.resolve()}"
            if line not in existing:
                lines.append(line)
                existing.add(line)
        report = self._report_destination()
        if report is not None and f"  report: {report}" not in existing:
            lines.append(f"  report: {report}")
        result.report_text = "\n".join(lines)
        return result

    def _ordinary_simulation_record_executor(self) -> SimulationRecordExecutor:
        return SimulationRecordExecutor(
            invoke=self._execute_boundary, custom_metrics=self._custom_sim_metrics or None
        )

    def _ordinary_simulation_record_run(
        self, planning: OrdinarySimulationRecordPlanning, record_directory: Path | None = None
    ) -> SimulationRecordRun:
        """Describe running every planned Target as one ordinary Simulation Record."""
        targets = [planned.selector for planned in planning.candidates]
        outcomes: list[SimulationRecordOutcome] = []

        def start(
            admission: AdmissionContext,
            invocation: Path,
            manifest_published: Callable[[Path], None],
        ) -> SimulationRecordSteps:
            simulation_record = SimulationRecord(
                self._ordinary_simulation_record_executor(),
                manifest_published=manifest_published,
                work_item_request=self.work_item_job_request,
            )

            def run() -> EndpointOutcome:
                self._write_simulation_record_progress(
                    targets, outcomes, phase="starting", complete=False
                )
                candidate_requests = self._candidate_simulation_record_requests(
                    planning, invocation, admission, record_directory
                )
                self._run_ordinary_simulation_record_batch(
                    simulation_record,
                    candidate_requests,
                    outcomes=outcomes,
                    checkpoint=lambda: self._write_simulation_record_progress(
                        targets, outcomes, phase="running", complete=False
                    ),
                )
                return self._simulation_record_endpoint_outcome(outcomes)

            return SimulationRecordSteps(
                lambda phase: self._write_simulation_record_progress(
                    targets, outcomes, phase=phase, complete=True
                ),
                run,
            )

        return SimulationRecordRun(
            refusal="sim: Simulation Record has no borrowed admission context",
            refusal_detail={},
            progress_operation="publish simulation progress",
            start=start,
            failure=lambda error, _invocation: self._ordinary_simulation_record_failure(
                error, outcomes
            ),
        )

    def _ordinary_simulation_record_failure(
        self, error: Exception, outcomes: list[SimulationRecordOutcome]
    ) -> EndpointOutcome:
        """Report an ordinary Simulation Record that stopped before any result existed."""
        self._capture_cycle_report(outcomes)
        if isinstance(error, SimulationRecordCancellationError):
            return self._simulation_record_cancelled_outcome(error)
        detail: dict[str, object] = (
            {
                "records": simulation_record_detail(
                    outcomes, custom_metrics=self._custom_sim_metrics
                )
            }
            if outcomes
            else {}
        )
        return EndpointOutcome(
            exit_code=EXIT_ERROR,
            detail=detail,
            report_text=f"Simulation Record execution failed: {error}",
        )

    @staticmethod
    def _simulation_record_cancelled_outcome(
        error: SimulationRecordCancellationError, detail: Mapping[str, object] | None = None
    ) -> EndpointOutcome:
        return EndpointOutcome(
            exit_code=EXIT_CANCELLED, detail=dict(detail or {}), report_text=str(error)
        )

    def _candidate_simulation_record_requests(
        self,
        planning: OrdinarySimulationRecordPlanning,
        invocation: Path,
        admission: AdmissionContext,
        record_directory: Path | None = None,
    ) -> list[NewSimulationRecordRunRequest]:
        execution_id = str(admission.execution_id or "")
        requests = []
        for planned in planning.candidates:
            plan = self._ordinary_simulation_record_plan(
                planned,
                planning.test_names_map,
                invocation_id=int(invocation.name),
                execution_id=execution_id,
            )
            self._record_simulation_record_tool(plan.manifest)
            requests.append(
                NewSimulationRecordRunRequest(
                    plan,
                    Path(self.args.work_dir),
                    self.args.report_dir,
                    self._simulation_record_policy(),
                    invocation,
                    admission,
                    pre_sim_firing_published=self._record_pre_sim_firing,
                    record_directory=record_directory,
                    resumed_build_check=(
                        None
                        if record_directory is None
                        else self._resumed_build_check(self._target_handle(planned.selector))
                    ),
                )
            )
        return requests

    def _run_ordinary_simulation_record_batch(
        self,
        simulation_record: SimulationRecord,
        candidates: Sequence[NewSimulationRecordRunRequest],
        *,
        outcomes: list[SimulationRecordOutcome] | None = None,
        checkpoint: Callable[[], None] | None = None,
    ) -> list[SimulationRecordOutcome]:
        completed = outcomes if outcomes is not None else []
        try:
            for outcome in simulation_record.iter_batch(candidates):
                if self._publish_projection(outcome):
                    completed.append(outcome)
                    if checkpoint is not None:
                        checkpoint()
        except SimulationRecordBatchError as exc:
            raise exc.cause from exc.cause.__cause__
        return completed

    def _write_simulation_record_progress(
        self,
        targets: Sequence[str],
        outcomes: Sequence[SimulationRecordOutcome],
        *,
        phase: str,
        complete: bool,
    ) -> None:
        invocation = self.reserve_invocation_dir()
        if invocation is None:
            return
        views = [SimulationRecordOutcomeView(outcome) for outcome in outcomes]
        self._publish_progress(
            targets,
            [view.target.selector for view in views],
            simulation_record_detail(outcomes, custom_metrics=self._custom_sim_metrics),
            phase=phase,
            complete=complete,
        )

    def _publish_progress(
        self,
        targets: Sequence[str],
        completed: Sequence[str],
        detail: dict[str, Any],
        *,
        phase: str,
        complete: bool,
    ) -> None:
        """Publish one `progress.json` checkpoint of the invocation's record."""
        invocation = self.reserve_invocation_dir()
        if invocation is None:
            return
        payload = progress_document(
            flow=self.name,
            run_id=os.environ.get("BOOLEY_RUN_ID", ""),
            phase=phase,
            targets=targets,
            completed_targets=completed,
            detail=detail,
            extra={"mode": self._mode.value},
        )
        if complete != bool(payload["complete"]):
            raise ValueError("sim progress complete and phase disagree")
        publish_checkpoint(invocation / "progress.json", payload)

    def _preview_ordinary_simulation_records(
        self, planning: OrdinarySimulationRecordPlanning
    ) -> EndpointOutcome:
        """Preview ordinary records without reserving or mutating report state."""
        previews = []
        requests = []
        simulation_record = SimulationRecord()
        try:
            for planned in planning.candidates:
                plan = self._ordinary_simulation_record_plan(
                    planned, planning.test_names_map, invocation_id=1, execution_id=""
                )
                request = NewSimulationRecordPreviewRequest(
                    plan,
                    Path(self.args.work_dir),
                    self.args.report_dir,
                    self._simulation_record_policy(),
                )
                requests.append(request)
                previews.append(
                    _simulation_record_preview_entry(simulation_record.preview(request))
                )
        except (OSError, ValueError, RuntimeError) as exc:
            return EndpointOutcome(
                exit_code=EXIT_ERROR, report_text=f"Simulation Record preview failed: {exc}"
            )
        try:
            for request in requests:
                simulation_record.preflight(request)
        except (OSError, ValueError) as exc:
            return self._ordinary_simulation_record_failure(exc, [])
        return _simulation_record_preview_outcome(previews, planning.aggregate_errors)

    def _ordinary_simulation_record_plan(
        self,
        planned: PlannedTarget,
        test_names_map: dict[str, list[str]],
        *,
        invocation_id: int,
        execution_id: str,
    ) -> SimulationRecordPlan:
        """Turn one planned Target into the same exact plan used by preview and run."""
        handle = planned.handle
        inputs = self._ordinary_simulation_record_inputs(planned, test_names_map)
        if self.is_cocotb_target(planned.selector):
            return self._cocotb_simulation_record_plan(
                handle,
                inputs[0],
                inputs[1],
                inputs[3],
                invocation_id,
                execution_id,
                inputs[2],
                inputs[4],
            )
        return plan_ordinary_hdl_simulation_record(
            handle=handle,
            inspection=inputs[0],
            preview=inputs[1],
            groups=inputs[1].groups,
            required_suite=inputs[3],
            revision=git_full_sha("HEAD", Path(self.args.work_dir)) or "unversioned",
            invocation_id=invocation_id,
            execution_id=execution_id,
            trace=self.args.trace,
            planning_disclosures=inputs[2],
            required_suite_catalog_backed=inputs[4],
            recorded_run_cwd=self._resumed_run_cwd,
        )

    def _ordinary_simulation_record_inputs(self, planned: PlannedTarget, test_names_map):
        handle, preview = planned.handle, planned.preview
        inspection = TargetCatalog.build(handle.project_root).inspect(handle)
        execution = self._simulation_execution()
        disclosures = group_disclosures(execution, handle, preview.groups, preview.run_groups)
        suite = resolve_target_test_suite(
            identity=handle.identity,
            test_names=test_names_map,
            test_skips=get_test_skips(self.args.work_dir),
        )
        required = tuple(name for name in suite.tests if name is not None)
        catalog_backed = bool(lookup_target_section(test_names_map, handle.identity) or [])
        return inspection, preview, disclosures, required, catalog_backed

    def _cocotb_simulation_record_plan(
        self,
        handle,
        inspection,
        preview,
        required,
        invocation_id,
        execution_id,
        planning_disclosures,
        catalog_backed,
    ) -> SimulationRecordPlan:
        selected = tuple(name for group in preview.groups for name in group)
        return plan_coarse_simulation_record(
            handle=handle,
            inspection=inspection,
            preview=preview,
            selected_tests=selected,
            required_suite=required,
            revision=git_full_sha("HEAD", Path(self.args.work_dir)) or "unversioned",
            invocation_id=invocation_id,
            execution_id=execution_id,
            trace=self.args.trace,
            kind="cocotb_batch",
            planning_disclosures=planning_disclosures,
            required_suite_catalog_backed=catalog_backed,
            recorded_run_cwd=self._resumed_run_cwd,
        )

    def _record_simulation_record_tool(self, manifest: SimulationRecordManifest) -> None:
        """Use the frozen execution recipe, including when execution later fails."""
        view = SimulationRecordManifestView(manifest)
        self._record_eda_tool(view.target.selector, view.eda_tool_kind)

    def _simulation_record_policy(self) -> SimulationRecordPolicy:
        return SimulationRecordPolicy(
            timeout_seconds=self._effective_timeout_ms() / 1000,
            build_timeout_seconds=self._effective_build_timeout_ms() / 1000,
            no_kill=self.args.no_kill,
        )

    def _simulation_record_endpoint_outcome(
        self, outcomes: list[SimulationRecordOutcome]
    ) -> EndpointOutcome:
        self._simulation_record_outcomes = tuple(outcomes)
        self._capture_cycle_report(outcomes)
        report_path = self._report_destination()
        result = simulation_record_report(
            outcomes,
            invocation=self._reserved_invocation_dir,
            report_path=report_path,
            default_seeds=self._test_runs.default_seeds,
            published_pre_sim_keys=frozenset(self._current_published_pre_sim_keys),
            custom_metrics=self._custom_sim_metrics,
        )
        result.cycle_report_json = self.cycle_report_json or "{}"
        result.display_label = self._simulation_record_completed_display_label(outcomes)
        return result

    def _simulation_record_completed_display_label(
        self, outcomes: Sequence[SimulationRecordOutcome]
    ) -> str | None:
        """Describe the requested Targets and trustworthy observed test scope."""
        views = [SimulationRecordOutcomeView(outcome) for outcome in outcomes]
        tests = [item.test for view in views for item in view.observations]
        if not tests or any(test is None or not test.strip() for test in tests):
            return format_flow_display_label(self._requested_targets(), tests=None)
        return format_flow_display_label(self._requested_targets(), tests=cast(list[str], tests))

    def _validate_mode_args(self) -> EndpointOutcome | None:
        """Refuse run-stage arguments meaningless in elab-only mode."""
        if not self._mode.elaborates_only:
            return None
        conflicts = (
            ("--test", bool(self.args.test)),
            ("--trace", self.args.trace),
            ("--no-kill", self.args.no_kill),
        )
        for argument, active in conflicts:
            if active:
                return EndpointOutcome(
                    exit_code=EXIT_ERROR,
                    report_text=(
                        f"sim: {argument} conflicts with --mode {self._mode.value}; "
                        f"remove {argument} or use --mode simulate."
                    ),
                    refused=True,
                )
        return None

    def _target_identity(self, target: str) -> str:
        """The identity (``vlnv#name``) of the selected Target written *target*."""
        return self._target_handle(target).identity

    def _target_handle(self, target: str) -> TargetHandle:
        """Return the selected handle for the active checkout.

        A handle selected for another checkout is not reused: the selector is
        selected again in this one.
        """
        root = Path(self.args.work_dir).resolve()
        selected = self._target_handles.get(target)
        if selected is not None and selected.project_root == root:
            return selected
        return TargetCatalog.build(root).select(target, for_flow="sim")

    def _record_eda_tool(self, target: str, eda_tool: str | None) -> None:
        """Remember *target*'s raw resolved EDA tool (e.g. ``"verilator"``).

        Raw — not the ``normalize_eda_tool`` run-half family — because this
        feeds report observability (the per-target tool and the run-level
        ``eda_tool`` key), not parser dispatch. Recorded at prepare time.
        """
        self.record_eda_tool(target, eda_tool)

    def _simulation_execution(self) -> SimulationExecution:
        """Compose the execution boundary with the Flow's process transport."""
        return SimulationExecution(
            invoke=self._execute_boundary,
            options=SimulationOptions(
                trace=self.args.trace,
                timeout_ms=self.args.timeout_ms,
                build_timeout_ms=self._effective_build_timeout_ms(),
                custom_metrics=self._custom_sim_metrics or None,
            ),
        )


if __name__ == "__main__":
    SimulateFlow().cli()
