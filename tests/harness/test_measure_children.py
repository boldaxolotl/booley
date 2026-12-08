"""The scheduler of a measurement's child Flows (#3952), against a real slot store.

The children are scripted fakes: no process runs. Their admission claims are real entries in
a :class:`~booley.runtime.job_slots.SlotStore` whose process checks are faked, so the start order
and the withdrawal of a waiting claim are the store's own behavior.
The real child processes are covered in ``test_measure_children_flows.py``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from booley.flows.metric_declarations import Better, FlowMetricValues
from booley.flows.sim.custom_metrics import CustomSimMetric
from booley.harness.checkout_flow import (
    CheckoutFlowError,
    CheckoutFlowRequest,
    CheckoutFlowResult,
    CheckoutFlowStatus,
)
from booley.measurement.metrics_file import Bound, TableRules, TrackedMetric
from booley.measurement.run_document import RunStatus, Verdict
from booley.measurement.verdicts import measure_exit_code
from booley.runtime import job_slots
from booley.runtime.endpoint_execution import OOM_REQUEUE_REASON
from tests.conftest import require_symlinks
from tests.test_job_slots import FakeWorld, make_store, spawn

if TYPE_CHECKING:
    from booley.harness.measure_children import (
        ChildPlan,
        ChildrenOutcome,
        ChildScheduler,
        TableMeasurement,
    )

# The scheduler module is imported inside the helper or test that uses it, so its absence fails
# that test, not collection.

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


def sim_table(target: str = "a") -> TableRules:
    bounds = (
        Bound("tests_failed_max", "tests_failed", "max", 0, None, None, None),
        Bound("smoke.cycle_count_max", "cycle_count", "max", 50, "smoke", "smoke@1", None),
    )
    tracked = (TrackedMetric("smoke.ipc", "ipc", "smoke", "smoke@1"),)
    custom = (CustomSimMetric("ipc", Better.HIGHER),)
    return TableRules(target, f"core#{target}", "sim", bounds, tracked, custom_metrics=custom)


def coverage_table(target: str = "a") -> TableRules:
    bound = Bound("line_coverage_min", "line_coverage", "min", 40, None, None, None)
    return TableRules(target, f"core#{target}", "coverage", (bound,), ())


LINE_VALUES = FlowMetricValues(plain={"line_coverage": 50.0}, per_clock={})
SIM_VALUES = FlowMetricValues(
    plain={"tests_failed": 0, "tests_total": 2},
    per_clock={},
    per_test={"cycle_count": {"smoke@1": 40}, "ipc": {"smoke@1": 1.2}},
)


def shared_result(
    coverage: FlowMetricValues | str | None,
    sim: FlowMetricValues | str | None,
    *,
    excerpt: str | None = None,
) -> CheckoutFlowResult:
    """A settled coverage run: each view's values, why it has none (a str), or no record."""

    def view(entry: FlowMetricValues | str | None):
        values = {"t": entry} if isinstance(entry, FlowMetricValues) else {}
        return values, {"t": entry} if isinstance(entry, str) else {}

    metrics, unavailable = view(coverage)
    sim_metrics, sim_unavailable = view(sim)
    if isinstance(coverage, str):
        excerpt = f"t: {coverage}"
    return replace(
        result(None),
        metrics=metrics,
        unavailable=unavailable,
        sim_metrics=sim_metrics,
        sim_unavailable=sim_unavailable,
        excerpt=excerpt,
    )


def by_table(outcome: ChildrenOutcome) -> dict[tuple[str, str], TableMeasurement]:
    return {(t.run.identity.split("#")[1], t.run.flow): t for t in outcome.tables}


MET, UNMET, ERRORED = result(0), result(BOUND + 4), result(None)
SIM_MET = shared_result(SIM_VALUES, None)
SIM_UNMET = shared_result(replace(SIM_VALUES, plain={"tests_failed": 1, "tests_total": 2}), None)
COV_MET = shared_result(LINE_VALUES, None)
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
        if not self.ended and self.token is not None and self.fleet.store.token_absent(self.token):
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

    def scheduler(
        self, names: Sequence[str | ChildPlan], claim: Claim | None = None, **options: object
    ):
        """A scheduler of one child per entry, a name standing for one bounded lint table.

        ``all_tables`` defaults on.
        """
        from booley.harness.measure_children import ChildPlan, ChildScheduler

        planned: list[tuple[ChildPlan, FakeChild]] = []
        for entry in names:
            plan = ChildPlan(table(entry)) if isinstance(entry, str) else entry
            child = FakeChild(self, plan.rules.target, claim)
            self.children[plan.rules.target] = child
            planned.append((plan, child))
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


