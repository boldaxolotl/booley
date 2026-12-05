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
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Generic, Protocol, TypeVar, cast

from booley.core.build_paths import work_root_for
from booley.core.file_hash import file_sha256_and_size
from booley.fusesoc.fusesoc_registry import ResolvedFile, ResolvedTarget
from booley.fusesoc.stealth_cores import stealth_cores_enabled
from booley.runtime import job_slots
from booley.runtime.endpoint_execution import EXIT_ERROR, EndpointOutcome
from booley.runtime.filesystem_utils import make_directories
from booley.targets.domain import TargetHandle

from . import edam
from .base import BuiltinFlow, RequestT
from .baseline_reuse import ReusedBaseline, resolve_reused_baseline
from .baseline_worktree import (
    BaselineWorktreeError,
    baseline_worktree,
    git_full_sha,
    git_short_sha,
)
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
    target_report_path,
)
from .implementation_report import (
    ImplementationAggregate,
    ImplementationContext,
    ImplementationReport,
    build_implementation_aggregate,
    implementation_context,
)
from .invocation import BudgetPlan
from .plan import FlowPlan, WorkUnitPlan
from .progress_lifecycle import ProgressPublicationError
from .result_table import compose_result, note_line, tty_text
from .run_log import RUN_LOG_NAME, persist_run_log
from .terminal_progress import announce_unit

logger = logging.getLogger(__name__)


class _TargetMetrics(Protocol):
    """The part of a Flow's per-Target metrics the base reads."""

    infra_error: str
    log_path: str
    recipe_fingerprint: str
    rtl_source_digest: str


class _BaselineRequest(Protocol):
    """The ``--baseline`` field both implementation Flow requests carry."""

    baseline: str | None


MetricsT = TypeVar("MetricsT", bound=_TargetMetrics)


_CONSTRAINT_FILE_TYPES = frozenset({"sdc", "xdc"})
_INCLUDE_RE = re.compile(r'^\s*`include\s+"([^"]+)"', re.MULTILINE)


def _relative_posix_path(path: Path, *, build_root: Path, work_dir: Path | None) -> str:
    """Return a checkout-independent POSIX path relative to *build_root* or *work_dir*."""
    resolved = path.resolve()
    for base in (build_root, work_dir):
        if base is None:
            continue
        try:
            return resolved.relative_to(base.resolve()).as_posix()
        except ValueError:
            continue
    return resolved.as_posix()


def _normalized_resolved_file_name(
    item: ResolvedFile, *, build_root: Path, work_dir: Path | None
) -> str:
    """Return a checkout-independent POSIX identity for one resolved file."""
    raw = item.name.replace("\\", "/")
    posix = PurePosixPath(raw)
    if (
        not posix.is_absolute()
        and not Path(item.name).is_absolute()
        and (not posix.parts or posix.parts[0] != "..")
    ):
        return posix.as_posix()
    return _relative_posix_path(
        item.absolute(build_root), build_root=build_root, work_dir=work_dir
    )


def _collect_relative_includes(
    initial_paths: Sequence[Path],
    *,
    search_dirs: Sequence[Path],
    build_root: Path,
    work_dir: Path | None,
) -> list[dict[str, Any]]:
    """Hash headers reached via `` `include "..." `` outside ``resolved.rtl_files``."""
    seen = {p.resolve() for p in initial_paths}
    pending = list(seen)
    extra: list[dict[str, Any]] = []
    while pending:
        current = pending.pop()
        text = current.read_text(encoding="utf-8", errors="ignore")
        for match in _INCLUDE_RE.finditer(text):
            inc_name = match.group(1)
            for base in (current.parent, *search_dirs, build_root):
                candidate = (base / inc_name).resolve()
                if not candidate.is_file():
                    continue
                if candidate not in seen:
                    seen.add(candidate)
                    pending.append(candidate)
                    digest, size = file_sha256_and_size(candidate)
                    extra.append(
                        {
                            "name": _relative_posix_path(
                                candidate, build_root=build_root, work_dir=work_dir
                            ),
                            "file_type": "include",
                            "is_include": True,
                            "sha256": digest,
                            "size": size,
                        }
                    )
                break
    return sorted(extra, key=lambda entry: entry["name"])


