"""Run the child Flows of one measurement inside the admission queue (``booley measure``, #3952).

Each rules table of a commit is one child Flow in a clean checkout
(:mod:`booley.harness.checkout_flow`), except that a Target's ``sim`` and ``coverage``
tables with equal settings share one coverage run (:class:`ChildPlan`). Every child claims
admission like any other Flow Job, and the admission queue has no limit, so the
:class:`ChildScheduler` starts non-contending children at once, cheapest cost tier first, and
admission orders them; Simulation Flow children that share a literal ``run_cwd`` carry a
``serial_key`` and run one at a time. It reads the shared slot store only to withdraw a child
that is still waiting.

Three behaviors sit on top of that:

* Without ``all_tables``, the first ``unmet`` or ``error`` verdict stops the measurement:
  children still waiting for admission are withdrawn, held contending children are discarded
  without starting, children already running finish and keep their verdicts, and the tables of
  withdrawn or unstarted children are ``not_evaluated``.
* A cancellation withdraws the waiting children, discards held unstarted children, stops the
  running ones and settles every launched one, so nothing is left waiting or running.
* A child that was killed for running out of memory claims admission again for its final
  attempt. That claim is never withdrawn, and the child is not finished (nor its verdicts
  read) until that attempt ends.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.flows.sim.config import shared_literal_run_cwd
from booley.harness.checkout_flow import (
    STOP_GRACE_S,
    CheckoutFlowError,
    CheckoutFlowRequest,
    CheckoutFlowResult,
    prepare_checkout_flow,
)
from booley.measurement.flow_metrics import metric_declarations
from booley.measurement.metrics_file import TableRules
from booley.measurement.run_document import RunStatus, TableRun, Verdict
from booley.measurement.verdicts import (
    FlowFailed,
    FlowNotStarted,
    FlowOutcome,
    FlowValues,
    evaluate_table,
)
from booley.runtime import job_slots

if TYPE_CHECKING:
    from booley.flows.metric_declarations import FlowMetricValues

logger = logging.getLogger(__name__)

# Seconds between two passes of the scheduler loop.
_POLL_S = 0.2
STOPPED_REASON = "not started: the measurement stopped after an unmet or error verdict"
CANCELLED_REASON = "the measurement was cancelled"
# The ``coverage`` table runs the ``sim`` Flow with coverage collection.
_COVERAGE_TABLE = "coverage"
_SIM_FLOW = "sim"
_SIM_TABLES = frozenset({_SIM_FLOW, _COVERAGE_TABLE})
_FAILING_VERDICTS = (Verdict.UNMET, Verdict.ERROR)


class RunningChild(Protocol):
    """The surface of a started child Flow (:class:`~booley.harness.checkout_flow.CheckoutFlowChild`)."""

    @property
    def pid(self) -> int: ...

    def poll(self) -> bool: ...

    def interrupt(self) -> None: ...

    def wait(self, timeout_s: float) -> bool: ...

    def kill(self) -> None: ...

    def settle(self) -> CheckoutFlowResult: ...


class PreparedChild(Protocol):
    """The surface of a child Flow that passed its refusals (``PreparedCheckoutFlow``)."""

    def start(self) -> RunningChild: ...

    def discard(self) -> None: ...


@dataclass(frozen=True)
class TableMeasurement:
    """One table's run, the reports behind it and whether its child ended on its own."""

    run: TableRun
    reports: tuple[Path, ...]
    # True only for a child that passed, failed or timed out by itself; False for a child
    # that never started, was withdrawn from the queue, or was stopped by a cancellation.
    finished: bool


@dataclass(frozen=True)
class ChildrenOutcome:
    """What the children of one measurement produced: its status and each table's run."""

    status: RunStatus
    tables: tuple[TableMeasurement, ...]