def test_measure_children_persists_baseline_only_on_completed_implementation_tables(
    world: FakeWorld, root_dir: Path
) -> None:
    from booley.flows.fpga import implementation_report as fpga_impl_report
    from booley.flows.synth import implementation_report as synth_impl_report
    from booley.flows.synth.mode import SynthMode
    from booley.harness.measure_children import ChildPlan
    from tests.flows.test_implementation_report import _sample_fpga_metrics, _sample_synth_metrics

    synth_payload = synth_impl_report.synth_baseline_payload(
        _sample_synth_metrics(SynthMode.PHYSICAL)
    )
    fpga_payload = fpga_impl_report.fpga_baseline_payload(_sample_fpga_metrics())

    def impl_table(name: str, flow: str, metric: str) -> ChildPlan:
        bound = Bound(f"{metric}_max", metric, "max", 10, None, None, None)
        return ChildPlan(TableRules(name, f"core#{name}", flow, (bound,), ()))

    fleet = Fleet(root_dir, world, slots=6)
    plans = [
        impl_table("s_ok", "synth", "area_kge"),
        impl_table("f_unmet", "fpga", "lut_count"),
        impl_table("s_fail", "synth", "area_kge"),
        impl_table("s_err", "synth", "area_kge"),
        ChildPlan(table("l_ok", "lint")),
        impl_table("f_skip", "fpga", "lut_count"),
    ]
    scheduler = fleet.scheduler(plans, all_tables=True)
    fleet.refuse_start("f_skip")
    assert scheduler.step(cancel=False)

    def settled(
        target: str, plain: dict[str, float | int] | None, baseline: dict[str, object] | None
    ) -> CheckoutFlowResult:
        metrics = {} if plain is None else {target: FlowMetricValues(plain=plain, per_clock={})}
        baselines = {} if baseline is None else {target: baseline}
        return replace(
            result(None),
            status=CheckoutFlowStatus.PASSED if plain is not None else CheckoutFlowStatus.FAILED,
            exit_code=0 if plain is not None else 1,
            metrics=metrics,
            implementation_baselines=baselines,
        )

    fleet.child("s_ok").finish(settled("s_ok", {"area_kge": 5.0}, synth_payload))
    fleet.child("f_unmet").finish(settled("f_unmet", {"lut_count": 25}, fpga_payload))
    fleet.child("s_fail").finish(settled("s_fail", None, synth_payload))
    fleet.child("s_err").finish(settled("s_err", {}, synth_payload))
    fleet.child("l_ok").finish(MET)
    while scheduler.step(cancel=False):
        pass
    outcome = scheduler.outcome()
    scheduler.close()
    tables = by_table(outcome)

    assert tables[("s_ok", "synth")].run.implementation_baseline == synth_payload
    assert tables[("f_unmet", "fpga")].run.implementation_baseline == fpga_payload
    assert tables[("s_fail", "synth")].run.implementation_baseline is None
    assert tables[("s_err", "synth")].run.implementation_baseline is None
    assert tables[("l_ok", "lint")].run.implementation_baseline is None
    assert tables[("f_skip", "fpga")].run.implementation_baseline is None


def by_target(outcome: ChildrenOutcome) -> dict[str, object]:
    return per_target(outcome, lambda measured: tuple(r.verdict for r in measured.run.results))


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
    from booley.runtime import admission_db

    fleet, scheduler = failing_script(root_dir, world, all_tables=False)
    assert (root_dir / admission_db.DB_FILENAME).is_file()
    assert list(root_dir.rglob("*.json")) == []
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


class Instant:
    """A child that has already ended with a result."""

    pid = 4_194_305  # above every Linux PID: no live process has it

    def start(self) -> Instant:
        return self

    def discard(self) -> None:
        pass

    def poll(self) -> bool:
        return True

    def settle(self) -> CheckoutFlowResult:
        return MET