def resolved_rtl_source_digest(resolved: ResolvedTarget, *, work_dir: Path | None = None) -> str:
    """Hash one Target's resolved non-TB, non-constraint RTL sources; ``""`` on error."""
    try:
        entries: list[dict[str, Any]] = []
        rtl_paths: list[Path] = []
        build_root = Path(resolved.build_root)
        for item in resolved.rtl_files:
            if item.file_type.lower() in _CONSTRAINT_FILE_TYPES:
                continue
            abs_path = item.absolute(build_root)
            digest, size = file_sha256_and_size(abs_path)
            rtl_paths.append(abs_path)
            entries.append(
                {
                    "name": _normalized_resolved_file_name(
                        item, build_root=build_root, work_dir=work_dir
                    ),
                    "file_type": item.file_type,
                    "is_include": item.is_include,
                    "sha256": digest,
                    "size": size,
                }
            )
        if not entries:
            return ""
        entries.extend(
            _collect_relative_includes(
                rtl_paths,
                search_dirs=resolved.rtl_include_dirs,
                build_root=build_root,
                work_dir=work_dir,
            )
        )
        payload = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()
    except (OSError, ValueError):  # guard must never fail the implementation run
        logger.debug(
            "resolved RTL source digest failed for target %s",
            getattr(resolved, "name", "?"),
            exc_info=True,
        )
        return ""


