"""The scheduler of a measurement's child Flows (#3952), against a real slot store.

The children are scripted fakes: no process runs. Their admission claims are real entries in
a :class:`~booley.runtime.job_slots.SlotStore` whose process checks are faked, so the start order
and the withdrawal of a waiting claim are the store's own behavior.
The real child processes are covered in ``test_measure_children_flows.py``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from booley.flows.metric_declarations import FlowMetricValues
from booley.harness.checkout_flow import CheckoutFlowError, CheckoutFlowResult, CheckoutFlowStatus
from booley.measurement.metrics_file import Bound, TableRules
from booley.measurement.run_document import RunStatus, Verdict
from booley.runtime import job_slots
from booley.runtime.endpoint_execution import OOM_REQUEUE_REASON
from tests.test_job_slots import FakeWorld, make_store, spawn

if TYPE_CHECKING:
    from booley.harness.measure_children import ChildrenOutcome

# The scheduler module is imported inside each test body, so its absence fails that test,
# not collection.

BOUND = 5


@pytest.fixture()
def world() -> FakeWorld:
    return FakeWorld()


@pytest.fixture()
def root_dir(tmp_path: Path) -> Path:
    return tmp_path / "slots"


def table(target: str, flow: str = "lint", *, bounded: bool = True) -> TableRules:
    """A table of *flow*; bounded, ``warnings`` at most ``BOUND`` (the lint metric)."""
    bounds = (Bound("warnings_max", "warnings", "max", BOUND, None, None, None),)
    return TableRules(target, f"core#{target}", flow, bounds if bounded else (), ())


def result(
    warnings: int | None, *, elapsed_s: float | None = 1.5, excerpt: str = "boom"
) -> CheckoutFlowResult:
    """A settled child: its ``warnings`` value, or no values at all when None."""
    metrics = (
        {}
        if warnings is None
        else {"t": FlowMetricValues(plain={"warnings": warnings}, per_clock={})}
    )
    return CheckoutFlowResult(
        run_id="run",
        status=CheckoutFlowStatus.PASSED if warnings is not None else CheckoutFlowStatus.FAILED,
        exit_code=0 if warnings is not None else 1,
        reports=(Path("report.json"),),
        metrics=metrics,
        log=Path("job.log"),
        excerpt=None if warnings is not None else excerpt,
        elapsed_s=elapsed_s,
    )


MET, UNMET, ERRORED = result(0), result(BOUND + 4), result(None)
Claim = Callable[[job_slots.SlotStore, int], job_slots.SlotToken]


class FakeChild:
    """A scripted child, prepared and then started: it ends when told to, or on SIGINT."""

    raise_on_first_wait = False  # a Ctrl-C while the scheduler awaits this child
    raise_on_interrupt = False  # a Ctrl-C while the scheduler signals this child

    def __init__(self, fleet: Fleet, target: str, claim: Claim | None) -> None:
        self.fleet, self.target, self.claim = fleet, target, claim
        self.pid = 0
        self.token: job_slots.SlotToken | None = None
        self.outcome = MET
        self.started = self.discarded = self.ended = self.interrupted = self.killed = False
        self.settles = 0

    def start(self) -> FakeChild:
        """Start the child's process and open its first claim."""
        self.pid = self.fleet.next_pid
        self.fleet.next_pid += 1
        spawn(self.fleet.world, self.pid)
        if self.claim is not None:
            self.token = self.claim(self.fleet.store, self.pid)
        self.started = True
        self.fleet.started.append(self.target)
        return self

    def discard(self) -> None:
        self.discarded = True

    def finish(self, outcome: CheckoutFlowResult = MET) -> None:
        """The child's process ends with *outcome*; its claim goes with it."""
        self.outcome = outcome
        self.ended = True
        self.fleet.world.alive.pop(self.pid, None)

    def poll(self) -> bool:
        return self.ended

    def interrupt(self) -> None:
        self.interrupted = True
        if self.raise_on_interrupt:
            raise KeyboardInterrupt
        if self.fleet.exits_on_interrupt:
            self.finish(ERRORED)

    def wait(self, timeout_s: float) -> bool:
        if not self.ended and self.token is not None and not self.token.path.exists():
            self.finish(ERRORED)  # a withdrawn claim ends the child by itself
        if self.raise_on_first_wait:
            self.raise_on_first_wait = False
            raise KeyboardInterrupt
        return self.ended

    def kill(self) -> None:
        self.killed = True
        self.finish(ERRORED)

    def settle(self) -> CheckoutFlowResult:
        self.settles += 1
        return self.outcome