SIM_A, COVERAGE_A = table("a", "sim", bounded=False), table("a", "coverage", bounded=False)
TIERS = [
    table(f"t{number}", flow, bounded=False)
    for number, flow in enumerate(("synth", "sim", "lint") * 2)
]


def _prepare_with_stub(
    monkeypatch: pytest.MonkeyPatch, factory: Callable[[CheckoutFlowRequest], object]
) -> None:
    from booley.harness import measure_children

    # Stand-in children let callers span all three cost tiers (the real stub Flow declares one)
    # and drive scheduling/settlement deterministically with FakeChild without spawning processes.
    monkeypatch.setattr(measure_children, "prepare_checkout_flow", factory)


def _fleet_scheduler(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    world: FakeWorld,
    tables: Sequence[TableRules],
    *,
    booley_toml: str = "",
    all_tables: bool = True,
    progress: Callable[[int, int, tuple[str, ...]], None] | None = None,
) -> tuple[Fleet, ChildScheduler]:
    from booley.harness import measure_children

    checkout, booley_dir = tmp_path / "checkout", tmp_path / "checkout" / ".booley"
    booley_dir.mkdir(parents=True, exist_ok=True)
    (booley_dir / "booley.toml").write_bytes(booley_toml.encode("utf-8"))
    fleet = Fleet(tmp_path / "slots", world, slots=8)

    def prepare(request: CheckoutFlowRequest) -> FakeChild:
        child = FakeChild(fleet, request.target, fleet.slot_claim)
        fleet.children[request.target] = child
        return child

    _prepare_with_stub(monkeypatch, prepare)
    planned = measure_children.prepare_children(
        tables,
        checkout=checkout,
        main_booley_dir=booley_dir,
        report_dir=tmp_path / "r",
        timeout_s=None,
    )
    return fleet, measure_children.ChildScheduler(
        planned, fleet.store, all_tables=all_tables, progress=progress
    )


@pytest.mark.parametrize(
    ("tables", "children", "marks"),
    [
        pytest.param(
            TIERS,
            [
                ("t2", "lint", False, {}),
                ("t5", "lint", False, {}),
                ("t1", "sim", False, {}),
                ("t4", "sim", False, {}),
                ("t0", "synth", False, {}),
                ("t3", "synth", False, {}),
            ],
            [None] * 6,
            id="tiers",
        ),
        pytest.param(
            [SIM_A, COVERAGE_A, table("b", "lint", bounded=False)],
            [("b", "lint", False, {}), ("a", "sim", True, {})],
            ["coverage", None, None],
            id="shared",
        ),
        pytest.param([SIM_A], [("a", "sim", False, {})], [None], id="sim-only"),
        pytest.param([COVERAGE_A], [("a", "sim", True, {})], [None], id="coverage-only"),
        pytest.param(
            [replace(SIM_A, settings={"seed": 1}), COVERAGE_A],
            [("a", "sim", False, {"seed": 1}), ("a", "sim", True, {})],
            [None, None],
            id="settings-differ",
        ),
        pytest.param(
            [SIM_A, table("b", "coverage", bounded=False)],
            [("a", "sim", False, {}), ("b", "sim", True, {})],
            [None, None],
            id="other-target",
        ),
    ],
)
def test_measure_tables_plans_one_child_per_table_except_a_targets_sim_and_coverage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tables: list[TableRules],
    children: list[tuple[str, str, bool, dict[str, int]]],
    marks: list[str | None],
):
    from booley.harness import measure_children

    requests: list[tuple[str, str, bool, dict[str, int]]] = []

    def prepare(request: CheckoutFlowRequest) -> Instant:
        requests.append((request.target, request.flow, request.coverage, dict(request.settings)))
        return Instant()

    _prepare_with_stub(monkeypatch, prepare)

    outcome = measure_children.measure_tables(
        tables,
        checkout=tmp_path,
        main_booley_dir=tmp_path,
        report_dir=tmp_path / "reports",
        timeout_s=None,
        all_tables=True,
        cancelled=lambda: False,
    )

    assert requests == children
    assert [(t.run.identity, t.run.flow) for t in outcome.tables] == [
        (t.identity, t.flow) for t in tables
    ]
    assert [t.run.evaluated_from for t in outcome.tables] == marks


