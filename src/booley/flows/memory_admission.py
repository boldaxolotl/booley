"""Memory admission of Flow Jobs, Specialists and the Mutation Flow (ADR 0087).

Such a Job is admitted in the ``memory`` Job Class: it holds a Memory Reservation
estimated from the Resource History and runs beside other Jobs while the
reservations fit the Memory Budget. A Job that cannot be sized runs alone. A Job is never refused, except one that uses a
licensed tool with no Seat Cap (``[jobs.seats]``).

Every number here is in MiB, the unit of the Resource History's ``peak_memory_mb``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from booley.core.boundary import require_positive_int
from booley.flows.job_estimates import (
    ESTIMATE_MARGIN,
    Fit,
    JobEstimate,
    JobRequest,
    ResourceEstimator,
    memory_margin,
    phase_occurrences,
)
from booley.runtime.job_slots import CLASS_MEMORY, MemoryClaim, SlotStore, SlotToken
from booley.runtime.memory_budget import compute_memory_budget
from booley.runtime.resource_history import (
    HistoryKey,
    history_revision,
    is_doctor_run,
    load_records,
)

logger = logging.getLogger(__name__)

#: Carries a Job's thread count into a child process that runs under its parent's claim.
JOB_THREADS_ENV = "BOOLEY_INTERNAL_JOB_THREADS"

_BYTES_PER_MIB = 1024 * 1024

#: Fixed Memory Reservation per concurrent Specialist Agent CLI call, in MiB
#: (ADR 0087, #6820). Covers the coordinator, Agent CLI, and nested MCP server.
SPECIALIST_CALL_MEMORY_MB = 512.0

_job_threads: ContextVar[int | None] = ContextVar("booley_job_threads", default=None)
_held_claim: ContextVar[SlotToken | None] = ContextVar("booley_held_claim", default=None)
_held_requests: ContextVar[tuple[JobRequest, ...] | None] = ContextVar(
    "booley_held_requests", default=None
)
_held_keys: ContextVar[tuple[HistoryKey, ...] | None] = ContextVar(
    "booley_held_keys", default=None
)

#: Flows whose Jobs report phase ends, so their reservation can shrink.
_SHRINKING_FLOWS = frozenset({"sim", "synth", "fpga"})


@dataclass(frozen=True)
class MemoryAdmissionPlan:
    """The claim a Job makes, and the warning its result carries (``None`` for none)."""

    claim: MemoryClaim
    warning: str | None = None
    #: A shrinkable claim's planned phase runs, in run order, each with its memory
    #: estimate in MiB (a key repeats once per planned run). Empty when the Job
    #: holds its claim to the end: run-alone, lint, Custom Flow and coverage Jobs.
    phases: tuple[tuple[HistoryKey, float], ...] = ()
    #: The claim runs alone only because some phase has no memory estimate yet,
    #: so a later Resource History may size it (``PlannedClaim.replan``).
    unsized: bool = False


def plan_memory_claim(
    requests: Sequence[JobRequest] | None,
    records: Sequence[dict[str, Any]],
    budget_mb: float | None,
    budget_error: str | None,
    margin: float = ESTIMATE_MARGIN,
    *,
    records_history: bool = True,
) -> MemoryAdmissionPlan:
    """Size one Job's claim (pure policy), its memory estimates at *margin*.

    A Job runs alone when the Memory Budget is unavailable, when its footprint
    is unknown (no requests, or no recorded peak for any of its phases), when
    some phase has no estimate, or when its estimate exceeds the budget. A
    warning goes with the unavailable budget, the over-budget Job, and a Job
    with a size-dependent phase its Target has never measured.
    """
    if budget_mb is None:
        return MemoryAdmissionPlan(
            MemoryClaim(budget_mb=0.0, run_alone=True),
            f"Memory Budget unavailable ({budget_error}); this Job ran alone.",
        )
    if not requests:
        return MemoryAdmissionPlan(MemoryClaim(budget_mb=budget_mb, run_alone=True))
    estimate = ResourceEstimator(records, memory_margin=margin).estimate(requests)
    plan = _claim_for_estimate(estimate, budget_mb, records_history=records_history)
    if plan.claim.run_alone:
        return plan
    claim = plan.claim
    phases = _shrinkable_phases(requests, estimate) if _can_shrink(requests) else ()
    return MemoryAdmissionPlan(claim, phases=phases)


def _claim_for_estimate(
    estimate: JobEstimate, budget_mb: float, *, records_history: bool = True
) -> MemoryAdmissionPlan:
    """The plan of a Job sized by *estimate* under *budget_mb*: its claim and warning.

    The warning names an over-budget estimate and any size-dependent phase with
    no measurement yet, one per line.
    """
    unmeasured = ", ".join(
        dict.fromkeys(f"{key.phase} on Target {key.target}" for key in estimate.unmeasured)
    )
    alone = MemoryClaim(budget_mb=budget_mb, run_alone=True, unmeasured=unmeasured or None)
    if not unmeasured:
        note: str | None = None
    elif records_history:
        note = (
            f"No memory measurement yet for {unmeasured}; this Job ran alone, "
            "and later runs are sized from its measurement."
        )
    else:
        note = f"No memory measurement yet for {unmeasured}; this Job ran alone."
    reservation = estimate.reservation_mb
    if reservation is None:
        return MemoryAdmissionPlan(alone, note, unsized=True)
    fit = estimate.fit(budget_mb)
    if fit is Fit.OVER_BUDGET:
        over = (
            f"Memory estimate {reservation:.0f} MiB exceeds the Memory Budget "
            f"of {budget_mb:.0f} MiB; this Job ran alone."
        )
        return MemoryAdmissionPlan(alone, over if note is None else f"{over}\n{note}")
    if fit is Fit.RUN_ALONE:
        return MemoryAdmissionPlan(alone, note, unsized=True)
    if reservation <= 0:
        return MemoryAdmissionPlan(alone, note)
    claim = MemoryClaim(budget_mb=budget_mb, reservation_mb=reservation)
    return MemoryAdmissionPlan(claim)


def plan_work_item_claim(
    request: JobRequest | None,
    *,
    build: bool,
    records: Sequence[dict[str, Any]],
    budget_mb: float | None,
    budget_error: str | None,
    margin: float = ESTIMATE_MARGIN,
    records_history: bool = True,
) -> MemoryAdmissionPlan:
    """Size one Simulation Record work item's plan like a Job's.

    *request* is ``None`` when the item cannot be sized (it runs alone). Its
    build phase counts only when *build* is true: a settled shared build is not
    the item's to reserve. An item never holds a licensed seat.
    """
    if request is None or budget_mb is None:
        return plan_memory_claim(None, records, budget_mb, budget_error, margin)
    keys = dict.fromkeys(
        key for key in phase_occurrences(request) if build or key.phase != "sim_build"
    )
    estimate = ResourceEstimator(records, memory_margin=margin).estimate_keys(keys)
    return _claim_for_estimate(estimate, budget_mb, records_history=records_history)


def plan_specialist_claim(
    concurrent_calls: int, budget_mb: float | None, budget_error: str | None = None
) -> MemoryAdmissionPlan:
    """Size one Specialist's ordinary claim from its concurrent Agent CLI call count.

    Reserves :data:`SPECIALIST_CALL_MEMORY_MB` times *concurrent_calls* without
    reading Resource History or applying a swap margin. When the Memory Budget
    is unavailable or the fixed reservation exceeds the budget, the Specialist
    runs alone with a warning (ADR 0087).
    """
    concurrent_calls = require_positive_int(concurrent_calls, field="concurrent_calls")
    if budget_mb is None:
        return MemoryAdmissionPlan(
            MemoryClaim(budget_mb=0.0, run_alone=True),
            f"Memory Budget unavailable ({budget_error}); this Job ran alone.",
        )
    reservation = SPECIALIST_CALL_MEMORY_MB * concurrent_calls
    if reservation > budget_mb:
        return MemoryAdmissionPlan(
            MemoryClaim(budget_mb=budget_mb, run_alone=True),
            f"Memory reservation {reservation:.0f} MiB exceeds the Memory Budget "
            f"of {budget_mb:.0f} MiB; this Job ran alone.",
        )
    return MemoryAdmissionPlan(MemoryClaim(budget_mb=budget_mb, reservation_mb=reservation))


def plan_coordinator_claim(budget_mb: float | None) -> MemoryAdmissionPlan:
    """The mutation coordinator's ordinary 0 MiB claim: it reserves nothing and blocks nobody."""
    return MemoryAdmissionPlan(MemoryClaim(budget_mb=budget_mb or 0.0, reservation_mb=0.0))