def self_compared_targets(
    project_root: Path,
    targets: Sequence[str],
    current_results: Mapping[str, _TargetMetrics],
    baseline_results: Mapping[str, _TargetMetrics],
    *,
    pairs: Sequence[TargetPairPlan] = (),
    reused_identical_rtl_targets: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Return executed Targets that compared identical RTL and recipe in Stealth Mode."""
    if not baseline_results or not stealth_cores_enabled(project_root):
        return ()
    pairs_by_selector = {plan.candidate.selector: plan for plan in pairs}
    affected: list[str] = []
    for target in targets:
        cur = current_results.get(target)
        base = baseline_results.get(target)
        if cur is None or base is None or cur.infra_error or base.infra_error:
            continue
        pair = pairs_by_selector.get(target)
        if pair is not None and pair.baseline.identity != pair.candidate.identity:
            continue
        rtl_identical = target in reused_identical_rtl_targets or (
            bool(cur.rtl_source_digest) and cur.rtl_source_digest == base.rtl_source_digest
        )
        if (
            rtl_identical
            and cur.recipe_fingerprint
            and cur.recipe_fingerprint == base.recipe_fingerprint
        ):
            affected.append(target)
    return tuple(affected)


def _format_self_compare_warning(affected: Sequence[str], *, verb: str) -> str:
    label = "Target" if len(affected) == 1 else "Targets"
    names = ", ".join(affected)
    return (
        f"{label} {names}: baseline and current {verb} byte-identical RTL with an unchanged "
        "Target recipe -- the reported delta is a no-op self-comparison, not a "
        "real regression check. Compare against a ref whose RTL or Target recipe "
        "differs before trusting a +0.0% delta."
    )


def _ignore_publish(metrics: object) -> None:
    """Publish nothing: a baseline result is fanned out after its Target ran."""


class ImplementationFlow(BuiltinFlow[RequestT], Generic[RequestT, MetricsT]):
    """Target lookup, report publication and checkpoints for an implementation Flow."""

    _self_compare_verb: ClassVar[str] = "implemented"
    _baseline_reuse_tools: ClassVar[frozenset[str]] = frozenset()
    _reused_baseline: ReusedBaseline[MetricsT] | None = None
    _resolved_rtl_source_digest = staticmethod(resolved_rtl_source_digest)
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

    def _try_reuse_baseline(self) -> None:
        baseline_ref = cast(_BaselineRequest, self.args).baseline
        if not baseline_ref:
            return
        self._reused_baseline = resolve_reused_baseline(
            flow=self.name,
            project_root=Path(self.args.work_dir),
            baseline_ref=baseline_ref,
            request=self.args,
            request_type=self.request_type,
            pairs=self._target_pairs,
            paired_project=self._paired_project_baseline,
            flow_tools=self._baseline_reuse_tools,
            reconstruct_metrics=self._reconstruct_baseline_metrics,
            payload_matches=self._baseline_payload_matches,
            dry_run=bool(self.args.dry_run),
        )

    def _plan_baseline_or_reuse(
        self, baseline_ref: str, plan_fresh: Callable[[str], tuple[list[WorkUnitPlan], list[str]]]
    ) -> tuple[list[WorkUnitPlan], list[str], list[str]]:
        """Resolve stored baseline reuse after candidate setup, else plan a fresh baseline."""
        self._try_reuse_baseline()
        reused = getattr(self, "_reused_baseline", None)
        if reused is not None:
            return [], [], [reused.planning_disclosure()]
        units, errors = plan_fresh(baseline_ref)
        return units, errors, []

    def _begin_run(self, targets: list[str], /) -> None:
        """Reset per-run Flow state once planning has succeeded."""

    def _build_implementation_report(
        self, context: ImplementationContext, current: MetricsT, baseline: MetricsT | None
    ) -> ImplementationReport:
        """Adapt the Flow's native evidence to the canonical report."""
        raise NotImplementedError

    def _target_report_payload(
        self,
        target: str,
        current: MetricsT,
        baseline: MetricsT | None,
        baseline_ref: str | None,
        report_path: Path,
    ) -> dict[str, Any]:
        """Return the Flow's per-Target JSON report before the verdict is set."""
        raise NotImplementedError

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
            with baseline_worktree(
                project_root, baseline_ref, paired_project=self._paired_project_baseline
            ) as worktree:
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
        """Build and print the run verdict from every Target's published report."""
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
        print(tty_text(result), flush=True)
        return EndpointOutcome(
            exit_code=aggregate.exit_code,
            report_text=result.record,
            display_lines=self._display_lines(targets, current_results),
            detail=self._result_detail(
                targets, current_results, baseline_results, short_sha, reports, aggregate
            ),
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
        baseline: MetricsT | None,
        baseline_ref: str | None,
        implementation: ImplementationReport,
    ) -> ImplementationReport:
        """Publish the per-Target JSON report; the canonical verdict wins over the payload."""
        report_dir = self.args.report_dir
        if report_dir is None:
            return implementation
        make_directories(report_dir)
        report_path = target_report_path(self.name, target, report_dir)
        report = self._target_report_payload(target, current, baseline, baseline_ref, report_path)
        report["passed"] = implementation.passed
        published = self._publisher().publish_report(implementation, report)
        return ImplementationReport(published.payload["implementation"])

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
            target, current, baseline, baseline_ref, implementation
        )
        self._implementation_reports[target] = implementation

    # -- Run-level notes ------------------------------------------------------

    def _baseline_run_notes(
        self,
        targets: list[str],
        current_results: dict[str, MetricsT],
        baseline_results: dict[str, MetricsT],
        reports: dict[str, ImplementationReport],
    ) -> tuple[list[str], list[str], tuple[str, ...]]:
        """Return run-level baseline/comparison notes, failure reasons, and self-compared Targets."""
        lines, failures = self._baseline_error_notes(baseline_results, reports)
        project_root = getattr(self, "_project_root", Path(self.args.work_dir))
        reused = getattr(self, "_reused_baseline", None)
        affected = self_compared_targets(
            project_root,
            targets,
            current_results,
            baseline_results,
            pairs=getattr(self, "_target_pairs", ()),
            reused_identical_rtl_targets=(
                reused.self_compare_identical_targets if reused is not None else frozenset()
            ),
        )
        if affected:
            lines.append(
                note_line(
                    "",
                    "WARNING",
                    _format_self_compare_warning(affected, verb=self._self_compare_verb),
                )
            )
        return lines, failures, affected

    def _self_compare_headline(self, affected: Sequence[str] = ()) -> str:
        """The ``RESULT: WARN`` headline when baseline and current built identical sources."""
        prefix = f"{', '.join(affected)}: " if affected else ""
        return (
            "RESULT: WARN -- baseline delta not meaningful "
            f"({prefix}baseline and current {self._self_compare_verb} identical sources)"
        )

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