@dataclass(frozen=True)
class ChildPlan:
    """The tables one child Flow measures."""

    rules: TableRules  # the table whose Flow the child runs
    sim: TableRules | None = None  # the Target's ``sim`` table, read from that coverage run
    serial_key: str | None = None  # contending children with equal non-None keys run one at a time

    @property
    def tables(self) -> tuple[TableRules, ...]:
        return (self.rules,) if self.sim is None else (self.rules, self.sim)


@dataclass
class _Entry:
    """One child Flow, from planning to settlement."""

    plan: ChildPlan
    prepared: PreparedChild
    child: RunningChild | None = None
    started_at: float = 0.0
    ended_at: float = 0.0
    # The scheduler withdrew the child's waiting claim before admission.
    withdrawn: bool = False
    discarded: bool = False
    result: CheckoutFlowResult | None = None
    settled: bool = False
    # One per table of the plan. Set when the child ended, or when it could not be launched
    # (then ``child`` stays None).
    measurements: tuple[TableMeasurement, ...] | None = None

    @property
    def live(self) -> bool:
        """Started and not yet ended."""
        return self.child is not None and not self.settled

    @property
    def pending(self) -> bool:
        """Not yet started, failed to launch, or discarded."""
        return self.child is None and self.measurements is None and not self.discarded


def in_cost_tier_order(tables: Sequence[TableRules]) -> list[TableRules]:
    """*tables* cheapest first by the highest cost tier their Flow declares; ties keep order."""

    def tier(table: TableRules) -> int:
        return max(int(d.cost_tier) for d in metric_declarations(table.flow))

    return sorted(tables, key=tier)


def _plan_children(tables: Sequence[TableRules]) -> list[ChildPlan]:
    """One child per table in cost-tier order, except a Target's shared coverage run.

    The shared child keeps the ``coverage`` table's position.
    """
    ordered = in_cost_tier_order(tables)
    sim = {table.identity: table for table in ordered if table.flow == _SIM_FLOW}
    shared: dict[str, TableRules] = {}
    for table in ordered:
        other = sim.get(table.identity)
        if table.flow == _COVERAGE_TABLE and other and other.settings == table.settings:
            shared[table.identity] = other
    return [
        ChildPlan(table, shared.get(table.identity) if table.flow == _COVERAGE_TABLE else None)
        for table in ordered
        if not (table.flow == _SIM_FLOW and table.identity in shared)
    ]


def _measured(
    rules: TableRules,
    metrics: Mapping[str, FlowMetricValues],
    unavailable: Mapping[str, str],
    excerpt: str | None,
    wall_s: float,
    evaluated_from: str | None = None,
    implementation_baseline: Mapping[str, Any] | None = None,
) -> TableRun:
    """A table's run from its ended child: values, or the reason it has none."""
    values: FlowMetricValues | None = None
    outcome: FlowOutcome
    if len(metrics) == 1 and not unavailable:
        values = next(iter(metrics.values()))
        outcome = FlowValues(values, values.clocks)
    else:
        outcome = FlowFailed(excerpt or f"{rules.flow} returned no values")
    results = evaluate_table(rules, outcome)
    baseline = (
        implementation_baseline
        if values is not None and not any(result.verdict is Verdict.ERROR for result in results)
        else None
    )
    return TableRun(rules.identity, rules.flow, wall_s, values, results, evaluated_from, baseline)