def _can_shrink(requests: Sequence[JobRequest]) -> bool:
    """Whether every request is a sim (not coverage), synth or fpga run.

    Lint, Custom Flows and coverage Jobs report no phase ends: their phase
    counts are not exactly known from the request, so they hold their claim.
    """
    return all(
        request.flow in _SHRINKING_FLOWS
        and not (request.flow == "sim" and "coverage" in request.flags)
        for request in requests
    )


def _shrinkable_phases(
    requests: Sequence[JobRequest], estimate: JobEstimate
) -> tuple[tuple[HistoryKey, float], ...]:
    """Each planned phase run with its memory estimate (every key has one: the Job is sized)."""
    by_key = {phase.key: phase.memory_mb.value or 0.0 for phase in estimate.phases}
    return tuple((key, by_key[key]) for request in requests for key in phase_occurrences(request))


def read_sandbox_limit_and_margin() -> tuple[int | None, int, float]:
    """Read the Sandbox's effective memory limit, swap allowance, and active estimate margin."""
    try:
        budget = compute_memory_budget()
    except (OSError, ValueError):
        return None, 0, ESTIMATE_MARGIN
    return budget.limit_bytes, budget.swap_bytes, memory_margin(budget.swap_bytes)


def _read_budget() -> tuple[float | None, str | None, float]:
    """Read the Memory Budget in MiB, why it is unavailable, and the estimate margin."""
    budget_mb: float | None = None
    budget_error: str | None = None
    margin = ESTIMATE_MARGIN
    try:
        budget = compute_memory_budget()
        budget_mb = budget.bytes / _BYTES_PER_MIB
        margin = memory_margin(budget.swap_bytes)
    except (OSError, ValueError) as exc:
        budget_error = str(exc)
    return budget_mb, budget_error, margin