class Fleet:
    """The children of one measurement, whose Memory Budget holds *slots* equal claims at once."""

    def __init__(self, root: Path, world: FakeWorld, *, slots: int) -> None:
        self.world = world
        self.store = make_store(root, world)
        self.slots = slots
        self.next_pid = 1000
        self.started: list[str] = []
        self.exits_on_interrupt = True
        self.children: dict[str, FakeChild] = {}

    def slot_claim(self, store: job_slots.SlotStore, pid: int) -> job_slots.SlotToken:
        """The first claim of a Flow child: one of the budget's *slots* equal reservations."""
        claim = job_slots.MemoryClaim(budget_mb=self.slots, reservation_mb=1)
        return store.submit(
            job_slots.CLASS_MEMORY, pid=pid, role=job_slots.ROLE_INTERACTIVE, memory=claim
        )

    def scheduler(self, names: str | list[str], claim: Claim | None = None, **options: object):
        """A scheduler of one bounded lint table per name; ``all_tables`` defaults on."""
        from booley.harness.measure_children import ChildScheduler

        for name in names:
            self.children[name] = FakeChild(self, name, claim)
        planned = [(table(name), child) for name, child in self.children.items()]
        return ChildScheduler(planned, self.store, **{"all_tables": True, **options})  # type: ignore[arg-type]

    def child(self, target: str) -> FakeChild:
        child = self.children[target]
        assert child.started, f"{target} has not started"
        return child

    def live(self) -> list[str]:
        return [name for name, child in self.children.items() if child.started and not child.ended]

    def refuse_start(self, target: str) -> None:
        """*target*'s child cannot be launched."""

        def refuse() -> FakeChild:
            raise CheckoutFlowError("Flow 'lint' could not be started: disk full")

        self.children[target].start = refuse  # type: ignore[method-assign]


def per_target(outcome: ChildrenOutcome, value: Callable[..., object]) -> dict[str, object]:
    """*value* of each table's measurement, by target."""
    return {measured.run.identity.split("#")[1]: value(measured) for measured in outcome.tables}


def by_target(outcome: ChildrenOutcome) -> dict[str, object]:
    return per_target(outcome, lambda measured: tuple(r.verdict for r in measured.run.results))


def test_every_child_starts_at_once_whatever_the_free_slots(root_dir: Path, world: FakeWorld):
    fleet = Fleet(root_dir, world, slots=1)
    names = [f"t{number}" for number in range(9)]
    scheduler = fleet.scheduler(names, fleet.slot_claim)
    scheduler.step(cancel=False)
    assert fleet.started == names  # none is held back
    assert len(fleet.live()) == 9
    while scheduler.step(cancel=False):
        fleet.child(fleet.live()[0]).finish()
    assert scheduler.outcome().status is RunStatus.COMPLETED


def test_scheduler_reports_flows_finished_of_total_and_the_running_flows(
    root_dir: Path, world: FakeWorld
):
    fleet = Fleet(root_dir, world, slots=3)
    reported: list[tuple[int, int, tuple[str, ...]]] = []
    scheduler = fleet.scheduler("ab", progress=lambda *report: reported.append(report))

    scheduler.step(cancel=False)
    scheduler.step(cancel=False)  # nothing ended: no repeat
    fleet.child("a").finish()
    scheduler.step(cancel=False)
    fleet.child("b").finish()
    assert not scheduler.step(cancel=False)

    assert reported == [
        (0, 2, ()),
        (0, 2, ("a.lint", "b.lint")),  # both children started
        (1, 2, ("b.lint",)),
        (2, 2, ()),
    ]