class ChildScheduler:
    """Start, watch, withdraw and settle the child Flows of one measurement.

    *planned* is the ``(plan, prepared child)`` pairs in the order to start them. *store* is
    the slot store the children claim admission in.
    Drive it with :meth:`step` until that returns False, read :meth:`outcome`, and always
    call :meth:`close`.
    """

    def __init__(
        self,
        planned: Sequence[tuple[ChildPlan, PreparedChild]],
        store: job_slots.SlotStore,
        *,
        all_tables: bool,
        progress: Callable[[int, int, tuple[str, ...]], None] | None = None,
    ) -> None:
        self._entries = [_Entry(plan, prepared) for plan, prepared in planned]
        self._store = store
        self._all_tables = all_tables
        self._stopping = False
        self._cancelled = False
        self._progress = progress
        self._reported: tuple[int, tuple[str, ...]] | None = None

    # ------------------------------------------------------------------ driving

    def step(self, *, cancel: bool) -> bool:
        """Do one pass; return whether work remains."""
        self._reap_ended()
        self._report_progress()
        if cancel:
            self._cancel()
            return False
        if self._stopping:
            for entry in self._live():
                self._withdraw_if_waiting(entry)
            self._discard_unstarted()
        else:
            self._start_planned()
        return bool(self._live()) or (not self._stopping and self._has_planned())

    def _report_progress(self) -> None:
        """Tell the caller the children ended and running, when either changed."""
        finished = sum(entry.measurements is not None for entry in self._entries)
        running = tuple(
            f"{entry.plan.rules.target}.{entry.plan.rules.flow}" for entry in self._live()
        )
        if self._progress is not None and (finished, running) != self._reported:
            self._progress(finished, len(self._entries), running)
        self._reported = (finished, running)

    def _live(self) -> list[_Entry]:
        return [entry for entry in self._entries if entry.live]

    def _has_planned(self) -> bool:
        """Whether a child is still to start: neither started, failed to launch, nor discarded."""
        return any(entry.pending for entry in self._entries)

    def _reap_ended(self) -> None:
        """Settle and evaluate every child that has ended; set ``stopping`` on a failing verdict."""
        for entry in self._live():
            child = entry.child
            assert child is not None
            if not child.poll():
                continue
            self._settle(entry)
            if entry.withdrawn:
                continue
            entry.measurements = self._evaluate(entry)
            failed = any(
                result.verdict in _FAILING_VERDICTS
                for measurement in entry.measurements
                for result in measurement.run.results
            )
            if failed and not self._all_tables:
                self._stopping = True

    def _settle(self, entry: _Entry) -> None:
        child = entry.child
        assert child is not None
        entry.ended_at = time.monotonic()
        entry.result = child.settle()
        entry.settled = True

    def _evaluate(self, entry: _Entry) -> tuple[TableMeasurement, ...]:
        """Each table's run from the settled child; they share its wall time and reports."""
        result = entry.result
        assert result is not None
        plan = entry.plan
        wall = result.elapsed_s if result.elapsed_s is not None else self._ran_for(entry)
        baseline = (
            result.implementation_baselines.get(next(iter(result.metrics)))
            if len(result.metrics) == 1 and not result.unavailable
            else None
        )
        runs = [
            _measured(
                plan.rules,
                result.metrics,
                result.unavailable,
                result.excerpt,
                wall,
                implementation_baseline=baseline,
            )
        ]
        if plan.sim is not None:
            sim = _measured(
                plan.sim,
                result.sim_metrics,
                result.sim_unavailable,
                result.excerpt,
                wall,
                _COVERAGE_TABLE,
            )
            runs.append(sim)
        return tuple(TableMeasurement(run, result.reports, finished=True) for run in runs)

    @staticmethod
    def _ran_for(entry: _Entry) -> float:
        return max(0.0, entry.ended_at - entry.started_at)

    # --------------------------------------------------------------- withdrawal

    def _waiting_first_claim(self, pid: int) -> job_slots.SlotToken | None:
        """The waiting first claim of *pid*, when it holds no slot yet and none is requeued.

        A Flow that holds its admission and waits for a work item's claim (the same PID) is
        running: its waiting item claim is never withdrawn.
        """
        found: job_slots.SlotToken | None = None
        holders, waiters = self._store.snapshot(job_slots.CLASS_MEMORY)
        if any(token.pid == pid for token in holders):
            return None
        for token in waiters:
            if token.pid == pid and token.queue_reason is None:
                found = token
        return found

    def _withdraw_if_waiting(self, entry: _Entry) -> None:
        """Withdraw a child still waiting for its first claim; a promoted one keeps running."""
        child = entry.child
        if child is None or entry.withdrawn:
            return
        token = self._waiting_first_claim(child.pid)
        if token is not None and self._store.cancel_waiter_token(token):
            entry.withdrawn = True

    # ------------------------------------------------------------------ starting

    def _start_planned(self) -> None:
        """Start planned children whose serialization key is not currently held by a live child."""
        busy = {
            entry.plan.serial_key for entry in self._live() if entry.plan.serial_key is not None
        }
        for entry in self._entries:
            if not entry.pending:
                continue
            key = entry.plan.serial_key
            if key is not None and key in busy:
                continue
            try:
                entry.child = entry.prepared.start()
            except CheckoutFlowError as exc:
                # Before any child started nothing is measured yet: the caller refuses.
                if not any(other.child is not None for other in self._entries):
                    raise
                self._record_launch_failure(entry, exc)
                if self._stopping:
                    self._discard_unstarted()
                    return
                continue
            entry.started_at = time.monotonic()
            if key is not None:
                busy.add(key)

    def _record_launch_failure(self, entry: _Entry, error: CheckoutFlowError) -> None:
        """Give the tables of a child that could not be launched ``error`` verdicts, so earlier
        children's results are kept; the failing verdict stops the run unless ``all_tables``.
        """
        failed = FlowFailed(str(error))
        # Not finished: no child ran, so a cancellation after it must still store nothing.
        entry.measurements = tuple(
            TableMeasurement(
                TableRun(rules.identity, rules.flow, None, None, evaluate_table(rules, failed)),
                (),
                finished=False,
            )
            for rules in entry.plan.tables
        )
        if not self._all_tables:
            self._stopping = True

    # -------------------------------------------------------------- cancellation

    def _cancel(self) -> None:
        """Withdraw the waiting children, stop the running ones and settle every launched one."""
        self._cancelled = True
        live = self._live()
        for entry in live:
            self._withdraw_if_waiting(entry)
        running = [e.child for e in live if e.child is not None and not e.withdrawn]
        withdrawn = [e.child for e in live if e.child is not None and e.withdrawn]
        _stop_all(running, await_exit=withdrawn)
        for entry in live:
            self._settle(entry)
        self._discard_unstarted()

    def _discard_unstarted(self) -> None:
        for entry in self._entries:
            # A launch failure already discarded its own scratch.
            if entry.pending:
                entry.discarded = True
                entry.prepared.discard()

    def close(self) -> None:
        """Leave no child running and no scratch behind, whatever happened before."""
        live = self._live()
        try:
            _stop_all([entry.child for entry in live if entry.child is not None])
        finally:
            for entry in live:
                try:
                    self._settle(entry)
                except Exception:  # one failed settlement must not skip the others
                    logger.warning(
                        "could not settle the child of %s", entry.plan.rules.flow, exc_info=True
                    )
            self._discard_unstarted()

    # ------------------------------------------------------------------- outcome

    def outcome(self) -> ChildrenOutcome:
        """The run status and every table's run, in the order the tables were planned."""
        reason = CANCELLED_REASON if self._cancelled else STOPPED_REASON
        tables: list[TableMeasurement] = []
        unevaluated = False
        for entry in self._entries:
            measurements = entry.measurements
            if measurements is None:
                unevaluated = True
                measurements = self._not_evaluated(entry, reason)
            tables.extend(measurements)
        if self._cancelled:
            status = RunStatus.CANCELLED
        elif self._stopping and unevaluated:
            status = RunStatus.STOPPED
        else:
            status = RunStatus.COMPLETED
        return ChildrenOutcome(status, tuple(tables))

    def _not_evaluated(self, entry: _Entry, reason: str) -> tuple[TableMeasurement, ...]:
        """The runs of a child that never started, was withdrawn or was cancelled."""
        # A withdrawn or never-started child's Flow did not run, whatever its process did.
        ran = entry.child is not None and not entry.withdrawn
        wall: float | None = None
        if ran:
            elapsed = entry.result.elapsed_s if entry.result is not None else None
            wall = elapsed if elapsed is not None else self._ran_for(entry)
        reports = entry.result.reports if entry.result is not None else ()
        measurements: list[TableMeasurement] = []
        for rules in entry.plan.tables:
            results = evaluate_table(rules, FlowNotStarted(reason))
            run = TableRun(rules.identity, rules.flow, wall, None, results)
            measurements.append(TableMeasurement(run, reports, finished=False))
        return tuple(measurements)