def _read_history_and_budget(
    booley_dir: Path | None,
) -> tuple[list[dict[str, Any]], float | None, str | None, float]:
    """The Resource History records, the Memory Budget in MiB, why it is unavailable, and the margin.

    The margin is the memory estimate margin: smaller with a swap allowance,
    :data:`ESTIMATE_MARGIN` when the budget is unavailable.

    An unreadable or foreign history reads as empty (every Job unknown); an
    uncomputable budget is ``None`` with its reason. *booley_dir* is ``None``
    without a resolvable Booley Directory, which has no history.
    """
    records: list[dict[str, Any]] = []
    if booley_dir is not None:
        try:
            records = load_records(booley_dir)
        except (OSError, ValueError) as exc:
            logger.warning("Resource History unreadable; sizing Jobs as unknown: %s", exc)
    budget_mb, budget_error, margin = _read_budget()
    return records, budget_mb, budget_error, margin


def measure_memory_claim(
    booley_dir: Path | None, requests: Sequence[JobRequest] | None
) -> MemoryAdmissionPlan:
    """Read the Resource History and the Memory Budget, then size the claim."""
    return plan_memory_claim(
        requests, *_read_history_and_budget(booley_dir), records_history=not is_doctor_run()
    )


def measure_specialist_claim(concurrent_calls: int = 1) -> MemoryAdmissionPlan:
    """Read the Memory Budget (never Resource History), then size a Specialist's claim."""
    budget_mb, budget_error, _margin = _read_budget()
    return plan_specialist_claim(concurrent_calls, budget_mb, budget_error)


def measure_coordinator_claim() -> MemoryAdmissionPlan:
    """Read the Memory Budget, then make the mutation coordinator's 0 MiB ordinary claim."""
    budget_mb, _budget_error, _margin = _read_budget()
    return plan_coordinator_claim(budget_mb)


def _history_revision(booley_dir: Path | None) -> int | None:
    """Committed Resource History revision; ``None`` without a readable Booley Directory."""
    if booley_dir is None:
        return None
    try:
        return history_revision(booley_dir)
    except (OSError, ValueError):
        return None


class PlannedClaim:
    """A claim planned from the Resource History, planned again while it waits unsized.

    A claim that runs alone only because a phase has no estimate is planned
    again, as at submission, whenever the committed ``history_revision``
    changed since the last plan. Sized and over-budget claims never
    read the history again.
    """

    def __init__(
        self,
        planner: Callable[[], MemoryAdmissionPlan],
        booley_dir: Path | None,
        *,
        keys: tuple[HistoryKey, ...] | None = None,
    ) -> None:
        self._planner = planner
        self._booley_dir = booley_dir
        self.keys = keys
        # The revision is read first: a commit between the two reads shows at the next poll.
        self._revision = _history_revision(booley_dir)
        self.plan = planner()

    @property
    def claim(self) -> MemoryClaim:
        return self.plan.claim

    def replan(self, _current: MemoryClaim) -> MemoryClaim:
        """The claim now, planned again when it is unsized and the history changed."""
        if self.plan.unsized:
            revision = _history_revision(self._booley_dir)
            if revision != self._revision:
                self._revision = revision
                self.plan = self._planner()
        return self.plan.claim