@pytest.mark.parametrize("collector_error", [False, True], ids=["complete", "collector-error"])
def test_the_sim_table_is_evaluated_from_the_shared_coverage_runs_verdicts(
    root_dir: Path, world: FakeWorld, collector_error: bool
):
    from booley.harness.measure_children import ChildPlan

    reason = "the coverage collection did not complete: no native coverage database"
    fleet = Fleet(root_dir, world, slots=1)
    scheduler = fleet.scheduler([ChildPlan(coverage_table(), sim_table())], all_tables=False)
    scheduler.step(cancel=False)
    coverage_view = reason if collector_error else LINE_VALUES
    fleet.child("a").finish(shared_result(coverage_view, SIM_VALUES))
    assert not scheduler.step(cancel=False)
    runs = by_table(scheduler.outcome())
    sim, coverage = runs["a", "sim"], runs["a", "coverage"]

    assert [(r.value, r.verdict) for r in sim.run.results] == [
        (0, Verdict.MET),
        (40, Verdict.MET),
        (1.2, Verdict.TRACKED),
    ]
    assert sim.run.values == SIM_VALUES
    assert (sim.run.evaluated_from, coverage.run.evaluated_from) == ("coverage", None)
    assert (sim.run.wall_time_s, sim.reports) == (1.5, (Path("report.json"),))
    assert (coverage.run.wall_time_s, coverage.reports) == (1.5, (Path("report.json"),))
    expected = (Verdict.ERROR, f"t: {reason}") if collector_error else (Verdict.MET, None)
    assert [(r.verdict, r.detail) for r in coverage.run.results] == [expected]
    verdicts = [r.verdict for t in (sim, coverage) for r in t.run.results]
    assert measure_exit_code(verdicts) == (2 if collector_error else 0)


NO_VERDICT = "Test Runs ended in infrastructure error, with no verdict: smoke@1 (no license)"
REFUSAL = "Coverage Preflight: Coverage requires an exact non-empty registered test suite"


@pytest.mark.parametrize("how", ["no-verdict", "no-record", "launch-failure", "cancelled"])
def test_a_shared_run_that_measured_nothing_fails_both_tables_alike(
    root_dir: Path, world: FakeWorld, how: str
):
    from booley.harness.measure_children import CANCELLED_REASON, ChildPlan

    fleet = Fleet(root_dir, world, slots=2)
    scheduler = fleet.scheduler(["first", ChildPlan(coverage_table(), sim_table())])
    if how == "launch-failure":
        fleet.refuse_start("a")
    scheduler.step(cancel=False)
    fleet.child("first").finish()
    if how == "no-verdict":
        fleet.child("a").finish(shared_result(NO_VERDICT, NO_VERDICT))
    elif how == "no-record":
        fleet.child("a").finish(shared_result(None, None, excerpt=REFUSAL))
    assert not scheduler.step(cancel=how == "cancelled")
    runs = by_table(scheduler.outcome())
    sim, coverage = runs["a", "sim"], runs["a", "coverage"]

    expected = {
        "no-verdict": (Verdict.ERROR, f"t: {NO_VERDICT}"),
        "no-record": (Verdict.ERROR, REFUSAL),
        "launch-failure": (Verdict.ERROR, "Flow 'lint' could not be started: disk full"),
        "cancelled": (Verdict.NOT_EVALUATED, CANCELLED_REASON),
    }[how]
    for measured in (sim, coverage):
        assert {(r.verdict, r.detail) for r in measured.run.results} == {expected}
    ended = how in ("no-verdict", "no-record")
    assert (sim.finished, coverage.finished) == (ended, ended)
    assert sim.run.evaluated_from == ("coverage" if ended else None)
    assert coverage.run.evaluated_from is None
    assert (sim.run.wall_time_s, sim.reports) == (coverage.run.wall_time_s, coverage.reports)
    if how == "launch-failure":
        assert (sim.run.wall_time_s, sim.reports) == (None, ())