def _stop_all(
    children: Sequence[RunningChild], *, await_exit: Sequence[RunningChild] = ()
) -> None:
    """Interrupt every child, give them one shared grace period, then kill the ones left.

    The *await_exit* children are not interrupted (a withdrawn child ends through its lost
    claim and must say so in its log) but wait for and are killed like the others. A
    ``BaseException`` while signalling or waiting (a second Ctrl-C) kills every child that
    has not ended yet and propagates: no sibling is left running.
    """
    everyone = [*children, *await_exit]
    deadline = time.monotonic() + STOP_GRACE_S
    try:
        for child in children:
            child.interrupt()
        for child in everyone:
            if not child.wait(max(0.0, deadline - time.monotonic())):
                child.kill()
    except BaseException:
        for child in everyone:
            if not child.wait(0):
                child.kill()
        raise


def _request_for(
    table: TableRules,
    index: int,
    *,
    checkout: Path,
    main_booley_dir: Path,
    report_dir: Path,
    timeout_s: float | None,
    client: str | None,
    thread: str | None,
) -> CheckoutFlowRequest:
    """The clean-checkout run of one table: ``coverage`` is the ``sim`` Flow with coverage."""
    is_coverage = table.flow == _COVERAGE_TABLE
    return CheckoutFlowRequest(
        checkout=checkout,
        main_booley_dir=main_booley_dir,
        report_dir=report_dir / f"{index:02d}-{table.flow}",
        flow=_SIM_FLOW if is_coverage else table.flow,
        target=table.target,
        timeout_s=timeout_s,
        coverage=is_coverage,
        settings=table.settings,
        client=client,
        thread=thread,
    )