WAITING = "cdefghi"


def failing_script(root_dir: Path, world: FakeWorld, *, all_tables: bool):
    """Nine children (a, b and seven more), all started at once.

    ``a`` and ``b`` hold the two slots, the other seven wait behind them.
    """
    fleet = Fleet(root_dir, world, slots=2)
    scheduler = fleet.scheduler("ab" + WAITING, fleet.slot_claim, all_tables=all_tables)
    scheduler.step(cancel=False)
    assert fleet.started == list("ab" + WAITING)
    for name in "ab":
        assert fleet.store.refresh(fleet.child(name).token).state == job_slots.HOLDING  # type: ignore[arg-type]
    for name in WAITING:
        assert fleet.store.state_for_pid(fleet.child(name).pid).state == job_slots.QUEUED  # type: ignore[union-attr]
    return fleet, scheduler


@pytest.mark.parametrize("failing", [UNMET, ERRORED], ids=["unmet", "error"])
def test_a_failing_verdict_withdraws_waiting_children_and_keeps_running_ones(
    root_dir: Path, world: FakeWorld, failing: CheckoutFlowResult
):
    from booley.harness.measure_children import STOPPED_REASON

    fleet, scheduler = failing_script(root_dir, world, all_tables=False)
    waiting = [fleet.child(name) for name in WAITING]

    fleet.child("a").finish(failing)
    assert scheduler.step(cancel=False)
    # The waiting children's claims are withdrawn; the running one keeps its slot.
    assert [fleet.store.state_for_pid(child.pid) for child in waiting] == [None] * 7
    assert fleet.store.state_for_pid(fleet.child("b").pid) is not None
    for child in waiting:
        child.finish(ERRORED)  # a withdrawn child ends through its lost claim
    assert scheduler.step(cancel=False)

    fleet.child("b").finish(result(1))
    assert not scheduler.step(cancel=False)
    outcome = scheduler.outcome()

    assert outcome.status is RunStatus.STOPPED
    verdicts = by_target(outcome)
    assert verdicts["a"] == ((Verdict.UNMET,) if failing is UNMET else (Verdict.ERROR,))
    assert verdicts["b"] == (Verdict.MET,)
    assert {verdicts[name] for name in WAITING} == {(Verdict.NOT_EVALUATED,)}
    finished = per_target(outcome, lambda measured: measured.finished)
    assert finished == {"a": True, "b": True, **dict.fromkeys(WAITING, False)}
    walls = per_target(outcome, lambda measured: measured.run.wall_time_s)
    assert walls["b"] == 1.5
    assert {walls[name] for name in WAITING} == {None}
    details = {r.detail for run in outcome.tables[2:] for r in run.run.results}
    assert details == {STOPPED_REASON}
    scheduler.close()
    assert [child.settles for child in (*waiting, fleet.child("a"), fleet.child("b"))] == [1] * 9


def test_all_tables_runs_every_child_after_a_failing_verdict(root_dir: Path, world: FakeWorld):
    fleet, scheduler = failing_script(root_dir, world, all_tables=True)

    fleet.child("a").finish(UNMET)
    assert scheduler.step(cancel=False)
    assert fleet.store.state_for_pid(fleet.child("c").pid) is not None  # not withdrawn
    for name in "b" + WAITING:
        fleet.child(name).finish()
    assert not scheduler.step(cancel=False)
    outcome = scheduler.outcome()

    assert outcome.status is RunStatus.COMPLETED
    assert by_target(outcome) == {
        "a": (Verdict.UNMET,),
        **dict.fromkeys("b" + WAITING, (Verdict.MET,)),
    }
    assert all(run.finished for run in outcome.tables)


