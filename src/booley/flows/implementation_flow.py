"""Run sequence and publication shared by the ASIC Synthesis and FPGA Implementation Flows.

Both Flows plan their Targets, run the optional ``--baseline`` pass once per unique
baseline Target, run each current Target, publish one canonical implementation report,
checkpoint progress after every finished Target and aggregate the verdict. This base
owns that sequence; a Flow supplies the hooks that differ: its plan, how one Target
runs, its result text and its report adapters.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import os
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Generic, Protocol, TypeVar, cast

from booley.core.build_paths import prepare_work_roots, work_root_for
from booley.core.directories import make_directories
from booley.runtime import job_slots
from booley.runtime.endpoint_execution import EXIT_ERROR, EndpointOutcome
from booley.targets.domain import TargetHandle

from . import edam
from .base import BuiltinFlow, RequestT
from .baseline_reuse import ReusedBaseline, resolve_reused_baseline
from .baseline_worktree import BaselineWorktreeError, baseline_worktree, git_short_sha
from .implementation_comparison import (
    ImplementationComparisonError,
    TargetPairPlan,
    baseline_execution_context,
    candidate_execution_refs,
    selected_target_handle,
    target_pair_plans_for_handles,
    target_plan_for_handle,
)
from .implementation_publication import (
    ImplementationProgress,
    ImplementationProgressRun,
    ImplementationPublisher,
)
from .implementation_report import (
    ENVELOPE_KEY,
    ImplementationAggregate,
    ImplementationContext,
    ImplementationReport,
    build_implementation_aggregate,
    implementation_context,
)
from .implementation_report_blocks import implementation_report_blocks
from .invocation import BudgetPlan
from .plan import FlowPlan, WorkUnitPlan
from .progress_lifecycle import ProgressPublicationError
from .result_table import compose_result, note_line
from .run_evidence import git_full_sha
from .run_log import RUN_LOG_NAME, persist_run_log
from .terminal_progress import announce_unit

logger = logging.getLogger(__name__)


class _TargetMetrics(Protocol):
    """The part of a Flow's per-Target metrics the base reads."""

    infra_error: str
    log_path: str
    recipe_fingerprint: str


class _BaselineRequest(Protocol):
    """The ``--baseline`` field both implementation Flow requests carry."""

    baseline: str | None


MetricsT = TypeVar("MetricsT", bound=_TargetMetrics)


def _ignore_publish(metrics: object) -> None:
    """Publish nothing: a baseline result is fanned out after its Target ran."""