def _sim_serial_key(checkout: Path) -> str | None:
    """Return the shared literal ``run_cwd`` key for *checkout*, or ``None`` when isolated."""
    if not (checkout / BOOLEY_DIR_NAME).is_dir():
        return os.path.normcase(str(checkout.resolve(strict=False)))
    return shared_literal_run_cwd(checkout)


def _attach_serial_keys(
    prepared: list[tuple[ChildPlan, PreparedChild]], checkout: Path
) -> list[tuple[ChildPlan, PreparedChild]]:
    """Tag contending Simulation Flow children with their shared literal ``run_cwd`` key."""
    if not any(plan.rules.flow in _SIM_TABLES for plan, _child in prepared):
        return prepared
    sim_key = _sim_serial_key(checkout)
    if sim_key is None:
        return prepared
    return [
        (replace(plan, serial_key=sim_key) if plan.rules.flow in _SIM_TABLES else plan, child)
        for plan, child in prepared
    ]


def _prepare_all(
    ordered: Sequence[ChildPlan],
    *,
    checkout: Path,
    main_booley_dir: Path,
    report_dir: Path,
    timeout_s: float | None,
    client: str | None,
    thread: str | None,
) -> list[tuple[ChildPlan, PreparedChild]]:
    """Preflight every child in order; a refusal for any one discards the others' scratch."""
    prepared: list[tuple[ChildPlan, PreparedChild]] = []
    try:
        for index, plan in enumerate(ordered):
            table = plan.rules
            request = _request_for(
                table,
                index,
                checkout=checkout,
                main_booley_dir=main_booley_dir,
                report_dir=report_dir,
                timeout_s=timeout_s,
                client=client,
                thread=thread,
            )
            try:
                prepared.append((plan, prepare_checkout_flow(request)))
            except CheckoutFlowError as exc:
                raise CheckoutFlowError(f"[{table.target}.{table.flow}] {exc}") from exc
        return _attach_serial_keys(prepared, checkout)
    except BaseException:
        for _plan, child in prepared:
            child.discard()
        raise