def test_cancel_withdraws_waiting_children_and_stops_running_ones(
    root_dir: Path, world: FakeWorld
):
    from booley.harness.measure_children import CANCELLED_REASON

    waiting_names = [f"waiting{number}" for number in range(7)]
    fleet = Fleet(root_dir, world, slots=1)
    scheduler = fleet.scheduler(
        ["exited", "running", *waiting_names], fleet.slot_claim, all_tables=False
    )
    scheduler.step(cancel=False)
    assert fleet.started == ["exited", "running", *waiting_names]  # all nine started
    exited, running = fleet.child("exited"), fleet.child("running")
    waiting = [fleet.child(name) for name in waiting_names]
    assert exited.token is not None and running.token is not None
    # The first child exits between two ticks: its claim goes, the next one is promoted.
    fleet.store.release(exited.token)
    exited.finish()
    assert fleet.store.refresh(running.token).state == job_slots.HOLDING

    assert not scheduler.step(cancel=True)
    outcome = scheduler.outcome()

    assert [fleet.store.state_for_pid(child.pid) for child in waiting] == [None] * 7  # withdrawn
    assert running.interrupted and running.settles == 1
    assert [child.settles for child in waiting] == [1] * 7 and exited.settles == 1
    assert fleet.live() == []
    assert outcome.status is RunStatus.CANCELLED
    verdicts = by_target(outcome)
    assert verdicts["exited"] == (Verdict.MET,)  # it ended before the cancellation
    for name in ("running", *waiting_names):
        assert verdicts[name] == (Verdict.NOT_EVALUATED,)
    finished = per_target(outcome, lambda measured: measured.finished)
    assert finished == {"exited": True, "running": False, **dict.fromkeys(waiting_names, False)}
    assert {r.detail for r in outcome.tables[2].run.results} == {CANCELLED_REASON}


@pytest.mark.parametrize("awaited", [True, False], ids=["awaited", "signalled"])
def test_a_second_interrupt_during_cleanup_still_kills_every_child(
    root_dir: Path, world: FakeWorld, awaited: bool
):
    fleet = Fleet(root_dir, world, slots=3)
    fleet.exits_on_interrupt = False
    scheduler = fleet.scheduler("ab")
    scheduler.step(cancel=False)
    first, second = fleet.child("a"), fleet.child("b")
    # A second Ctrl-C lands while the first child is awaited, or while the children are signalled.
    first.raise_on_first_wait, first.raise_on_interrupt = awaited, not awaited

    with pytest.raises(KeyboardInterrupt):
        scheduler.step(cancel=True) if awaited else scheduler.close()
    assert first.killed and second.killed  # no sibling is skipped
    if awaited:
        scheduler.close()  # the caller's ``finally``
    assert first.settles == 1 and second.settles == 1
    assert fleet.live() == []


def test_close_settles_every_child_even_when_one_settlement_fails(
    root_dir: Path, world: FakeWorld, caplog: pytest.LogCaptureFixture
):
    fleet = Fleet(root_dir, world, slots=3)
    scheduler = fleet.scheduler("abc")
    scheduler.step(cancel=False)

    def fail() -> CheckoutFlowResult:
        raise OSError("record unwritable")

    fleet.child("a").settle = fail  # type: ignore[method-assign]

    scheduler.close()

    assert fleet.child("b").settles == 1 and fleet.child("c").settles == 1
    assert "could not settle" in caplog.text
    assert fleet.live() == []