@dataclass
class MemorySizing:
    """What an admitted Job lends its Simulation Record to size each work item's claim.

    ``warnings`` collects the items' distinct warnings for the Job's result.
    """

    booley_dir: Path | None
    _warnings: list[str] = field(default_factory=list[str], init=False)
    _unsized: list[PlannedClaim] = field(default_factory=list[PlannedClaim], init=False)

    @property
    def warnings(self) -> list[str]:
        """The distinct warnings so far; an unsized item adds its current plan's."""
        current = [planned.plan.warning for planned in self._unsized]
        return list(dict.fromkeys([*self._warnings, *(w for w in current if w is not None)]))

    def plan_work_item(self, request: JobRequest | None, *, build: bool) -> PlannedClaim:
        """Size one item from the history as it is now (earlier items add to it)."""

        def plan() -> MemoryAdmissionPlan:
            records, budget_mb, budget_error, margin = _read_history_and_budget(self.booley_dir)
            return plan_work_item_claim(
                request,
                build=build,
                records=records,
                budget_mb=budget_mb,
                budget_error=budget_error,
                margin=margin,
                records_history=not is_doctor_run(),
            )

        keys = (
            None
            if request is None
            else tuple(
                dict.fromkeys(
                    key for key in phase_occurrences(request) if build or key.phase != "sim_build"
                )
            )
        )
        planned = PlannedClaim(plan, self.booley_dir, keys=keys)
        if planned.plan.unsized:
            self._unsized.append(planned)
        elif planned.plan.warning is not None:
            self._warnings.append(planned.plan.warning)
        return planned


def job_threads_at_start(
    store: SlotStore, cores: int, *, own_flow: SlotToken | None = None
) -> int:
    """The thread count one memory-admitted Job gets: its share of *cores*, rounded down.

    The cores are divided by the Jobs holding a Memory Reservation. Call this
    once, right after the Job's own claim is admitted, so the holders include
    the Job itself; the result is fixed for the Job's run and later Jobs never
    shrink it. It is never above *cores* and never below one.

    A holder counts when its claim reserved memory at admission, so a holder
    that later shrank to zero (a Simulation Record Flow that dropped its
    reservation) keeps its share. A claim admitted at 0 MiB (a Mutation
    Flow coordinator) is left out. Specialists, admitted with their fixed
    reservation, count like any other holder (ADR 0087).

    A Simulation Record work item that took its own claim passes its Flow's token as
    *own_flow*: the Flow's reservation is zero by then (the Flow dropped it before the
    item's claim was submitted), so it holds no share of the cores and is left out.
    Every other caller passes nothing.
    """
    holders, _waiters = store.snapshot(CLASS_MEMORY)
    if own_flow is not None:
        holders = [token for token in holders if token.lease_id != own_flow.lease_id]
    holders = [token for token in holders if token.admitted_reserving is not False]
    return max(1, cores // max(1, len(holders)))


@contextmanager
def fixed_job_threads(count: int | None) -> Iterator[None]:
    """Make *count* the running Job's thread count (``None`` for none) inside the block."""
    token = _job_threads.set(count)
    try:
        yield
    finally:
        _job_threads.reset(token)


def job_thread_count() -> int | None:
    """The running Job's thread count: the admission's, else its parent's, else ``None``.

    The parent hands its count over in ``JOB_THREADS_ENV``. Only Booley writes
    that variable, so a malformed value raises instead of being ignored.
    """
    count = _job_threads.get()
    if count is not None:
        return count
    inherited = os.environ.get(JOB_THREADS_ENV)
    return None if inherited is None else int(inherited)


@contextmanager
def held_claim(
    token: SlotToken | None,
    *,
    requests: Sequence[JobRequest] | None = None,
    keys: Sequence[HistoryKey] | None = None,
) -> Iterator[None]:
    """Make *token* the claim the running Job or work item holds (``None`` for none) in the block."""
    reset_claim = _held_claim.set(token)
    reset_requests = _held_requests.set(None if requests is None else tuple(requests))
    reset_keys = _held_keys.set(None if keys is None else tuple(keys))
    try:
        yield
    finally:
        _held_keys.reset(reset_keys)
        _held_requests.reset(reset_requests)
        _held_claim.reset(reset_claim)


def next_reservation_mb(
    records: Sequence[dict[str, Any]], margin: float, killed_keys: Sequence[HistoryKey]
) -> float | None:
    """The Memory Reservation the next run of the current Job or work item will reserve."""
    estimator = ResourceEstimator(records, memory_margin=margin)
    held_keys = _held_keys.get()
    held_requests = _held_requests.get()
    if held_keys:
        scope_mb = estimator.estimate_keys(held_keys).reservation_mb
        if scope_mb is not None and scope_mb > 0:
            return scope_mb
    elif held_requests:
        scope_mb = estimator.estimate(held_requests).reservation_mb
        if scope_mb is not None and scope_mb > 0:
            return scope_mb
    if killed_keys:
        killed_mb = estimator.estimate_keys(killed_keys).reservation_mb
        if killed_mb is not None and killed_mb > 0:
            return killed_mb
    return None


def held_reservation_mb() -> float | None:
    """The Memory Reservation the running Job or work item holds now, in MiB.

    Read live from the claim, so a phase end that shrank it shows. ``None``
    with no claim, a claim without memory, or a run-alone claim.
    """
    token = _held_claim.get()
    memory = None if token is None else token.memory
    return None if memory is None or memory.run_alone else memory.reservation_mb