def test_an_unmet_sim_bound_from_a_shared_run_withdraws_the_waiting_children(
    root_dir: Path, world: FakeWorld
):
    from booley.harness.measure_children import STOPPED_REASON, ChildPlan

    fleet = Fleet(root_dir, world, slots=1)
    plans = [ChildPlan(coverage_table(name), sim_table(name)) for name in "ab"]
    scheduler = fleet.scheduler(plans, fleet.slot_claim, all_tables=False)
    scheduler.step(cancel=False)
    running, waiting = fleet.child("a"), fleet.child("b")
    assert running.token is not None
    assert fleet.store.refresh(running.token).state == job_slots.HOLDING
    failing = replace(SIM_VALUES, plain={"tests_failed": 1, "tests_total": 2})
    running.finish(shared_result(LINE_VALUES, failing))
    assert scheduler.step(cancel=False)
    assert fleet.store.state_for_pid(waiting.pid) is None  # its claim is withdrawn
    waiting.finish(ERRORED)
    assert not scheduler.step(cancel=False)
    outcome = scheduler.outcome()
    runs = by_table(outcome)

    assert outcome.status is RunStatus.STOPPED
    assert [r.verdict for r in runs["a", "sim"].run.results] == [
        Verdict.UNMET,
        Verdict.MET,
        Verdict.TRACKED,
    ]
    assert [r.verdict for r in runs["a", "coverage"].run.results] == [Verdict.MET]
    for flow in ("sim", "coverage"):
        assert {(r.verdict, r.detail) for r in runs["b", flow].run.results} == {
            (Verdict.NOT_EVALUATED, STOPPED_REASON)
        }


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
    from booley.harness.measure_children import ChildPlan

    prepared = FakeChild(Fleet(tmp_path, FakeWorld(), slots=1), "a", None)

    with pytest.raises(OSError, match="slot directory"):
        measure_children.run_children(
            [(ChildPlan(table("a", bounded=False)), prepared)],
            [table("a", bounded=False)],
            main_booley_dir=tmp_path,
            all_tables=False,
            cancelled=lambda: False,
        )
    assert prepared.discarded


@pytest.mark.parametrize("deny_symlinks", [False, True], ids=["absolute", "symlink-fallback"])
def test_literal_run_cwd_serializes_sim_and_coverage_while_other_flows_run_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: FakeWorld, deny_symlinks: bool
) -> None:
    reported: list[tuple[int, int, tuple[str, ...]]] = []
    tables = [
        table("l", "lint"),
        sim_table("a"),
        coverage_table("b"),
        sim_table("c"),
        table("s", "synth", bounded=False),
    ]
    booley_toml = (
        "" if deny_symlinks else f"[flows.sim]\nrun_cwd = {json.dumps(str(tmp_path / 'shared'))}\n"
    )
    with monkeypatch.context() as mp:
        if deny_symlinks:
            mp.setattr(
                Path, "symlink_to", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("no"))
            )
        fleet, scheduler = _fleet_scheduler(
            tmp_path,
            mp,
            world,
            tables,
            booley_toml=booley_toml,
            all_tables=True,
            progress=lambda *report: reported.append(report),
        )
    assert scheduler.step(cancel=False) and fleet.started == ["l", "a", "s"]
    assert scheduler.step(cancel=False) and reported[-1] == (0, 5, ("l.lint", "a.sim", "s.synth"))
    fleet.child("l").finish(MET)
    fleet.child("s").finish(MET)
    fleet.child("a").finish(SIM_UNMET)
    assert scheduler.step(cancel=False) and fleet.started == ["l", "a", "s", "c"]
    fleet.child("c").finish(SIM_MET)
    assert scheduler.step(cancel=False) and fleet.started == ["l", "a", "s", "c", "b"]
    fleet.child("b").finish(COV_MET)
    assert not scheduler.step(cancel=False)
    outcome = scheduler.outcome()
    scheduler.close()
    assert outcome.status is RunStatus.COMPLETED