def test_requeued_children_are_not_refused_and_report_their_final_attempt(
    root_dir: Path, world: FakeWorld
):
    budget = 1000.0
    fleet = Fleet(root_dir, world, slots=1)
    store = fleet.store
    names = list("abcdefghi")

    def first_attempt(store: job_slots.SlotStore, pid: int) -> job_slots.SlotToken:
        claim = job_slots.MemoryClaim(budget_mb=budget, reservation_mb=400)
        return store.submit(job_slots.CLASS_MEMORY, pid=pid, memory=claim)

    scheduler = fleet.scheduler(names, first_attempt)
    scheduler.step(cancel=False)
    assert fleet.started == names  # all nine started; seven of them wait
    first, second = fleet.child("a"), fleet.child("b")
    assert first.token is not None and second.token is not None
    for child in (first, second):
        assert store.refresh(child.token).state == job_slots.HOLDING  # type: ignore[arg-type]

    # Both are killed for memory and claim again, alone: neither is refused behind the queue.
    requeued: dict[str, job_slots.SlotToken] = {}
    for child in (first, second):
        store.release(child.token)  # type: ignore[arg-type]
        claim = job_slots.MemoryClaim(budget_mb=budget, run_alone=True)
        requeued[child.target] = store.submit(
            job_slots.CLASS_MEMORY, pid=child.pid, memory=claim, queue_reason=OOM_REQUEUE_REASON
        )
    scheduler.step(cancel=False)
    assert first.settles == 0 and second.settles == 0  # neither is finished while it waits
    assert store.refresh(requeued["a"]).state == job_slots.QUEUED

    # The waiting children run in queue order; then each final attempt runs alone.
    for name in names[2:]:
        child = fleet.child(name)
        assert store.refresh(child.token).state == job_slots.HOLDING  # type: ignore[arg-type]
        child.finish()
        store.release(child.token)  # type: ignore[arg-type]
    assert store.refresh(requeued["a"]).state == job_slots.HOLDING
    first.finish(result(2, elapsed_s=7.0))  # the verdicts come from the final attempt
    store.release(requeued["a"])
    assert store.refresh(requeued["b"]).state == job_slots.HOLDING
    second.finish(result(3, elapsed_s=9.0))
    assert not scheduler.step(cancel=False)
    outcome = scheduler.outcome()

    assert outcome.status is RunStatus.COMPLETED
    assert by_target(outcome) == dict.fromkeys(names, (Verdict.MET,))
    walls = per_target(outcome, lambda measured: measured.run.wall_time_s)
    assert walls["a"] == 7.0 and walls["b"] == 9.0
    values = [run.run.values for run in outcome.tables]
    assert [v.plain["warnings"] for v in values if v is not None] == [2, 3, *[0] * 7]


def test_a_running_flow_waiting_for_a_work_item_claim_is_not_withdrawn(
    root_dir: Path, world: FakeWorld
):
    """A Simulation Record's work items claim under the Flow's PID: that Flow is running, not waiting."""
    from booley.harness.measure_children import STOPPED_REASON

    fleet = Fleet(root_dir, world, slots=2)
    scheduler = fleet.scheduler("abc", fleet.slot_claim, all_tables=False)
    scheduler.step(cancel=False)
    simulation_record_child = fleet.child("b")
    for name in "ab":  # the two slots are taken: both children hold their admission
        assert fleet.store.refresh(fleet.child(name).token).state == job_slots.HOLDING  # type: ignore[arg-type]
    # Its admission is held; one of its work items waits for a slot of its own.
    item = fleet.slot_claim(fleet.store, simulation_record_child.pid)
    assert fleet.store.refresh(item).state == job_slots.QUEUED
    fleet.child("a").finish(UNMET)
    scheduler.step(cancel=False)

    # The item's claim stands (it is queued, or promoted once a's slot went); never withdrawn.
    assert fleet.store.refresh(item).state in {job_slots.QUEUED, job_slots.HOLDING}
    assert fleet.store.state_for_pid(fleet.child("c").pid) is None  # the waiting Flow was
    simulation_record_child.finish(result(1))
    scheduler.step(cancel=False)
    outcome = scheduler.outcome()
    assert by_target(outcome)["b"] == (Verdict.MET,)
    assert outcome.tables[1].finished
    assert STOPPED_REASON not in {r.detail for r in outcome.tables[1].run.results}