class ImplementationFlow(BuiltinFlow[RequestT], Generic[RequestT, MetricsT]):
    """Target lookup, report publication and checkpoints for an implementation Flow."""

    _reused_baseline: ReusedBaseline[MetricsT] | None = None
    _implementation_reports: dict[str, ImplementationReport]
    _baseline_full_sha: str | None
    _execution_role: str
    # The initially selected checkout: it tells primary-run artifacts from the
    # temporary baseline ones while ``args.work_dir`` points at a baseline export.
    _project_root: Path

    @classmethod
    def job_time_budget_s(cls, arguments: Mapping[str, Any], work_dir: Path | None) -> int:
        """Every Target run, doubled by ``--baseline``, plus setup and finalize grace."""
        revisions = 2 if arguments.get("baseline") else 1
        return BudgetPlan(
            timeout_ms=cls._call_timeout_ms(arguments, work_dir),
            work_units=cls._requested_target_count(arguments) * revisions,
            setup_grace_per_unit_s=60,
            finalize_grace_s=120,
        ).outer_timeout_s

    def _resolve_job_class(self) -> str:
        """Implementation runs are memory-admitted Sandbox workloads."""
        return job_slots.CLASS_MEMORY

    def _target_work_root(self, target: str) -> Path:
        """Return the shared mutable work root for one Target."""
        return work_root_for(self.args.work_dir, self.name, target)

    def own_build_trees(self) -> frozenset[Path] | None:
        """The work root of every selected Target; the Flow-start cleanup keeps them."""
        return self._selected_build_trees(
            lambda handle: (self._target_work_root(handle.selector),)
        )

    def _announce_step(self, step: str, target: str) -> None:
        """Announce *step*, naming its execution role only when a baseline is compared."""
        if cast(_BaselineRequest, self.args).baseline:
            step = f"{getattr(self, '_execution_role', 'candidate')}: {step}"
        announce_unit(step, target=target)

    def _report_workspace_wait(self, target: str) -> None:
        """Surface same-Target serialization in logs, stderr, and live progress."""
        line = f"waiting for {self.name} target workspace [{target}]"
        logger.info("%s %s: waiting for target workspace", self.name.capitalize(), target)
        print(f"[{self.name}] {line}", file=sys.stderr, flush=True)
        self.emit_progress(line)

    @contextlib.contextmanager
    def _target_workspace_lease(self, target: str) -> Iterator[Path]:
        """Hold the per-Target workspace lease during execution."""
        with edam.work_root_lease(
            self._target_work_root(target),
            timeout_s=self._get_timeout(),
            on_wait=lambda: self._report_workspace_wait(target),
        ) as lease_path:
            yield lease_path

    @contextlib.contextmanager
    def _candidate_plan_workspace(self, target: str) -> Iterator[Path]:
        """A disposable build root for planning *target*, beside its real work root.

        Candidate planning never acquires the shared Target workspace lease or
        mutates the live build tree; a killed run leaves any leftover scratch
        inside the Booley Directory's ignored build tree, never in Project Root.
        """
        work_root = self._target_work_root(target)
        prepare_work_roots(self.args.work_dir)
        make_directories(work_root.parent)
        with tempfile.TemporaryDirectory(prefix=".plan-", dir=work_root.parent) as scratch:
            yield Path(scratch) / work_root.name

    # -- Flow hooks -----------------------------------------------------------

    def _plan_implementation(self, targets: list[str], /) -> FlowPlan:
        """Resolve candidate and baseline recipes before either revision runs."""
        raise NotImplementedError

    def _execute_target(self, target: str, /) -> tuple[MetricsT, str]:
        """Run one Target under its workspace lease and return ``(metrics, raw_output)``."""
        raise NotImplementedError

    def _infra_error_metrics(self, message: str, /) -> MetricsT:
        """Construct a Flow's infrastructure-error metrics record for *message*."""
        raise NotImplementedError

    def _after_leased_baseline(self, metrics: MetricsT, target: str, /) -> None:
        """Publish extra baseline artifacts while the baseline export and lease are still owned."""

    def _finish_target_phases(self, target: str, /) -> None:
        """Release any unreached Memory Reservation phases after a Target finishes."""

    def _format_config_line(
        self, target: str, current: MetricsT, baseline: MetricsT | None, /, *, human: bool
    ) -> str:
        """Format one Target's completion line."""
        raise NotImplementedError

    def _result_text(
        self,
        targets: list[str],
        current: dict[str, MetricsT],
        baseline: dict[str, MetricsT],
        reports: dict[str, ImplementationReport],
        aggregate: ImplementationAggregate,
        /,
    ) -> tuple[list[str], list[str], str]:
        """Return the result table lines, note lines and ``RESULT:`` headline."""
        raise NotImplementedError

    def _result_detail(
        self,
        targets: list[str],
        current: dict[str, MetricsT],
        baseline: dict[str, MetricsT],
        short_sha: str | None,
        reports: dict[str, ImplementationReport],
        aggregate: ImplementationAggregate,
        /,
    ) -> dict[str, Any]:
        """Return the Flow's structured result detail."""
        raise NotImplementedError

    def _display_lines(self, targets: list[str], current: dict[str, MetricsT], /) -> list[str]:
        """Return the lines a quiet run shows for the first valid Target."""
        raise NotImplementedError

    def _run_policy_error(self) -> str | None:
        """Return the message that blocks the run, or ``None``."""
        return None

    def _reconstruct_baseline_metrics(self, _payload: Mapping[str, Any], /) -> MetricsT | None:
        """Reconstruct Flow metrics from a stored baseline payload, or ``None``."""
        return None

    def _baseline_reuse_tools(self) -> frozenset[str]:
        """Tools whose versions a stored baseline must match."""
        return frozenset()

    def _baseline_payload_matches(
        self, _payload: Mapping[str, Any], _plan: TargetPairPlan, /
    ) -> bool:
        """Return True iff *payload* matches *plan* and current Flow settings."""
        return False

    @property
    def _baseline_reused(self) -> bool:
        return getattr(self, "_reused_baseline", None) is not None

    @property
    def _baseline_measurement_run_id(self) -> str | None:
        reused = getattr(self, "_reused_baseline", None)
        return reused.run_id if reused is not None else None

    def _plan_baseline_or_reuse(
        self, baseline_ref: str, plan_fresh: Callable[[str], tuple[list[WorkUnitPlan], list[str]]]
    ) -> tuple[list[WorkUnitPlan], list[str], list[str]]:
        """Reuse a matching stored Measurement Run if eligible, else plan a fresh baseline."""
        self._reused_baseline = resolve_reused_baseline(
            flow=self.name,
            project_root=Path(self.args.work_dir),
            baseline_ref=baseline_ref,
            request=self.args,
            request_type=self.request_type,
            pairs=self._target_pairs,
            flow_tools=self._baseline_reuse_tools(),
            reconstruct_metrics=self._reconstruct_baseline_metrics,
            payload_matches=self._baseline_payload_matches,
        )
        if self._reused_baseline is not None:
            return [], [], [self._reused_baseline.planning_disclosure()]
        units, errors = plan_fresh(baseline_ref)
        return units, errors, []

    def _begin_run(self, targets: list[str], /) -> None:
        """Reset per-run Flow state once planning has succeeded."""

    def _build_implementation_report(
        self, context: ImplementationContext, current: MetricsT, baseline: MetricsT | None
    ) -> ImplementationReport:
        """Adapt the Flow's native evidence to the canonical report."""
        raise NotImplementedError

    def _publish_report_evidence(
        self,
        target: str,  # noqa: ARG002 — hook parameters for the Flow's override
        current: MetricsT,  # noqa: ARG002 — hook parameter
        *,
        has_baseline: bool,  # noqa: ARG002 — hook parameter
    ) -> dict[str, str]:
        """Copy the Flow's extra evidence beside the report; return its artifact pointers."""
        return {}

    # -- Run sequence ---------------------------------------------------------

    def _run(self) -> EndpointOutcome:
        """Plan, run the optional baseline pass, run each Target and aggregate."""
        self._baseline_full_sha = None
        self._reused_baseline = None
        self._implementation_reports = {}
        self._execution_role = "candidate"
        self._project_root = Path(self.args.work_dir)
        handles = self._refuse_before_planning()
        if isinstance(handles, EndpointOutcome):
            return handles
        self._target_handles = {handle.selector: handle for handle in handles}
        targets = [handle.selector for handle in handles]
        plan = self._plan_implementation(targets)
        self._flow_plan = plan
        outcome = self._finish_planning(
            plan.aggregate_errors,
            lambda: self._dry_run_result(plan),
            self._planning_failure_detail(targets, plan) if plan.aggregate_errors else {},
        )
        if outcome is not None:
            return outcome
        self._begin_run(targets)
        return self._run_planned(targets)

    def _refuse_request(self, handles: tuple[TargetHandle, ...]) -> EndpointOutcome | None:
        """Plan each candidate's baseline pair, then apply the Flow's run policy."""
        try:
            self._target_pairs = target_pair_plans_for_handles(handles, flow=self.name)
            self._target_execution_refs = candidate_execution_refs(handles, self._target_pairs)
        except ImplementationComparisonError as exc:
            return EndpointOutcome(exit_code=EXIT_ERROR, report_text=f"{self.name}: {exc}")
        message = self._run_policy_error()
        if message is None:
            return None
        return EndpointOutcome(exit_code=EXIT_ERROR, report_text=message, refused=True)

    def _planning_failure_detail(self, targets: list[str], plan: FlowPlan) -> dict[str, Any]:
        """The plan, plus each failing candidate Target's error."""
        detail: dict[str, Any] = {"plan": plan.as_dict()}
        for target in targets:
            prefix = f"candidate {target}: "
            message = next(
                (
                    error.removeprefix(prefix)
                    for error in plan.aggregate_errors
                    if error.startswith(prefix)
                ),
                None,
            )
            if message is not None:
                detail[target] = {"infra_error": message}
        return detail

    def _run_planned(self, targets: list[str]) -> EndpointOutcome:
        """Run the baseline and current passes of a planned run under progress."""
        self.reserve_invocation_dir()
        progress = ImplementationProgressRun(
            self.name,
            lambda current, baseline, phase, baseline_ref, complete: self._write_progress_report(
                targets,
                current,
                baseline,
                phase=phase,
                baseline_ref=baseline_ref,
                complete=complete,
            ),
        )
        try:
            with progress:
                baseline_outcome, short_sha = self._run_baseline_configs(
                    self._target_pairs, progress.baseline_results
                )
                if isinstance(baseline_outcome, EndpointOutcome):
                    return baseline_outcome
                progress.baseline_ref = short_sha
                current_results = self._run_current_targets(
                    targets, progress.baseline_results, short_sha, progress.current_results
                )
                result = self._aggregate_results(
                    targets, current_results, progress.baseline_results, short_sha
                )
                return progress.complete(result)
        except ProgressPublicationError as exc:
            return progress.publication_failure(exc)

    def _apply_reused_baseline(
        self,
        reused: ReusedBaseline[MetricsT],
        project_root: Path,
        pairs: Sequence[TargetPairPlan],
        baseline_results: dict[str, MetricsT] | None,
    ) -> tuple[dict[str, MetricsT], str]:
        self._baseline_full_sha = reused.full_sha
        self._project_root = project_root
        results = baseline_results if baseline_results is not None else {}
        targets = [plan.candidate.selector for plan in pairs]
        for plan in pairs:
            results[plan.candidate.selector] = copy.deepcopy(
                reused.metrics_by_candidate[plan.candidate.selector]
            )
        self._write_progress_report(
            targets, {}, results, phase="baseline", baseline_ref=reused.short_sha
        )
        announce_unit(f"baseline: reused from Measurement Run {reused.run_id}")
        return results, reused.short_sha

    def _run_baseline_configs(
        self, pairs: Sequence[TargetPairPlan], baseline_results: dict[str, MetricsT] | None = None
    ) -> tuple[dict[str, MetricsT] | EndpointOutcome, str | None]:
        """Run each paired baseline Target in an ephemeral commit export.

        ``args.work_dir`` points at the export while it runs and the selected
        checkout's handles, execution refs and role are restored afterwards, even
        when a baseline Target raises.
        """
        baseline_ref = cast(_BaselineRequest, self.args).baseline
        if not baseline_ref:
            return baseline_results or {}, None
        project_root = Path(self.args.work_dir)
        reused = getattr(self, "_reused_baseline", None)
        if reused is not None:
            return self._apply_reused_baseline(reused, project_root, pairs, baseline_results)
        short_sha = git_short_sha(baseline_ref, project_root)
        full_sha = git_full_sha(str(baseline_ref), project_root)
        if full_sha is not None:
            self._baseline_full_sha = full_sha
        self._project_root = project_root
        try:
            with baseline_worktree(project_root, baseline_ref) as worktree:
                handles = getattr(self, "_target_handles", {})
                refs = getattr(self, "_target_execution_refs", {})
                role = getattr(self, "_execution_role", "candidate")
                try:
                    self.args.work_dir = worktree
                    self._target_handles, self._target_execution_refs = baseline_execution_context(
                        pairs, worktree
                    )
                    self._execution_role = "baseline"
                    results = self._execute_baseline_pairs(pairs, short_sha, baseline_results)
                finally:
                    self._target_handles = handles
                    self._target_execution_refs = refs
                    self._execution_role = role
                    self.args.work_dir = project_root
        except (BaselineWorktreeError, ImplementationComparisonError) as exc:
            return EndpointOutcome(exit_code=EXIT_ERROR, report_text=f"{self.name}: {exc}"), None
        return results, short_sha

    def _persist_baseline_log(self, target: str, output: str) -> str:
        """Keep a baseline run's log in the real Project before its export is deleted."""
        root = getattr(self, "_project_root", Path(self.args.work_dir))
        log_dir = work_root_for(root, self.name, target, variant="baseline")
        return persist_run_log(log_dir / RUN_LOG_NAME, output, root=root)

    def _run_target(self, target: str, publish: Callable[[MetricsT], None], /) -> MetricsT:
        """Run one Target under its work-root lease, publishing inside the lease."""
        baseline = getattr(self, "_execution_role", "candidate") == "baseline"
        output = ""
        try:
            with self._target_workspace_lease(target):
                metrics, output = self._execute_target(target)
                if baseline:
                    self._after_leased_baseline(metrics, target)
                publish(metrics)
        except edam.WorkRootLeaseError as exc:
            logger.error(
                "%s %s%s: %s", self.name.capitalize(), "baseline " if baseline else "", target, exc
            )
            output = str(exc)
            metrics = self._infra_error_metrics(output)
            publish(metrics)
        finally:
            self._finish_target_phases(target)
        if baseline:
            metrics.log_path = self._persist_baseline_log(target, output)
        return metrics

    def _execute_baseline_pairs(
        self,
        pairs: Sequence[TargetPairPlan],
        short_sha: str,
        results: dict[str, MetricsT] | None = None,
    ) -> dict[str, MetricsT]:
        """Run each unique baseline Target once and copy it to every paired candidate."""
        results = results if results is not None else {}
        executed: dict[str, MetricsT] = {}
        targets = [plan.candidate.selector for plan in pairs]
        for plan in pairs:
            baseline = plan.baseline.selector
            if baseline not in executed:
                executed[baseline] = self._run_target(baseline, _ignore_publish)
            results[plan.candidate.selector] = copy.deepcopy(executed[baseline])
            self._write_progress_report(
                targets, {}, results, phase="baseline", baseline_ref=short_sha
            )
        return results

    def _run_current_targets(
        self,
        targets: list[str],
        baseline_results: dict[str, MetricsT],
        short_sha: str | None,
        current_results: dict[str, MetricsT] | None = None,
    ) -> dict[str, MetricsT]:
        """Run each Target, persisting and checkpointing it while its workspace is owned."""
        current_results = current_results if current_results is not None else {}
        for target in targets:

            def publish(metrics: MetricsT, target: str = target) -> None:
                self._persist_target_outcome(
                    target, metrics, baseline_results.get(target), short_sha
                )
                current_results[target] = metrics
                self._write_progress_report(
                    targets,
                    current_results,
                    baseline_results,
                    phase="current",
                    baseline_ref=short_sha,
                )

            metrics = self._run_target(target, publish)
            if len(targets) > 1:
                self.emit_completion(
                    self._format_config_line(
                        target, metrics, baseline_results.get(target), human=True
                    )
                )
        return current_results

    def _aggregate_results(
        self,
        targets: list[str],
        current_results: dict[str, MetricsT],
        baseline_results: dict[str, MetricsT],
        short_sha: str | None,
    ) -> EndpointOutcome:
        """Build the run verdict from every Target's published report."""
        reports = {
            target: getattr(self, "_implementation_reports", {}).get(target)
            or self._implementation_report(
                target, current_results[target], baseline_results.get(target), short_sha
            )
            for target in targets
        }
        aggregate = build_implementation_aggregate(
            reports,
            baseline_ref=getattr(self, "_baseline_full_sha", None) or short_sha,
            baseline_reused=self._baseline_reused,
            baseline_measurement_run_id=self._baseline_measurement_run_id,
        )
        table, notes, headline = self._result_text(
            targets, current_results, baseline_results, reports, aggregate
        )
        baseline_header: str | None = None
        if cast(_BaselineRequest, self.args).baseline and short_sha is not None:
            reused = getattr(self, "_reused_baseline", None)
            baseline_header = (
                f"{short_sha} (reused from Measurement Run {reused.run_id})"
                if reused is not None
                else f"{short_sha} (fresh)"
            )
        result = compose_result(baseline_header, table, notes, headline)
        return EndpointOutcome(
            exit_code=aggregate.exit_code,
            report_text=result.record,
            console_report_text=result.console,
            display_lines=self._display_lines(targets, current_results),
            detail=self._result_detail(
                targets, current_results, baseline_results, short_sha, reports, aggregate
            ),
            report_blocks=implementation_report_blocks(self.name, aggregate.detail).as_json(),
        )

    # -- Target lookup --------------------------------------------------------

    def _target_handle(self, target: str) -> TargetHandle:
        """Return the selected handle, reselecting only in a baseline checkout."""
        return selected_target_handle(
            getattr(self, "_target_handles", {}), self.args.work_dir, target, flow=self.name
        )

    def _target_plan(self, target: str) -> TargetPairPlan:
        """Look up the total pair plan by canonical candidate identity."""
        return target_plan_for_handle(
            getattr(self, "_target_pairs", ()), self._target_handle(target), flow=self.name
        )

    # -- Publication ----------------------------------------------------------

    def _implementation_report(
        self, target: str, current: MetricsT, baseline: MetricsT | None, baseline_ref: str | None
    ) -> ImplementationReport:
        """Build the canonical report for one Target from its run context."""
        context = implementation_context(
            self._target_plan(target),
            target=target,
            eda_tool=self._eda_tool,
            baseline_ran=baseline is not None,
            requested_baseline_ref=cast(_BaselineRequest, self.args).baseline,
            resolved_baseline_ref=getattr(self, "_baseline_full_sha", None) or baseline_ref,
            baseline_reused=self._baseline_reused,
            baseline_measurement_run_id=self._baseline_measurement_run_id,
        )
        return self._build_implementation_report(context, current, baseline)

    def _publisher(self) -> ImplementationPublisher:
        return ImplementationPublisher(
            work_dir=getattr(self, "_project_root", Path(self.args.work_dir)),
            report_dir=self.args.report_dir,
            invocation_dir=self.reserve_invocation_dir(),
        )

    def _write_target_report(
        self,
        target: str,
        current: MetricsT,
        implementation: ImplementationReport,
        *,
        has_baseline: bool,
    ) -> ImplementationReport:
        """Publish the per-Target JSON report and return it with its published pointers."""
        report_dir = self.args.report_dir
        if report_dir is None:
            return implementation
        self.make_report_dir(report_dir)
        evidence = self._publish_report_evidence(target, current, has_baseline=has_baseline)
        published = self._publisher().publish_report(implementation, evidence)
        return ImplementationReport(published.payload[ENVELOPE_KEY])

    def _write_progress_report(
        self,
        targets: list[str],
        current_results: dict[str, MetricsT],
        baseline_results: dict[str, MetricsT],
        *,
        phase: str,
        baseline_ref: str | None = None,
        complete: bool = False,
    ) -> None:
        """Checkpoint a long matrix after every Target and phase transition."""
        progress = ImplementationProgress(
            flow=self.name,
            run_id=os.environ.get("BOOLEY_RUN_ID", ""),
            targets=tuple(targets),
            completed_targets=tuple(current_results),
            baseline_completed_targets=tuple(baseline_results),
            phase=phase,
            complete=complete,
            baseline_ref=baseline_ref,
            reports=getattr(self, "_implementation_reports", {}),
        )
        self._publisher().publish_progress(progress)

    def _persist_target_outcome(
        self, target: str, current: MetricsT, baseline: MetricsT | None, baseline_ref: str | None
    ) -> None:
        """Durably record one terminal Target before the next one starts."""
        implementation = self._implementation_report(target, current, baseline, baseline_ref)
        implementation = self._write_target_report(
            target, current, implementation, has_baseline=baseline is not None
        )
        self._implementation_reports[target] = implementation

    # -- Run-level notes ------------------------------------------------------

    @staticmethod
    def _baseline_error_notes(
        baseline_results: dict[str, MetricsT], reports: dict[str, ImplementationReport]
    ) -> tuple[list[str], list[str]]:
        """Return note lines and failure reasons for baseline and comparison errors."""
        lines: list[str] = []
        failures: list[str] = []
        for target, metrics in baseline_results.items():
            if metrics.infra_error:
                lines.append(note_line(f"baseline {target}", "ERROR", metrics.infra_error))
                failures.append(f"baseline {target}: {metrics.infra_error}")
        for target, report in reports.items():
            comparison = report.canonical.get("comparison")
            errors = comparison.get("basis_errors", []) if isinstance(comparison, dict) else []
            for message in errors:
                if str(message).startswith("baseline infrastructure error:"):
                    continue
                lines.append(note_line(f"comparison {target}", "ERROR", str(message)))
                failures.append(f"comparison {target}: {message}")
        return lines, failures