def test_run_cwd_isolation_keeps_sim_concurrent_except_absolute_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: FakeWorld
) -> None:
    require_symlinks(tmp_path)
    abs_cwd, tables = json.dumps(str(tmp_path / "shared")), [sim_table("a"), coverage_table("b")]
    for name, toml in (
        ("view-unset", ""),
        ("view-rel", '[flows.sim]\nrun_cwd = "tests/work"\n'),
        ("templated", '[flows.sim]\nrun_cwd = "runs/{attempt}"\n'),
        ("invalid-template", '[flows.sim]\nrun_cwd = "runs/{unknown}"\n'),
    ):
        fleet, scheduler = _fleet_scheduler(
            tmp_path / name, monkeypatch, world, tables, booley_toml=toml
        )
        assert scheduler.step(cancel=False) and fleet.started == ["a", "b"], name
        scheduler.close()
    for name, toml, deny_symlinks in (
        ("view-abs", f"[flows.sim]\nrun_cwd = {abs_cwd}\n", False),
        ("symlink-fallback", "", True),
    ):
        with monkeypatch.context() as mp:
            if deny_symlinks:
                mp.setattr(
                    Path,
                    "symlink_to",
                    lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("no")),
                )
            fleet, scheduler = _fleet_scheduler(
                tmp_path / name, mp, world, tables, booley_toml=toml
            )
        assert scheduler.step(cancel=False) and fleet.started == ["a"], name
        fleet.child("a").finish(SIM_MET)
        assert scheduler.step(cancel=False) and fleet.started == ["a", "b"], name
        scheduler.close()


@pytest.mark.parametrize("kind", ["unmet", "error"])
def test_failing_verdict_stops_held_contending_children_and_discards_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: FakeWorld, kind: str
) -> None:
    from booley.harness.measure_children import STOPPED_REASON

    tables = [table("l", "lint"), sim_table("a"), coverage_table("b")]
    shared_toml = f"[flows.sim]\nrun_cwd = {json.dumps(str(tmp_path / 'shared'))}\n"
    fleet, scheduler = _fleet_scheduler(
        tmp_path, monkeypatch, world, tables, booley_toml=shared_toml, all_tables=False
    )
    assert scheduler.step(cancel=False) and fleet.started == ["l", "a"]
    held = fleet.children["b"]
    assert not held.started and not held.discarded
    if kind == "unmet":
        fleet.child("l").finish(MET)
        fleet.child("a").finish(SIM_UNMET)
        assert not scheduler.step(cancel=False)
    else:
        for name in ("l", "a"):
            token = fleet.child(name).token
            assert token is not None and fleet.store.refresh(token).state == job_slots.HOLDING
        fleet.child("l").finish(ERRORED)
        assert scheduler.step(cancel=False) and not held.started and held.discarded
        fleet.child("a").finish(SIM_MET)
        assert not scheduler.step(cancel=False)
    outcome = scheduler.outcome()
    scheduler.close()
    cov = by_table(outcome)[("b", "coverage")]
    assert not held.started and held.discarded and outcome.status is RunStatus.STOPPED
    assert [(r.verdict, r.detail) for r in cov.run.results] == [
        (Verdict.NOT_EVALUATED, STOPPED_REASON)
    ]
    assert not cov.finished and cov.run.wall_time_s is None and cov.reports == ()


def test_cancel_prevents_held_contending_children_from_starting_and_discards_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: FakeWorld
) -> None:
    from booley.harness.measure_children import CANCELLED_REASON

    tables = [sim_table("a"), coverage_table("b")]
    shared_toml = f"[flows.sim]\nrun_cwd = {json.dumps(str(tmp_path / 'shared'))}\n"
    fleet, scheduler = _fleet_scheduler(
        tmp_path, monkeypatch, world, tables, booley_toml=shared_toml, all_tables=False
    )
    assert scheduler.step(cancel=False) and fleet.started == ["a"]
    first, held = fleet.child("a"), fleet.children["b"]
    assert first.token is not None and fleet.store.refresh(first.token).state == job_slots.HOLDING
    assert not held.started and not held.discarded
    assert not scheduler.step(cancel=True)
    outcome = scheduler.outcome()
    scheduler.close()
    runs = by_table(outcome)
    assert not held.started and held.discarded and first.interrupted and first.settles == 1
    assert outcome.status is RunStatus.CANCELLED
    for key in (("a", "sim"), ("b", "coverage")):
        assert {(r.verdict, r.detail) for r in runs[key].run.results} == {
            (Verdict.NOT_EVALUATED, CANCELLED_REASON)
        }
        assert not runs[key].finished
    assert (
        runs[("b", "coverage")].run.wall_time_s is None and runs[("b", "coverage")].reports == ()
    )