def test_measure_tables_starts_children_cheapest_tier_first_and_reports_in_table_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from booley.harness import measure_children

    started: list[str] = []

    class Instant:
        """A child that has already ended with a result."""

        pid = 4242

        def __init__(self, target: str) -> None:
            self.target = target

        def start(self) -> Instant:
            started.append(self.target)
            return self

        def poll(self) -> bool:
            return True

        def settle(self) -> CheckoutFlowResult:
            return MET

    def prepare(request: object) -> Instant:
        return Instant(request.target)  # type: ignore[attr-defined]

    # The real stub Flow declares one cost tier: only stand-in children span the three tiers.
    monkeypatch.setattr(measure_children, "prepare_checkout_flow", prepare)
    flows = ("synth", "sim", "lint") * 2
    tables = [table(f"t{number}", flow, bounded=False) for number, flow in enumerate(flows)]

    outcome = measure_children.measure_tables(
        tables,
        checkout=tmp_path,
        main_booley_dir=tmp_path,
        report_dir=tmp_path / "reports",
        timeout_s=None,
        all_tables=True,
        cancelled=lambda: False,
    )

    assert started == ["t2", "t5", "t1", "t4", "t0", "t3"]  # cheapest first, stable in a tier
    assert [t.run.identity for t in outcome.tables] == [t.identity for t in tables]


@pytest.mark.parametrize("all_tables", [False, True])
def test_a_child_that_cannot_be_launched_after_another_started_gets_error_verdicts(
    root_dir: Path, world: FakeWorld, all_tables: bool
):
    from booley.harness.measure_children import STOPPED_REASON

    fleet = Fleet(root_dir, world, slots=2)
    scheduler = fleet.scheduler("abc", fleet.slot_claim, all_tables=all_tables)
    fleet.refuse_start("b")

    assert scheduler.step(cancel=False)  # `a` started; `b` failed to launch
    fleet.child("a").finish()
    if all_tables:
        assert scheduler.step(cancel=False)
        assert fleet.started == ["a", "c"]  # the failed table is never started again
        fleet.child("c").finish()
    assert not scheduler.step(cancel=False)
    outcome = scheduler.outcome()
    scheduler.close()

    verdicts = by_target(outcome)
    assert verdicts["a"] == (Verdict.MET,)
    assert verdicts["b"] == (Verdict.ERROR,)
    failed = next(t for t in outcome.tables if t.run.identity.endswith("#b"))
    assert not failed.finished and failed.run.wall_time_s is None and not failed.reports
    assert [r.detail for r in failed.run.results] == [
        "Flow 'lint' could not be started: disk full"
    ]
    if all_tables:
        assert outcome.status is RunStatus.COMPLETED
        assert verdicts["c"] == (Verdict.MET,)
    else:
        assert outcome.status is RunStatus.STOPPED
        assert verdicts["c"] == (Verdict.NOT_EVALUATED,)
        assert {r.detail for r in outcome.tables[2].run.results} == {STOPPED_REASON}
        assert fleet.started == ["a"]


def test_the_first_child_that_cannot_be_launched_raises(root_dir: Path, world: FakeWorld):
    fleet = Fleet(root_dir, world, slots=2)
    scheduler = fleet.scheduler("ab", fleet.slot_claim, all_tables=False)
    fleet.refuse_start("a")
    try:
        with pytest.raises(CheckoutFlowError, match="disk full"):
            scheduler.step(cancel=False)
    finally:
        scheduler.close()
    assert fleet.children["b"].discarded  # nothing was measured: the rest drop their scratch


def test_prepared_children_drop_their_scratch_when_the_slot_store_cannot_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from booley.harness import measure_children

    def broken(*_args: object, **_kwargs: object) -> object:
        raise OSError("slot directory is unusable")

    # No real slot directory makes the store fail to open: only a broken store reaches the cleanup.
    monkeypatch.setattr(measure_children.job_slots, "SlotStore", broken)
    prepared = FakeChild(Fleet(tmp_path, FakeWorld(), slots=1), "a", None)

    with pytest.raises(OSError, match="slot directory"):
        measure_children.run_children(
            [(table("a", bounded=False), prepared)],
            [table("a", bounded=False)],
            main_booley_dir=tmp_path,
            all_tables=False,
            cancelled=lambda: False,
        )
    assert prepared.discarded
