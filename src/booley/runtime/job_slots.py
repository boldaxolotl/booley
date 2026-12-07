"""Shared SQLite WAL slot store for Job admission (ADR 0028, ADR 0087).

Sessions and Flow/Specialist subprocesses share one Sandbox. Admission
("may this Job run now, or must it wait?") uses the shared SQLite WAL
database at ``<runtime>/jobs/slots/admission.db`` (alongside Job Resource
History) through ``booley.runtime.admission_db``.

Every admission request is one row in the ``claims`` table:

* Claims sort in scheduling order: ``holding`` before ``waiting``, then
  priority, sequence, PID, ``entry_n``, and ``lease_id``. Priority 0 is
  Interactive; other requester roles use priority 1. A later Interactive
  request overtakes queued lower-priority work, but *never* a holder.
* Ranking and waiter->holder promotion run atomically inside one SQLite
  ``BEGIN IMMEDIATE`` write transaction, so two processes cannot both
  promote into the last free capacity.
* External process inspection, cancellation, and recovery run strictly
  outside SQLite write transactions.
* Stale entries — dead PID, recycled PID, or a holder past its work
  deadline — are reaped by whoever notices, releasing cancelling holders
  only after terminal proof.

The **memory** class (ADR 0087) admits by Memory Reservation: a claim holds
while the reservations of every holder plus its own fit its budget, or alone
when it is marked run-alone. A **companion** claim (a Specialist or a
mutation coordinator) never keeps another claim waiting on it alone. A waiter's
owner may replace its claim in place before an admission check
(``acquire(replan=...)``). A holder may lower its own reservation as its
phases finish (``shrink_reservation``), never raise it. A claim may take over
a holder's reservation and queue place (``submit(succeeds=...)``) in one
atomic write transaction.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from booley.core.booley_dir import BooleyPaths
from booley.core.boundary import as_int, as_positive_int, require_finite_number
from booley.core.timefmt import rfc3339_from_epoch
from booley.runtime import admission_db
from booley.runtime.execution_records import (
    RUNTIME_EXECUTION_ENV,
    ExecutionId,
    execution_paths,
    read_json,
    request_cancellation,
    verify_inherited_execution_id,
)
from booley.runtime.execution_recovery import recover_execution, recover_process_owner
from booley.runtime.job_records import DEADLINE_SLACK_SECONDS, parse_stamp, proc_cmdline
from booley.runtime.pid import (
    DEAD_PROCESS_STATES,
    ProcessIdentity,
    ProcessObservation,
    capture_process_identity,
    is_pid_alive,
    observe_process,
)

__all__ = ["MemoryClaim"]

logger = logging.getLogger(__name__)

# The one Job class (ADR 0028 Decision 5): admitted by Memory Reservation against a budget (ADR 0087).
CLASS_MEMORY = "memory"

# Requester roles → queue priority (lower sorts first). Interactive work
# jumps ahead of other queued work; holders are never displaced.
ROLE_INTERACTIVE = "interactive"
# Background baseline Jobs: queued interactive claims overtake them, and a
# holder is never displaced (ADR 0028 Decision 6).
ROLE_BACKGROUND = "background"
_ROLE_PRIORITY = {ROLE_INTERACTIVE: 0, ROLE_BACKGROUND: 1}

# Set by a process that already holds a Job Class slot for the child it spawns,
# as ``<class>/<entry name>``. The child's Flow admission then claims nothing:
# a second claim would double-count the run and wait behind its own parent.
INHERITED_SLOT_ENV = "BOOLEY_INHERITED_SLOT"

# Synthetic entry-name state prefixes. 'h' < 'w' lexicographically, matching
# SQL scheduling order (holding before waiting).
_HOLDER = "h"
_WAITER = "w"

# How often a still-queued claim repeats its "waiting for slot" narration.
NARRATE_INTERVAL_SECONDS = 30.0

SLOT_SCHEMA_VERSION = 2
LEASE_ACTIVE = "active"
LEASE_CANCELLING = "cancelling"

_CLAIM_COLUMNS = (
    "lease_id, job_class, state, priority, seq, pid, entry_n, role, argv_json, "
    "created_at, promoted_at, timeout_s, schema_version, execution_id, owner_kind, "
    "lease_state, lease_generation, owner_pid, owner_identity_kind, "
    "owner_identity_scope, owner_start_token, budget_mb, reservation_mb, run_alone, "
    "seats_json, wall_s, companion, unmeasured, queue_reason, job_json, admitted"
)
_CLASS_ORDER_SQL = (
    "ORDER BY CASE state WHEN 'holding' THEN 0 ELSE 1 END, "
    "priority ASC, seq ASC, pid ASC, entry_n ASC, lease_id ASC"
)


class ClaimLostError(RuntimeError):
    """The waiting entry vanished — the queued job was cancelled.

    Raised by ``acquire`` so a cancelled child exits instead of silently
    re-joining the queue — re-submitting would undo the cancellation.
    """


class ClaimAbortedError(RuntimeError):
    """The caller's ``should_abort`` hook fired while queued.

    Raised by ``acquire`` after withdrawing its own entry, so a shutdown
    request (e.g. the Runner's Ctrl+C event) can end a queue wait instead of
    idling until a slot frees.
    """


# Token states returned by SlotStore.refresh().
HOLDING = "holding"  # the token owns a slot — run
QUEUED = "queued"  # waiting; position is meaningful
LOST = "lost"  # the entry vanished (reaped or cancelled) — do not run


@dataclass(frozen=True)
class MemoryClaim:
    """What a memory-class entry asks for: a reservation, or the whole budget.

    ``budget_mb`` is the budget the claim is judged against (it is persisted so
    a reloaded token equals its owner's). Exactly one of ``reservation_mb`` and
    ``run_alone`` is given. A reservation above the budget could never start
    and would block the queue forever, so the caller must mark it run-alone.
    A holder may drop to zero reservation; it then blocks no claim.
    ``seats`` lists the licensed EDA tools the Job holds one seat of, each with
    the Seat Cap it is judged against (persisted like ``budget_mb``).
    ``wall_s`` is the Job's own wall-clock estimate in seconds (``None`` when it
    has no history of its own); only such a claim may jump ahead of the queue.
    ``companion`` marks a Specialist's or a mutation coordinator's claim: it
    reserves memory but never keeps another claim waiting on it alone (see
    ``_MemoryLoad._fits``), and is never run-alone.
    """

    budget_mb: float
    reservation_mb: float | None = None
    run_alone: bool = False
    seats: tuple[tuple[str, int], ...] = ()
    wall_s: float | None = None
    companion: bool = False
    #: The phases a run-alone claim has no measurement of; shown in the wait line,
    #: never read by admission.
    unmeasured: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.run_alone, bool):
            raise ValueError(f"run_alone must be a bool, got {self.run_alone!r}")
        for tool, cap in self.seats:
            if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
                raise ValueError(f"Seat Cap of {tool!r} must be a whole number >= 1, got {cap!r}")
        if require_finite_number(self.budget_mb, field="budget_mb") < 0:
            raise ValueError(f"budget_mb must be >= 0, got {self.budget_mb!r}")
        if self.wall_s is not None and require_finite_number(self.wall_s, field="wall_s") < 0:
            raise ValueError(f"wall_s must be >= 0, got {self.wall_s!r}")
        if self.run_alone:
            if self.companion:
                raise ValueError("a companion memory claim is never run-alone")
            if self.reservation_mb is not None:
                raise ValueError("a run-alone memory claim carries no reservation_mb")
            return
        if self.reservation_mb is None:
            raise ValueError("a memory claim needs reservation_mb or run_alone")
        if require_finite_number(self.reservation_mb, field="reservation_mb") < 0:
            raise ValueError(f"reservation_mb must be >= 0, got {self.reservation_mb!r}")
        if self.reservation_mb > self.budget_mb:
            raise ValueError(
                f"reservation_mb {self.reservation_mb!r} exceeds budget_mb {self.budget_mb!r}: "
                "mark the claim run_alone"
            )

    def to_payload(self) -> dict[str, object]:
        return {
            "budget_mb": self.budget_mb,
            "reservation_mb": self.reservation_mb,
            "run_alone": self.run_alone,
            "seats": dict(self.seats),
            "wall_s": self.wall_s,
            "companion": self.companion,
            "unmeasured": self.unmeasured,
        }

    @staticmethod
    def from_payload(value: object) -> MemoryClaim | None:
        """The claim an entry persisted, or None when absent or malformed."""
        if not isinstance(value, dict):
            return None
        seats = value.get("seats", {})  # an entry written before seats existed holds none
        try:
            if not isinstance(seats, dict):
                raise ValueError(f"seats must be a table, got {seats!r}")
            return MemoryClaim(
                budget_mb=value["budget_mb"],
                reservation_mb=value.get("reservation_mb"),
                run_alone=value.get("run_alone") is True,
                seats=tuple(seats.items()),
                wall_s=value.get("wall_s"),
                companion=value.get("companion") is True,
                unmeasured=_optional_text(value.get("unmeasured")),
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            return None


@dataclass(frozen=True)
class JobLabel:
    """Who an entry belongs to, for queue reports: the Job's run ID, Flow and Target.

    Presentation only: it never takes part in admission, so it lives on the
    entry beside ``argv`` rather than inside the ``MemoryClaim``. ``target`` is
    empty when the Job names none. A work item's claim carries its Job's label
    through :meth:`for_work_item`: ``work_item`` marks it as not the Job's own
    claim and ``test`` names the item's tests (empty for a Job's own claim or a
    build).
    """

    run_id: str
    flow: str
    target: str
    test: str = ""
    work_item: bool = False

    def for_work_item(self, target: str, tests: Sequence[str]) -> JobLabel:
        """This Job's label for one of its work items: the item's own Target and tests."""
        return replace(self, target=target, test=short_test_list(tests), work_item=True)

    def to_payload(self) -> dict[str, str | bool]:
        return {
            "run_id": self.run_id,
            "flow": self.flow,
            "target": self.target,
            "test": self.test,
            "work_item": self.work_item,
        }

    @staticmethod
    def from_payload(value: object) -> JobLabel | None:
        """The label an entry persisted, or None when absent or malformed."""
        if not isinstance(value, dict):
            return None
        fields = cast("dict[str, object]", value)
        run_id, flow, target = (fields.get(name) for name in ("run_id", "flow", "target"))
        test = fields.get("test", "")
        work_item = fields.get("work_item", False)
        if (
            isinstance(run_id, str)
            and isinstance(flow, str)
            and isinstance(target, str)
            and isinstance(test, str)
            and isinstance(work_item, bool)
        ):
            return JobLabel(run_id, flow, target, test, work_item)
        return None


def short_test_list(names: Sequence[str]) -> str:
    """At most three test names then ``+N`` for the rest, joined by ``,``."""
    shown = list(names[:3])
    if len(names) > 3:
        shown.append(f"+{len(names) - 3}")
    return ",".join(shown)


#: How many of the largest memory holders a queue report names.
_WAIT_HOLDERS = 3


@dataclass(frozen=True)
class MemoryWait:
    """What one queued memory claim waits for, in the terms a queue report gives.

    ``position`` is 1-based among the blocked claims. ``free_mb`` is the Memory
    Budget headroom left once the running holders and the waiters ahead that
    start now hold their reservations (what admission judges), not host free
    memory. ``seats`` lists each ``(tool, held, cap)`` whose seats are all
    taken. ``holders`` are up to three claims that reserve memory (the running
    ones and the waiters ahead that start now), largest first (run-alone first,
    shown with ``None`` for the whole budget). ``memory_fits`` is True when the
    claim's memory fits beside those holders, seats aside. ``ahead`` names the
    Job ahead whose place in queue order holds the claim, else ``None``.
    """

    position: int
    claim: MemoryClaim
    free_mb: float
    seats: tuple[tuple[str, int, int], ...]
    holders: tuple[tuple[str, float | None], ...]
    reason: str | None = None  # why the claim exists again (a requeued Job), else None
    memory_fits: bool = False
    ahead: str | None = None

    def describe(self) -> str:
        """One line: what holds the claim, leading reason first, then the largest holders."""
        memory = self._memory_clause()
        others = [
            f"waits for a {tool} seat ({held} of {cap} held)" for tool, held, cap in self.seats
        ]
        if self.ahead is not None:
            others.append(f"waits in queue order behind {self.ahead}")
        clauses = [memory, *others] if not (self.memory_fits and others) else [*others, memory]
        if self.holders:
            named = ", ".join(
                f"{name} {'whole budget' if mb is None else f'{mb:,.0f} MiB'}"
                for name, mb in self.holders
            )
            clauses.append(f"largest holders: {named}")
        return "; ".join(clauses)

    def _memory_clause(self) -> str:
        """The run-alone wait with its reason, or the need and the free memory."""
        claim = self.claim
        if not claim.run_alone:
            return (
                f"needs {claim.reservation_mb or 0.0:,.0f} MiB; {self.free_mb:,.0f} MiB free "
                f"of the {claim.budget_mb:,.0f} MiB Memory Budget"
            )
        if self.reason is not None:
            why = self.reason
        elif claim.budget_mb == 0:
            why = "Memory Budget unavailable"
        elif claim.unmeasured:
            why = f"no memory measurement yet for {claim.unmeasured}"
        else:
            why = "memory estimate unknown or above the Memory Budget"
        return f"waits to run alone ({why})"


def _holder_name(token: SlotToken) -> str:
    """``run-1 (synth, a)`` for a labelled holder, ``pid N`` when no run ID is known."""
    label = token.job
    if label is None:
        return f"pid {token.pid}"
    detail = ", ".join(part for part in (label.flow, label.target, label.test) if part)
    name = label.run_id or f"pid {token.pid}"
    return f"{name} ({detail})" if detail else name


def memory_wait(
    own: SlotToken, holders: list[SlotToken], waiters: list[SlotToken], now: float
) -> MemoryWait | None:
    """What the memory waiter *own* waits for, or None when it holds no memory claim.

    Position counts the blocked claims ahead of *own* among the *waiters*
    ranked before it, behind the running *holders*. The waiters ahead that
    start now count as holders: "free" is the Memory Budget minus their
    reservations and the holders' (nothing while a run-alone Job runs), so
    position and free memory agree the instant a holder leaves.
    """
    claim = own.memory
    if claim is None:
        return None
    ahead = [waiter for waiter in waiters if waiter.path.name < own.path.name]
    running = [
        (held.memory, parse_stamp(held.promoted_at) or parse_stamp(held.created_at))
        for held in holders
    ]
    load, started, front = _project_ahead(running, [waiter.memory for waiter in ahead], claim, now)
    admitted = [token for token, starts in zip(ahead, started, strict=True) if starts]
    memory_fits = load.fits_memory(claim)
    seats = tuple(
        (tool, load.seats_used.get(tool, 0), cap)
        for tool, cap in claim.seats
        if load.seats_used.get(tool, 0) >= cap
    )
    free_mb = 0.0 if load.alone else max(0.0, claim.budget_mb - load.used_mb)
    stopped = load.stopped
    starts_now = load.admit(claim, now)
    return MemoryWait(
        position=1 if starts_now else started.count(False) + 1,
        claim=claim,
        reason=own.queue_reason,
        free_mb=free_mb,
        seats=seats,
        holders=_largest_holders(holders, admitted),
        memory_fits=memory_fits,
        ahead=_job_ahead(ahead, started, front, starts_now=starts_now, stopped=stopped),
    )


def _largest_holders(
    holders: list[SlotToken], started: list[SlotToken]
) -> tuple[tuple[str, float | None], ...]:
    """The largest reserving claims among the running *holders* and the *started* waiters."""
    reserving = [
        (token, token.memory)
        for token in [*holders, *started]
        if token.memory is not None and _reserves(token.memory)
    ]
    largest = sorted(reserving, key=lambda pair: _holder_weight(pair[1]))[:_WAIT_HOLDERS]
    return tuple(
        (_holder_name(token), None if held.run_alone else held.reservation_mb)
        for token, held in largest
    )


def _job_ahead(
    ahead: list[SlotToken],
    started: list[bool],
    front: int | None,
    *,
    starts_now: bool,
    stopped: bool,
) -> str | None:
    """The name of the Job whose place in queue order holds the claim, else ``None``.

    A claim that starts now goes right after the nearest waiter ahead that
    starts; one that does not is held by the front when that front is a
    waiter ahead (not an unreadable holder, and not itself).
    """
    if starts_now:
        nearest = [token for token, starts in zip(ahead, started, strict=True) if starts]
        return _holder_name(nearest[-1]) if nearest else None
    return _holder_name(ahead[front]) if stopped and front is not None else None


def _holder_weight(claim: MemoryClaim) -> tuple[int, float]:
    """Sort key putting run-alone holders first, then the largest reservation."""
    return (0, 0.0) if claim.run_alone else (1, -(claim.reservation_mb or 0.0))


def _reserves(claim: MemoryClaim) -> bool:
    """True when *claim* holds memory: a run-alone claim or a reservation above zero."""
    return claim.run_alone or bool(claim.reservation_mb)


def _reserves_ordinarily(claim: MemoryClaim) -> bool:
    """True when *claim* holds memory and is not a companion claim."""
    return _reserves(claim) and not claim.companion


def _fits_among(claim: MemoryClaim, running: list[MemoryClaim], budget_mb: float) -> bool:
    """True when *claim* can start beside the *running* claims under *budget_mb*."""
    seats_held = Counter(tool for other in running for tool, _cap in other.seats)
    if any(seats_held[tool] >= cap for tool, cap in claim.seats):
        return False
    ordinary_running = any(_reserves_ordinarily(other) for other in running)
    if claim.run_alone:
        return not ordinary_running
    if any(other.run_alone for other in running):
        return False
    if not claim.companion and not ordinary_running:
        return True  # only companions hold: the first other claim starts
    used_mb = sum(other.reservation_mb or 0.0 for other in running)
    return used_mb + (claim.reservation_mb or 0.0) <= budget_mb


def _finish(start: float | None, wall_s: float | None) -> float:
    """Estimated finish epoch of a claim started at *start*; ``inf`` when either is unknown."""
    return math.inf if start is None or wall_s is None else start + wall_s


@dataclass
class _MemoryLoad:
    """Running total of the memory claims virtually started so far."""

    budget_mb: float
    used_mb: float = 0.0
    running: int = 0  # ordinary claims that reserve memory (a zero or companion holder is none)
    alone: bool = False
    stopped: bool = False  # an earlier claim could not start: only a short claim may jump it
    seats_used: dict[str, int] = field(default_factory=dict[str, int])
    # Each running claim with its estimated finish (epoch seconds; inf = unknown).
    finishes: list[tuple[float, MemoryClaim]] = field(default_factory=list)
    # When the front (first blocked) claim can start; None = unknown, nothing jumps.
    front_start: float | None = None

    def admit(self, claim: MemoryClaim | None, now: float) -> bool:
        """Start *claim* if it fits (True); else block it, and the claims behind it unless they jump."""
        if claim is None:
            self.stopped = True  # unreadable: an unknown reservation never fits
            self.front_start = None
            return False
        if self.stopped:
            if not self._may_jump(claim, now):
                return False
        elif not self._fits(claim):
            if claim.companion:
                return False  # a waiting companion is never the front: it blocks nobody
            self.stopped = True
            self.front_start = self._earliest_start(claim, now)
            return False
        self.start(claim, _finish(now, claim.wall_s))
        return True

    def start(self, claim: MemoryClaim, finish: float) -> None:
        """Count *claim* as running until the estimated *finish* (``inf`` = unknown)."""
        self.running += _reserves_ordinarily(claim)
        self.alone = self.alone or claim.run_alone
        self.used_mb += claim.reservation_mb or 0.0
        for tool, _cap in claim.seats:
            self.seats_used[tool] = self.seats_used.get(tool, 0) + 1
        self.finishes.append((finish, claim))

    def fits_memory(self, claim: MemoryClaim) -> bool:
        """True when *claim* fits the memory budget, whatever its seats."""
        return self._fits(replace(claim, seats=()))

    def _fits(self, claim: MemoryClaim) -> bool:
        """True when *claim* fits the memory budget and a seat of each tool it holds is free."""
        if any(self.seats_used.get(tool, 0) >= cap for tool, cap in claim.seats):
            return False
        if claim.run_alone:
            return self.running == 0
        if self.alone:
            return False
        if not claim.companion and self.running == 0:
            return True  # only companions hold: the first other claim starts
        # A companion claim fits under its own budget: a waiting one is judged as its owner is.
        budget_mb = claim.budget_mb if claim.companion else self.budget_mb
        return self.used_mb + (claim.reservation_mb or 0.0) <= budget_mb

    def _earliest_start(self, front: MemoryClaim, now: float) -> float | None:
        """When *front* can start under its own budget, from the running claims' finishes.

        ``now`` when it already fits; else the first finish, in finish order,
        after which it fits. An unknown finish reached first makes the answer
        unknown (None).
        """
        running = [held for _finish, held in self.finishes]
        if _fits_among(front, running, front.budget_mb):
            return now
        released = sorted(self.finishes, key=lambda pair: pair[0])
        # Once every claim has finished the front fits, so a finish is always found.
        finish = next(
            when
            for index, (when, _held) in enumerate(released)
            if _fits_among(front, [held for _f, held in released[index + 1 :]], front.budget_mb)
        )
        return None if math.isinf(finish) else finish

    def _may_jump(self, claim: MemoryClaim, now: float) -> bool:
        """True when *claim* fits now and is estimated to finish before the front starts."""
        return (
            self.front_start is not None
            and claim.wall_s is not None
            and self._fits(claim)
            and now + claim.wall_s < self.front_start
        )


def _memory_queue(
    holders: list[tuple[MemoryClaim | None, float | None]],
    ahead: list[MemoryClaim | None],
    claim: MemoryClaim,
    now: float,
) -> tuple[bool, int]:
    """Where *claim* stands behind running *holders* and the waiters *ahead*.

    Each holder comes with its start epoch (``None`` when unstamped). Returns
    ``(starts_now, position)``. The walk starts each claim in order
    against *claim*'s budget: a run-alone claim starts only when no ordinary
    claim reserves memory (companion holders do not count), any other claim only
    when nothing run-alone runs and its reservation still fits, or when only
    companion holders reserve memory. A companion claim that does not fit is
    skipped: it never becomes the front. A claim holding a seat of a licensed tool also needs a free seat
    under its own Seat Cap, which each claim carries (a cap changed while Jobs
    wait applies to new claims only). The first claim that does not start (the
    front) blocks the claims behind it, except a claim with its own wall-clock
    estimate that fits now and is estimated to finish before the front can
    start: it jumps ahead. A holder's
    finish is its start plus its estimate, unknown without either; an unknown
    finish the front waits for means nothing jumps. ``None`` (an unreadable
    claim) never fits and ends jumping, so an unknown reservation cannot
    overcommit. ``starts_now`` is the promotion rule (no waiter ahead starts
    first, and the claim starts); ``position`` counts the blocked claims ahead
    of it, and is 0 for a claim that fits.
    """
    load, started_ahead, _front = _project_ahead(holders, ahead, claim, now)
    fits = load.admit(claim, now)
    blocked_ahead = started_ahead.count(False)
    return (fits and not any(started_ahead), 0 if fits else blocked_ahead)


def _project_ahead(
    holders: list[tuple[MemoryClaim | None, float | None]],
    ahead: list[MemoryClaim | None],
    claim: MemoryClaim,
    now: float,
) -> tuple[_MemoryLoad, list[bool], int | None]:
    """The load after the running *holders* and the waiters *ahead* of *claim* are walked.

    Returns the load, which waiters ahead start, and the index of the front
    (the waiter ahead that first blocked the queue; ``None`` when none did,
    e.g. an unreadable holder stopped the walk).
    """
    load = _MemoryLoad(claim.budget_mb)
    for held, started in holders:
        if held is None:
            load.stopped = True
        else:
            load.start(held, _finish(started, held.wall_s))
    started_ahead: list[bool] = []
    front: int | None = None
    for index, waiting in enumerate(ahead):
        was_stopped = load.stopped
        started_ahead.append(load.admit(waiting, now))
        if load.stopped and not was_stopped:
            front = index
    return load, started_ahead, front


@dataclass
class TokenState:
    state: str
    position: int | None = None  # 0-based queue position when QUEUED
    # Why this entry was queued again (a requeued Job's claim); ``None`` for a first claim.
    reason: str | None = None


@dataclass(frozen=True)
class LeaseHealth:
    """Token-scoped signal that renewal no longer protects a holder."""

    lost: threading.Event


@dataclass
class SlotToken:
    """Handle for one admission request — one SQLite ``claims`` row, owned by one PID.

    ``path`` is a synthetic ordering path that updates when the claim promotes
    from waiter to holder. Treat as opaque outside this module; only the
    creating process should promote or release it (reaping stale entries is the
    one sanctioned exception).
    """

    job_class: str
    role: str
    priority: int
    seq: int
    pid: int
    n: int
    argv: list[str]
    created_at: str
    timeout_s: float | None
    path: Path
    # Stamped into the ``claims`` row when the owner promotes itself to holder
    # (None while waiting). The holder deadline anchors here, NOT at
    # created_at: queue wait must never count against the run budget.
    promoted_at: str | None = None
    schema_version: int = 1
    lease_id: str = ""
    execution_id: ExecutionId | None = None
    lease_state: str = LEASE_ACTIVE
    lease_generation: int = 0
    owner_identity: ProcessIdentity | None = None
    owner_kind: str = "process"
    lease_health: LeaseHealth = field(default_factory=lambda: LeaseHealth(threading.Event()))
    memory: MemoryClaim | None = None  # set exactly for memory-class entries
    # Why this claim exists again after the Job's first attempt was killed
    # (``None`` for a first claim); shown to the caller while the Job waits.
    queue_reason: str | None = None
    job: JobLabel | None = None  # who the entry belongs to, for queue reports only
    # Memory-class holders only: the admission ordinal, one more than the
    # largest among the class's holders when this entry was promoted. It orders
    # overlapping Jobs by admission (entry names order by priority and
    # submission, which an interactive claim can disagree with).
    admitted: int | None = None

    @property
    def is_holder(self) -> bool:
        return _is_holder_path(self.path)


def project_slots_dir(booley_dir: Path) -> Path:
    """The slot store of the Project whose Booley Directory is *booley_dir*, with no override."""
    return booley_dir / "runtime" / "jobs" / "slots"


def slots_dir(booley_dir: Path | None = None) -> Path | None:
    """Root of the shared slot store, or None when no project is resolvable.

    Project-scoped (``.booley/runtime/jobs/slots/``): admission
    arbitrates across every workload in the Sandbox, so claims share one
    directory independently of each execution's Job records. ``BOOLEY_SLOTS_DIR`` overrides for tests and doctor probes.
    """
    env = os.environ.get("BOOLEY_SLOTS_DIR", "")
    if env:
        return Path(env)
    try:
        project = booley_dir if booley_dir is not None else BooleyPaths.from_ambient().common_dir
    except (OSError, ValueError, RuntimeError):
        return None
    return project_slots_dir(project)


def _default_execution_is_terminal(execution_id: str) -> bool:
    try:
        common = BooleyPaths.from_ambient().common_dir
        payload = read_json(execution_paths(execution_id, booley_dir=common).record)
    except (OSError, RuntimeError, ValueError):
        # A sharing error that outlasted the read retries, or an unresolvable
        # Booley Directory: terminal is not proven, so release keeps the slot
        # and reaping falls through to the ordinary staleness checks.
        # release() must never raise.
        return False
    return bool(
        payload is not None
        and payload.get("state") == "terminal"
        and payload.get("tree_terminal") is True
    )


def _default_cancel_execution(execution_id: str) -> None:
    common = BooleyPaths.from_ambient().common_dir
    request_cancellation(execution_paths(execution_id, booley_dir=common))


def _default_recover_execution(execution_id: str) -> bool:
    return recover_execution(execution_id, booley_dir=BooleyPaths.from_ambient().common_dir)


def _default_recover_process_owner(identity: ProcessIdentity | None) -> bool:
    return identity is not None and recover_process_owner(identity)


def _default_inherited_execution_verifier(
    candidate: object, root: Path, owner_pid: int
) -> ExecutionId | None:
    try:
        common = BooleyPaths.from_ambient().common_dir
        if root.resolve() != project_slots_dir(common).resolve():
            return None
        return verify_inherited_execution_id(candidate, booley_dir=common, owner_pid=owner_pid)
    except (OSError, RuntimeError, ValueError):
        return None


@dataclass(frozen=True)
class SlotRecovery:
    """Injected recovery boundary for durable execution and process owners."""

    execution_is_terminal: Callable[[str], bool] = _default_execution_is_terminal
    cancel_execution: Callable[[str], None] = _default_cancel_execution
    recover_execution: Callable[[str], bool] = _default_recover_execution
    recover_process_owner: Callable[[ProcessIdentity | None], bool] = (
        _default_recover_process_owner
    )


def _entry_name(state: str, priority: int, seq: int, pid: int, n: int) -> str:
    # Fixed-width priority/sequence/PID/entry_n fields match SQL scheduling order.
    return f"{state}-p{priority}-s{seq:010d}-{pid:010d}-{n:019d}.json"


def _is_holder_path(path: Path) -> bool:
    return path.name.startswith(f"{_HOLDER}-")


def _optional_text(value: object) -> str | None:
    """A payload field that is a non-empty string, else ``None`` (absent or foreign)."""
    return value if isinstance(value, str) and value else None


def _utc_stamp(epoch: float) -> str:
    return rfc3339_from_epoch(epoch)


def _claims_table_ready(conn: Any, db_path: Path) -> bool:
    meta = admission_db.read_store_meta(conn, db_path)
    return meta is not None and "claims" in admission_db.list_user_tables(conn)


def _decode_argv(raw: object) -> list[str]:
    if not isinstance(raw, str):
        return []
    try:
        parsed: Any = json.loads(raw)
    except ValueError:
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def _decode_seats(raw: object) -> tuple[tuple[str, int], ...]:
    if not isinstance(raw, str):
        return ()
    try:
        parsed: Any = json.loads(raw)
    except ValueError:
        return ()
    if not isinstance(parsed, dict):
        return ()
    seats: list[tuple[str, int]] = []
    for tool, raw_cap in parsed.items():
        cap = as_positive_int(raw_cap, 0)
        if cap > 0:
            seats.append((str(tool), cap))
    return tuple(seats)


def _decode_owner_identity(
    owner_pid: object, kind: object, scope: object, start_token: object
) -> ProcessIdentity | None:
    if owner_pid is None or kind is None or scope is None or start_token is None:
        return None
    try:
        token = int(str(start_token))
    except ValueError:
        return None
    return ProcessIdentity.from_payload(
        {"pid": owner_pid, "identity_kind": kind, "identity_scope": scope, "start_token": token}
    )


def _decode_memory_row(
    budget_mb: object,
    reservation_mb: object,
    run_alone: object,
    seats_json: object,
    wall_s: object,
    companion: object,
    unmeasured: object,
) -> MemoryClaim | None:
    try:
        return MemoryClaim(
            budget_mb=float(cast("float | int", budget_mb)),
            reservation_mb=(
                None if reservation_mb is None else float(cast("float | int", reservation_mb))
            ),
            run_alone=bool(run_alone),
            seats=_decode_seats(seats_json),
            wall_s=None if wall_s is None else float(cast("float | int", wall_s)),
            companion=bool(companion),
            unmeasured=_optional_text(unmeasured),
        )
    except (TypeError, ValueError):
        return None


def _decode_job_label(raw: object) -> JobLabel | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed: Any = json.loads(raw)
    except ValueError:
        return None
    return JobLabel.from_payload(parsed)


def _decode_execution_id(raw: object) -> ExecutionId | None:
    if raw is None:
        return None
    try:
        return ExecutionId(raw)
    except ValueError:
        return None


def _row_to_token(root: Path, row: tuple[Any, ...]) -> SlotToken:
    job_class, state = str(row[1]), str(row[2])
    priority, seq, pid, entry_n = int(row[3]), int(row[4]), int(row[5]), int(row[6])
    prefix = _HOLDER if state == "holding" else _WAITER
    path = root / job_class / _entry_name(prefix, priority, seq, pid, entry_n)
    return SlotToken(
        job_class=job_class,
        role=str(row[7]),
        priority=priority,
        seq=seq,
        pid=pid,
        n=entry_n,
        argv=_decode_argv(row[8]),
        created_at=str(row[9]),
        timeout_s=None if row[11] is None else float(row[11]),
        path=path,
        promoted_at=_optional_text(row[10]),
        schema_version=int(row[12]),
        lease_id=str(row[0]),
        execution_id=_decode_execution_id(row[13]),
        lease_state=str(row[15]),
        lease_generation=int(row[16]),
        owner_identity=_decode_owner_identity(*row[17:21]),
        owner_kind=str(row[14]),
        memory=_decode_memory_row(*row[21:28]),
        queue_reason=_optional_text(row[28]),
        job=_decode_job_label(row[29]),
        admitted=as_int(row[30]),
    )


def _next_seq(conn: Any, job_class: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM claims WHERE job_class = ?", (job_class,)
    ).fetchone()
    return int(row[0]) + 1 if row is not None else 1


def _insert_claim_row(conn: Any, token: SlotToken) -> None:
    assert token.memory is not None
    ident = token.owner_identity
    conn.execute(
        f"INSERT INTO claims ({_CLAIM_COLUMNS}) VALUES ({', '.join('?' for _ in range(31))})",
        (
            token.lease_id,
            token.job_class,
            "holding" if token.is_holder else "waiting",
            token.priority,
            token.seq,
            token.pid,
            token.n,
            token.role,
            json.dumps(token.argv),
            token.created_at,
            token.promoted_at,
            token.timeout_s,
            token.schema_version,
            str(token.execution_id) if token.execution_id is not None else None,
            token.owner_kind,
            token.lease_state,
            token.lease_generation,
            ident.pid if ident is not None else None,
            ident.identity_kind if ident is not None else None,
            ident.identity_scope if ident is not None else None,
            str(ident.start_token) if ident is not None else None,
            token.memory.budget_mb,
            token.memory.reservation_mb,
            1 if token.memory.run_alone else 0,
            json.dumps(dict(token.memory.seats)),
            token.memory.wall_s,
            1 if token.memory.companion else 0,
            token.memory.unmeasured,
            token.queue_reason,
            json.dumps(token.job.to_payload()) if token.job is not None else None,
            token.admitted,
        ),
    )


def _select_class_tokens(conn: Any, root: Path, job_class: str) -> list[SlotToken]:
    rows = conn.execute(
        f"SELECT {_CLAIM_COLUMNS} FROM claims WHERE job_class = ? {_CLASS_ORDER_SQL}", (job_class,)
    ).fetchall()
    return [_row_to_token(root, row) for row in rows]


def _sync_token_from_row(token: SlotToken, current: SlotToken) -> None:
    token.path = current.path
    token.promoted_at = current.promoted_at
    token.admitted = current.admitted
    token.lease_state = current.lease_state
    token.lease_generation = current.lease_generation
    token.memory = current.memory


_default_pid_alive = is_pid_alive


class SlotStore:
    """Claim/queue/release over the shared SQLite WAL admission store.

    All clock/PID/proc access, including this process's own PID, is injected so
    tests can simulate multi-process interleavings deterministically; production
    callers use the defaults.
    """

    def __init__(
        self,
        root: Path,
        *,
        is_pid_alive: Callable[[int], bool] = _default_pid_alive,
        read_cmdline: Callable[[int], list[str] | None] = proc_cmdline,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        capture_identity: Callable[[int], ProcessIdentity | None] = capture_process_identity,
        observe_identity: Callable[[ProcessIdentity], ProcessObservation] = observe_process,
        recovery: SlotRecovery | None = None,
        getpid: Callable[[], int] = os.getpid,
        inherited_execution_verifier: Callable[
            [object, Path, int], ExecutionId | None
        ] = _default_inherited_execution_verifier,
    ) -> None:
        self.root = root
        self._db_path = admission_db.slots_db_path(root)
        self._is_pid_alive = is_pid_alive
        self._read_cmdline = read_cmdline
        self._now = now
        self._sleep = sleep
        self._capture_identity = capture_identity
        self._observe_identity = observe_identity
        self._recovery = recovery or SlotRecovery()
        self._getpid = getpid
        self._inherited_execution_verifier = inherited_execution_verifier
        self._deferred_releases: dict[str, threading.Event] = {}
        self._deferred_gate = threading.Lock()

    @property
    def pid(self) -> int:
        """This process's PID as the store sees it (the injected ``getpid``)."""
        return self._getpid()

    def probe_writable(self) -> None:
        """Verify the SQLite WAL admission store accepts write transactions."""
        admission_db.probe_writable(self._db_path)

    def _require_existing_db(self) -> bool:
        """Return whether ``admission.db`` exists as a usable regular file.

        Returns ``False`` only when ``admission.db`` is genuinely absent so
        non-creating callers never synthesize an empty database. Raises
        ``OSError`` if ``admission.db`` is a symlink or non-regular path (such
        as a directory) so callers fail closed instead of mistaking it for empty.
        """
        if self._db_path.is_symlink():
            raise OSError(f"{self._db_path}: refusing symlinked admission database")
        if not self._db_path.exists():
            return False
        if not self._db_path.is_file():
            raise OSError(f"{self._db_path}: admission database path is not a regular file")
        return True

    # ---------------------------------------------------------------- submit

    def submit(
        self,
        job_class: str,
        *,
        pid: int,
        argv: list[str] | None = None,
        role: str = ROLE_INTERACTIVE,
        timeout_s: float | None = None,
        execution_id: str | ExecutionId | None = None,
        memory: MemoryClaim | None = None,
        queue_reason: str | None = None,
        job: JobLabel | None = None,
        succeeds: SlotToken | None = None,
    ) -> SlotToken:
        """Join *job_class* admission; the claim waits in queue order until admitted or withdrawn."""
        if memory is None or job_class != CLASS_MEMORY:
            raise ValueError(f"only the {CLASS_MEMORY} class admits, with a memory claim")
        if not (_reserves(memory) or memory.companion):
            raise ValueError("a new memory claim must reserve memory or run alone")
        self.reap(job_class)
        owner_identity = self._capture_identity(pid)
        linked_execution = self._linked_execution(execution_id, pid)
        created_at = _utc_stamp(self._now())
        base_priority = _ROLE_PRIORITY.get(role, _ROLE_PRIORITY[ROLE_BACKGROUND])
        lease_id = uuid.uuid4().hex
        entry_n = int(lease_id[:15], 16)
        token, shrunk = self._submit_in_tx(
            job_class=job_class,
            base_priority=base_priority,
            pid=pid,
            argv=list(argv or []),
            role=role,
            timeout_s=timeout_s,
            created_at=created_at,
            lease_id=lease_id,
            entry_n=entry_n,
            linked_execution=linked_execution,
            owner_identity=owner_identity,
            memory=memory,
            queue_reason=queue_reason,
            job=job,
            succeeds=succeeds,
        )
        if shrunk and succeeds is not None and succeeds.memory is not None:
            succeeds.memory = replace(succeeds.memory, reservation_mb=0.0, run_alone=False)
        return token

    def _submit_in_tx(
        self,
        *,
        job_class: str,
        base_priority: int,
        pid: int,
        argv: list[str],
        role: str,
        timeout_s: float | None,
        created_at: str,
        lease_id: str,
        entry_n: int,
        linked_execution: ExecutionId | None,
        owner_identity: ProcessIdentity | None,
        memory: MemoryClaim,
        queue_reason: str | None,
        job: JobLabel | None,
        succeeds: SlotToken | None,
    ) -> tuple[SlotToken, bool]:
        shrunk = False
        with admission_db.open_write(self._db_path) as conn:
            admission_db.ensure_claims_schema(conn, self._db_path)
            priority, seq, shrunk = self._resolve_submit_place(
                conn, job_class, base_priority, succeeds
            )
            path = self.root / job_class / _entry_name(_WAITER, priority, seq, pid, entry_n)
            token = SlotToken(
                job_class=job_class,
                role=role,
                priority=priority,
                seq=seq,
                pid=pid,
                n=entry_n,
                argv=argv,
                created_at=created_at,
                timeout_s=timeout_s,
                path=path,
                schema_version=SLOT_SCHEMA_VERSION,
                lease_id=lease_id,
                execution_id=linked_execution,
                owner_identity=owner_identity,
                owner_kind="execution" if linked_execution is not None else "process",
                memory=memory,
                queue_reason=queue_reason,
                job=job,
            )
            _insert_claim_row(conn, token)
        return token, shrunk

    @staticmethod
    def _resolve_submit_place(
        conn: Any, job_class: str, base_priority: int, succeeds: SlotToken | None
    ) -> tuple[int, int, bool]:
        if succeeds is None or succeeds.memory is None or not _reserves(succeeds.memory):
            return base_priority, _next_seq(conn, job_class), False
        row = conn.execute(
            "SELECT state, lease_state, priority, seq, run_alone, reservation_mb "
            "FROM claims WHERE lease_id = ?",
            (succeeds.lease_id,),
        ).fetchone()
        if row is None or row[0] != "holding" or row[1] != LEASE_ACTIVE:
            raise ClaimLostError(f"the claim it succeeds is no longer held: {succeeds.path.name}")
        if int(row[4]) == 0 and row[5] == 0.0:
            return base_priority, _next_seq(conn, job_class), False
        conn.execute(
            "UPDATE claims SET reservation_mb = 0.0, run_alone = 0 "
            "WHERE lease_id = ? AND state = 'holding' AND lease_state = 'active'",
            (succeeds.lease_id,),
        )
        return int(row[2]), int(row[3]), True

    def _linked_execution(
        self, execution_id: str | ExecutionId | None, pid: int
    ) -> ExecutionId | None:
        """The execution a new entry links to: the given one, else the verified inherited one."""
        if execution_id is not None:
            return ExecutionId(execution_id)
        inherited = os.environ.get(RUNTIME_EXECUTION_ENV) or None
        if inherited is None:
            return None
        return self._inherited_execution_verifier(inherited, self.root, pid)

    # ------------------------------------------------------- refresh/promote

    def refresh(self, token: SlotToken) -> TokenState:
        """Re-derive *token*'s state, promoting it to holder atomically when its turn comes."""
        self.reap(token.job_class)
        if not self._require_existing_db():
            return TokenState(LOST)
        with admission_db.open_write(self._db_path) as conn:
            if not _claims_table_ready(conn, self._db_path):
                return TokenState(LOST)
            row = conn.execute(
                f"SELECT {_CLAIM_COLUMNS} FROM claims WHERE lease_id = ?", (token.lease_id,)
            ).fetchone()
            if row is None:
                return TokenState(LOST)
            current = _row_to_token(self.root, row)
            if current.is_holder:
                _sync_token_from_row(token, current)
                return TokenState(HOLDING)
            if current.lease_state != LEASE_ACTIVE or current.memory is None:
                return TokenState(QUEUED, position=0)
            return self._try_promote_in_tx(conn, token, current)

    def _try_promote_in_tx(self, conn: Any, token: SlotToken, current: SlotToken) -> TokenState:
        assert current.memory is not None
        tokens = _select_class_tokens(conn, self.root, token.job_class)
        holders = [item for item in tokens if item.is_holder]
        ahead = [
            item.memory
            for item in tokens
            if not item.is_holder and item.path.name < current.path.name
        ]
        running = [
            (held.memory, parse_stamp(held.promoted_at) or parse_stamp(held.created_at))
            for held in holders
        ]
        starts_now, position = _memory_queue(running, ahead, current.memory, self._now())
        if not starts_now:
            return TokenState(QUEUED, position=position)
        admitted = 1 + max((held.admitted or 0 for held in holders), default=0)
        promoted_at = _utc_stamp(self._now())
        cur = conn.execute(
            "UPDATE claims SET state = 'holding', promoted_at = ?, admitted = ? "
            "WHERE lease_id = ? AND state = 'waiting' AND lease_state = 'active'",
            (promoted_at, admitted, token.lease_id),
        )
        if cur.rowcount != 1:
            return TokenState(QUEUED, position=0)
        holder_name = _entry_name(_HOLDER, current.priority, current.seq, current.pid, current.n)
        token.path = self.root / current.job_class / holder_name
        token.promoted_at = promoted_at
        token.admitted = admitted
        token.memory = current.memory
        return TokenState(HOLDING)

    def acquire(
        self,
        job_class: str,
        *,
        pid: int,
        argv: list[str] | None = None,
        role: str = ROLE_INTERACTIVE,
        timeout_s: float | None = None,
        poll_interval: float = 1.0,
        on_queued: Callable[[int | None], None] | None = None,
        should_abort: Callable[[], bool] | None = None,
        narrate_interval_s: float = NARRATE_INTERVAL_SECONDS,
        execution_id: str | ExecutionId | None = None,
        on_submitted: Callable[[SlotToken], None] | None = None,
        memory: MemoryClaim | None = None,
        queue_reason: str | None = None,
        job: JobLabel | None = None,
        succeeds: SlotToken | None = None,
        replan: Callable[[MemoryClaim], MemoryClaim] | None = None,
    ) -> SlotToken:
        """Submit and wait for a holder, withdrawing on cancellation or failure."""
        token = self.submit(
            job_class,
            pid=pid,
            argv=argv,
            role=role,
            timeout_s=timeout_s,
            execution_id=execution_id,
            memory=memory,
            queue_reason=queue_reason,
            job=job,
            succeeds=succeeds,
        )
        if on_submitted is not None:
            on_submitted(token)
        try:
            return self._wait_for_promotion(
                token,
                should_abort=should_abort,
                on_queued=on_queued,
                poll_interval=poll_interval,
                narrate_interval_s=narrate_interval_s,
                replan=replan,
            )
        except BaseException:
            self.release(token)
            raise

    def _wait_for_promotion(
        self,
        token: SlotToken,
        *,
        should_abort: Callable[[], bool] | None,
        on_queued: Callable[[int | None], None] | None,
        poll_interval: float,
        narrate_interval_s: float,
        replan: Callable[[MemoryClaim], MemoryClaim] | None = None,
    ) -> SlotToken:
        last_position: int | None = None
        last_narrated: float | None = None
        while self._claim_exists(token):
            if should_abort is not None and should_abort():
                raise ClaimAbortedError(
                    f"aborted while waiting for {token.job_class} admission (shutdown requested)"
                )
            if (
                replan is not None
                and token.memory is not None
                and not self._replanned(token, token.memory, replan)
            ):
                break
            state = self.refresh(token)
            if state.state == HOLDING:
                return token
            if state.state == LOST:
                break
            now = self._now()
            due = last_narrated is None or now - last_narrated >= narrate_interval_s
            if on_queued is not None and (state.position != last_position or due):
                last_position, last_narrated = state.position, now
                on_queued(state.position)
            self._sleep(poll_interval)
        raise ClaimLostError(
            f"{token.job_class} queue entry vanished while waiting — the job was cancelled"
        )

    def _replanned(
        self, token: SlotToken, held: MemoryClaim, replan: Callable[[MemoryClaim], MemoryClaim]
    ) -> bool:
        wanted = replace(replan(held), seats=held.seats)
        return wanted == held or self._resize_waiter(token, wanted)

    def _resize_waiter(self, token: SlotToken, claim: MemoryClaim) -> bool:
        """Replace an active waiter's claim in SQLite; False when the waiter is gone."""
        if not self._require_existing_db():
            return False
        with admission_db.open_write(self._db_path) as conn:
            if not _claims_table_ready(conn, self._db_path):
                return False
            cur = conn.execute(
                "UPDATE claims SET budget_mb = ?, reservation_mb = ?, run_alone = ?, "
                "seats_json = ?, wall_s = ?, companion = ?, unmeasured = ? "
                "WHERE lease_id = ? AND state = 'waiting' AND lease_state = 'active'",
                (
                    claim.budget_mb,
                    claim.reservation_mb,
                    1 if claim.run_alone else 0,
                    json.dumps(dict(claim.seats)),
                    claim.wall_s,
                    1 if claim.companion else 0,
                    claim.unmeasured,
                    token.lease_id,
                ),
            )
            if cur.rowcount != 1:
                return False
        token.memory = claim
        return True

    def _claim_exists(self, token: SlotToken) -> bool:
        if not self._require_existing_db():
            return False
        with admission_db.open_read(self._db_path) as conn:
            if not _claims_table_ready(conn, self._db_path):
                return False
            row = conn.execute(
                "SELECT 1 FROM claims WHERE lease_id = ? LIMIT 1", (token.lease_id,)
            ).fetchone()
            return row is not None

    # ------------------------------------------------------- release/inspect

    def release(self, token: SlotToken) -> None:
        """Release a slot or withdraw a queued entry. Idempotent, never raises."""
        with self._deferred_gate:
            deferred = self._deferred_releases.get(token.lease_id)
            if deferred is not None and not deferred.is_set():
                return
            if deferred is not None:
                self._deferred_releases.pop(token.lease_id, None)
        try:
            if not self._require_existing_db():
                return
            cancelling = self._release_active_or_load_cancelling(token)
            if cancelling is None:
                return
            if self._cancelling_is_terminal(cancelling):
                self._delete_claim_guarded(token.lease_id, require_cancelling=True)
        except (OSError, ValueError) as exc:
            logger.warning("Could not release Memory Reservation %s: %s", token.path.name, exc)

    def _release_active_or_load_cancelling(self, token: SlotToken) -> SlotToken | None:
        with admission_db.open_write(self._db_path) as conn:
            if not _claims_table_ready(conn, self._db_path):
                return None
            cur = conn.execute(
                "DELETE FROM claims WHERE lease_id = ? AND lease_state = 'active'",
                (token.lease_id,),
            )
            if cur.rowcount == 1:
                return None
            row = conn.execute(
                f"SELECT {_CLAIM_COLUMNS} FROM claims WHERE lease_id = ?", (token.lease_id,)
            ).fetchone()
            if row is None:
                return None
            current = _row_to_token(self.root, row)
            return current if current.lease_state == LEASE_CANCELLING else None

    def _cancelling_is_terminal(self, current: SlotToken) -> bool:
        if current.owner_kind == "execution":
            return current.execution_id is not None and self._recovery.execution_is_terminal(
                current.execution_id
            )
        return self._owner_is_stale(current)

    def defer_release_until(self, token: SlotToken, terminal: threading.Event) -> None:
        """Keep one holder unavailable until its escaped owner actually exits."""
        with self._deferred_gate:
            current = self._deferred_releases.get(token.lease_id)
            if current is not None and current is not terminal:
                raise RuntimeError("slot token already has another deferred release")
            self._deferred_releases[token.lease_id] = terminal
        monitor = threading.Thread(
            target=self._finish_deferred_release,
            args=(token, terminal),
            name=f"booley-deferred-slot-{token.lease_id[:8]}",
            daemon=True,
        )
        monitor.start()

    def _finish_deferred_release(self, token: SlotToken, terminal: threading.Event) -> None:
        terminal.wait()
        self.release(token)

    def renew(self, token: SlotToken) -> bool:
        """Confirm active holder state in SQLite without time-based lease expiry."""
        try:
            if not self._require_existing_db():
                token.lease_health.lost.set()
                return False
            with admission_db.open_write(self._db_path) as conn:
                if not _claims_table_ready(conn, self._db_path):
                    token.lease_health.lost.set()
                    return False
                cur = conn.execute(
                    "UPDATE claims SET lease_generation = lease_generation + 1 "
                    "WHERE lease_id = ? AND state = 'holding' AND lease_state = 'active'",
                    (token.lease_id,),
                )
                if cur.rowcount != 1:
                    token.lease_health.lost.set()
                    return False
                row = conn.execute(
                    "SELECT lease_generation FROM claims WHERE lease_id = ?", (token.lease_id,)
                ).fetchone()
                generation = int(row[0]) if row is not None else token.lease_generation + 1
        except (OSError, ValueError):
            token.lease_health.lost.set()
            return False
        token.lease_generation = generation
        return True

    def shrink_reservation(self, token: SlotToken, reservation_mb: float) -> bool:
        """Lower an active holder's Memory Reservation; never raise it (ADR 0087)."""
        try:
            target_mb = require_finite_number(reservation_mb, field="reservation_mb")
            if target_mb < 0 or not self._require_existing_db():
                return False
            lowered = self._shrink_in_tx(token, target_mb)
        except (OSError, ValueError):
            return False
        if lowered is None:
            return False
        token.memory = lowered
        return True

    def _shrink_in_tx(self, token: SlotToken, reservation_mb: float) -> MemoryClaim | None:
        with admission_db.open_write(self._db_path) as conn:
            if not _claims_table_ready(conn, self._db_path):
                return None
            row = conn.execute(
                f"SELECT {_CLAIM_COLUMNS} FROM claims WHERE lease_id = ?", (token.lease_id,)
            ).fetchone()
            if row is None:
                return None
            current = _row_to_token(self.root, row)
            if (
                not current.is_holder
                or current.lease_state != LEASE_ACTIVE
                or current.memory is None
                or not self._lowers(current.memory, reservation_mb)
            ):
                return None
            cur = conn.execute(
                "UPDATE claims SET reservation_mb = ?, run_alone = 0 "
                "WHERE lease_id = ? AND state = 'holding' AND lease_state = 'active'",
                (reservation_mb, token.lease_id),
            )
            if cur.rowcount != 1:
                return None
            return replace(current.memory, reservation_mb=reservation_mb, run_alone=False)

    @staticmethod
    def _lowers(held: MemoryClaim, reservation_mb: float) -> bool:
        """True when *reservation_mb* is a drop to zero or strictly under a sized *held* claim."""
        if reservation_mb == 0:
            return _reserves(held)
        return held.reservation_mb is not None and reservation_mb < held.reservation_mb

    def observe(self, job_class: str) -> tuple[list[SlotToken], list[SlotToken]]:
        """Read slot entries in a read transaction without reaping or creating files."""
        holders: list[SlotToken] = []
        waiters: list[SlotToken] = []
        if not self._require_existing_db():
            return holders, waiters
        with admission_db.open_read(self._db_path) as conn:
            if not _claims_table_ready(conn, self._db_path):
                return holders, waiters
            for token in _select_class_tokens(conn, self.root, job_class):
                (holders if token.is_holder else waiters).append(token)
        return holders, waiters

    def snapshot(self, job_class: str) -> tuple[list[SlotToken], list[SlotToken]]:
        """(holders, waiters) in scheduling order after reaping stale entries."""
        self.reap(job_class)
        return self.observe(job_class)

    def execution_token_absent(self, job_class: str, execution_id: str) -> bool:
        """Prove no entry of *job_class* carries *execution_id*; fail closed on read error."""
        try:
            self.reap(job_class)
            if not self._require_existing_db():
                return True
            with admission_db.open_read(self._db_path) as conn:
                if not _claims_table_ready(conn, self._db_path):
                    return True
                row = conn.execute(
                    "SELECT 1 FROM claims WHERE job_class = ? AND execution_id = ? LIMIT 1",
                    (job_class, execution_id),
                ).fetchone()
                return row is None
        except (OSError, ValueError):
            return False

    def cancel_waiter(self, pid: int) -> bool:
        """Atomically withdraw the first active QUEUED entry owned by *pid*."""
        self.reap(CLASS_MEMORY)
        if not self._require_existing_db():
            return False
        with admission_db.open_write(self._db_path) as conn:
            if not _claims_table_ready(conn, self._db_path):
                return False
            row = conn.execute(
                "SELECT lease_id FROM claims "
                "WHERE job_class = ? AND pid = ? AND state = 'waiting' AND lease_state = 'active' "
                "ORDER BY priority ASC, seq ASC, pid ASC, entry_n ASC, lease_id ASC LIMIT 1",
                (CLASS_MEMORY, pid),
            ).fetchone()
            if row is None:
                return False
            cur = conn.execute(
                "DELETE FROM claims WHERE lease_id = ? "
                "AND state = 'waiting' AND lease_state = 'active'",
                (row[0],),
            )
            return cur.rowcount == 1

    def cancel_waiter_token(self, token: SlotToken) -> bool:
        """Withdraw *token* while it is still an active waiter."""
        if token.is_holder or not self._require_existing_db():
            return False
        with admission_db.open_write(self._db_path) as conn:
            if not _claims_table_ready(conn, self._db_path):
                return False
            cur = conn.execute(
                "DELETE FROM claims WHERE lease_id = ? "
                "AND state = 'waiting' AND lease_state = 'active'",
                (token.lease_id,),
            )
            return cur.rowcount == 1

    def begin_token_recovery(self, token: SlotToken) -> bool:
        """Transition *token* (execution- or process-owned) to ``cancelling`` without freeing capacity."""
        if not self._require_existing_db():
            return False
        result = self._mark_token_cancelling(token.lease_id)
        if result is None:
            return False
        owner_kind, execution_id, generation, newly_transitioned = result
        token.lease_state = LEASE_CANCELLING
        token.lease_generation = generation
        token.lease_health.lost.set()
        if newly_transitioned and owner_kind == "execution" and execution_id is not None:
            self._recovery.cancel_execution(execution_id)
        return True

    def _mark_token_cancelling(self, lease_id: str) -> tuple[str, str | None, int, bool] | None:
        with admission_db.open_write(self._db_path) as conn:
            if not _claims_table_ready(conn, self._db_path):
                return None
            row = conn.execute(
                "SELECT owner_kind, execution_id, lease_state, lease_generation "
                "FROM claims WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
            if row is None:
                return None
            owner_kind = str(row[0])
            execution_id = str(row[1]) if row[1] is not None else None
            if owner_kind == "execution" and execution_id is None:
                return None
            generation = int(row[3])
            if str(row[2]) == LEASE_CANCELLING:
                return owner_kind, execution_id, generation, False
            cur = conn.execute(
                "UPDATE claims SET lease_state = 'cancelling', "
                "lease_generation = lease_generation + 1 "
                "WHERE lease_id = ? AND lease_state = 'active'",
                (lease_id,),
            )
            newly = cur.rowcount == 1
            return owner_kind, execution_id, generation + (1 if newly else 0), newly

    def token_absent(self, token: SlotToken) -> bool:
        """Prove the exact lease ID is absent from its Job class; fail closed on read error."""
        try:
            self.reap(token.job_class)
            if not self._require_existing_db():
                return True
            with admission_db.open_read(self._db_path) as conn:
                if not _claims_table_ready(conn, self._db_path):
                    return True
                row = conn.execute(
                    "SELECT 1 FROM claims WHERE lease_id = ? LIMIT 1", (token.lease_id,)
                ).fetchone()
                return row is None
        except (OSError, ValueError):
            return False

    def memory_wait(self, pid: int) -> MemoryWait | None:
        """What the memory waiter owned by *pid* waits for, or None when it is not one."""
        holders, waiters = self.snapshot(CLASS_MEMORY)
        for waiter in waiters:
            if waiter.pid == pid:
                return memory_wait(waiter, holders, waiters, self._now())
        return None

    def state_for_pid(self, pid: int) -> TokenState | None:
        """Admission state of the entry owned by *pid*, or None when absent."""
        holders, waiters = self.snapshot(CLASS_MEMORY)
        holding = [tok for tok in holders if tok.pid == pid]
        if holding:
            reason = next((tok.queue_reason for tok in holding if tok.queue_reason), None)
            return TokenState(HOLDING, reason=reason)
        for position, tok in enumerate(waiters):
            if tok.pid == pid:
                return TokenState(QUEUED, position=position, reason=tok.queue_reason)
        return None

    # ----------------------------------------------------------------- reap

    def reap(self, job_class: str) -> list[str]:
        """Remove provably-stale entries with external recovery outside SQLite write locks."""
        if not self._require_existing_db():
            return []
        with admission_db.open_read(self._db_path) as conn:
            if not _claims_table_ready(conn, self._db_path):
                return []
            candidates = _select_class_tokens(conn, self.root, job_class)
        reaped: list[str] = []
        for tok in candidates:
            if tok.schema_version > SLOT_SCHEMA_VERSION:
                continue
            removed = (
                self._reap_execution_token(tok)
                if tok.owner_kind == "execution"
                else self._reap_process_token(tok)
            )
            if removed:
                reaped.append(tok.path.name)
                logger.info("Reaped stale Memory Reservation %s", tok.path.name)
        return reaped

    def _claim_cancelling(self, lease_id: str) -> tuple[bool, bool]:
        if not self._require_existing_db():
            return False, False
        with admission_db.open_write(self._db_path) as conn:
            if not _claims_table_ready(conn, self._db_path):
                return False, False
            row = conn.execute(
                "SELECT lease_state FROM claims WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            if row is None:
                return False, False
            if str(row[0]) == LEASE_CANCELLING:
                return True, False
            cur = conn.execute(
                "UPDATE claims SET lease_state = 'cancelling', "
                "lease_generation = lease_generation + 1 "
                "WHERE lease_id = ? AND lease_state = 'active'",
                (lease_id,),
            )
            return True, cur.rowcount == 1

    def _delete_claim_guarded(self, lease_id: str, *, require_cancelling: bool) -> bool:
        if not self._require_existing_db():
            return False
        with admission_db.open_write(self._db_path) as conn:
            if not _claims_table_ready(conn, self._db_path):
                return False
            if require_cancelling:
                cur = conn.execute(
                    "DELETE FROM claims WHERE lease_id = ? AND lease_state = 'cancelling'",
                    (lease_id,),
                )
            else:
                cur = conn.execute("DELETE FROM claims WHERE lease_id = ?", (lease_id,))
            return cur.rowcount == 1

    def _reap_execution_token(self, tok: SlotToken) -> bool:
        if tok.execution_id is None:
            return False
        if self._recovery.execution_is_terminal(tok.execution_id):
            present, _newly = self._claim_cancelling(tok.lease_id)
            return present and self._delete_claim_guarded(tok.lease_id, require_cancelling=True)
        expired = tok.is_holder and self._work_deadline_expired(tok)
        if not (tok.lease_state == LEASE_CANCELLING or self._owner_is_stale(tok) or expired):
            return False
        present, newly = self._claim_cancelling(tok.lease_id)
        if not present:
            return False
        if newly:
            self._recovery.cancel_execution(tok.execution_id)
        if not self._recovery.recover_execution(tok.execution_id):
            return False
        return self._delete_claim_guarded(tok.lease_id, require_cancelling=True)

    def _reap_process_token(self, tok: SlotToken) -> bool:
        if self._owner_is_stale(tok):
            return self._delete_claim_guarded(tok.lease_id, require_cancelling=False)
        expired = tok.is_holder and self._work_deadline_expired(tok)
        if not (tok.lease_state == LEASE_CANCELLING or expired):
            return False
        present, _newly = self._claim_cancelling(tok.lease_id)
        if not present:
            return False
        owner = tok.owner_identity or self._capture_identity(tok.pid)
        if not self._recovery.recover_process_owner(owner):
            return False
        return self._delete_claim_guarded(tok.lease_id, require_cancelling=True)

    def _owner_is_stale(self, tok: SlotToken) -> bool:
        if self._process_is_gone(tok.pid, tok.owner_identity):
            return True
        return tok.owner_identity is None and self._argv_was_reused(tok)

    def _process_is_gone(self, pid: int, identity: ProcessIdentity | None) -> bool:
        """Dead, a zombie, or (with a captured identity) its PID now another process."""
        if identity is not None:
            return self._observe_identity(identity).state in DEAD_PROCESS_STATES
        return not self._is_pid_alive(pid)

    def _argv_was_reused(self, tok: SlotToken) -> bool:
        if not tok.argv:
            return False
        cmdline = self._read_cmdline(tok.pid)
        return cmdline is not None and cmdline != tok.argv

    def _work_deadline_expired(self, tok: SlotToken) -> bool:
        if tok.timeout_s is None:
            return False
        started = parse_stamp(tok.promoted_at)
        return bool(
            started is not None and self._now() > started + tok.timeout_s + DEADLINE_SLACK_SECONDS
        )