def prepare_children(
    tables: Sequence[TableRules],
    *,
    checkout: Path,
    main_booley_dir: Path,
    report_dir: Path,
    timeout_s: float | None,
    client: str | None = None,
    thread: str | None = None,
) -> list[tuple[ChildPlan, PreparedChild]]:
    """Preflight every child, cheapest cost tier first; start none.

    A refusal for any table discards the others' scratch, so a refusal starts none. A
    ``BaseException`` (a Ctrl-C) ends the running preflight and discards the same way.
    Each child's Job records the agent *client* and *thread*; ``None`` is Standalone.

    Raises:
        CheckoutFlowError: a table was refused; it names the table.
    """
    return _prepare_all(
        _plan_children(tables),
        checkout=checkout,
        main_booley_dir=main_booley_dir.resolve(),
        report_dir=report_dir,
        timeout_s=timeout_s,
        client=client,
        thread=thread,
    )


def run_children(
    prepared: Sequence[tuple[ChildPlan, PreparedChild]],
    tables: Sequence[TableRules],
    *,
    main_booley_dir: Path,
    all_tables: bool,
    cancelled: Callable[[], bool],
    progress: Callable[[int, int, tuple[str, ...]], None] | None = None,
) -> ChildrenOutcome:
    """Run the *prepared* children within the admission queue and settle every one.

    *cancelled* is polled each pass; a ``BaseException`` (a Ctrl-C) stops and settles every
    child before it propagates. *progress* gets ``(finished, total, running)``: the children ended and
    the ``<target>.<flow>`` of each child started and not ended, at the first pass and whenever
    either changes. The outcome lists the tables in *tables* order.

    Raises:
        CheckoutFlowError: the first child could not be launched.
    """
    main = main_booley_dir.resolve()
    try:
        store = job_slots.SlotStore(job_slots.project_slots_dir(main))
    except BaseException:  # nothing started: leave no scratch behind
        for _plan, child in prepared:
            child.discard()
        raise
    scheduler = ChildScheduler(prepared, store, all_tables=all_tables, progress=progress)
    try:
        while scheduler.step(cancel=cancelled()):
            time.sleep(_POLL_S)
        outcome = scheduler.outcome()
    finally:
        scheduler.close()
    position = {(table.identity, table.flow): rank for rank, table in enumerate(tables)}
    ranked = sorted(outcome.tables, key=lambda t: position[(t.run.identity, t.run.flow)])
    return ChildrenOutcome(outcome.status, tuple(ranked))


def measure_tables(
    tables: Sequence[TableRules],
    *,
    checkout: Path,
    main_booley_dir: Path,
    report_dir: Path,
    timeout_s: float | None,
    all_tables: bool,
    cancelled: Callable[[], bool],
) -> ChildrenOutcome:
    """Measure every table in *checkout*, cheapest cost tier first, within the admission queue.

    Every table is preflighted before any child starts, so a refusal for any of them starts
    none (:func:`prepare_children`, then :func:`run_children`).

    Raises:
        CheckoutFlowError: a table was refused or could not be started; it names the table.
    """
    prepared = prepare_children(
        tables,
        checkout=checkout,
        main_booley_dir=main_booley_dir,
        report_dir=report_dir,
        timeout_s=timeout_s,
    )
    return run_children(
        prepared,
        tables,
        main_booley_dir=main_booley_dir,
        all_tables=all_tables,
        cancelled=cancelled,
    )
