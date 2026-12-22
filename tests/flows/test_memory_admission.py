"""Memory admission of sim, synth, fpga, lint and Custom Flow Jobs (#3701, ADR 0087)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.core.timefmt import utc_now_rfc3339
from booley.flows import memory_admission as admission
from booley.flows.base import TargetSelectionInvocation
from booley.flows.job_estimates import JobRequest
from booley.flows.prepared_invocation import OrdinaryRunInvocation
from booley.flows.sim.flow import PreparedSimulationEndpoint, SimulateFlow
from booley.flows.synth.flow import AsicSynthesizeFlow
from booley.runtime import job_slots, resource_history
from booley.runtime.job_slots import HOLDING, QUEUED, TokenState
from booley.runtime.resource_history import SCHEMA, history_path
from booley.targets.catalog import TargetCatalog
from tests.memory_budget_support import fail_budget, pin_budget
from tests.test_job_slots import FakeWorld, make_store, spawn

BUDGET_MIB = 1200.0


def _record(
    target: str, phase: str, peak_mib: float, *, test_run: str = "", wall_s: float | None = 1.0
) -> dict[str, Any]:
    """A history record with only the fields the estimator reads."""
    return {
        "key": {"target": target, "phase": phase, "flags": [], "test_run": test_run},
        "peak_memory_mb": peak_mib,
        "wall_s": wall_s,
    }


def _synth(*targets: str) -> tuple[JobRequest, ...]:
    return tuple(JobRequest("synth", target) for target in targets)


def _history(*peaks: tuple[str, float]) -> list[dict[str, Any]]:
    return [_record(target, "synth", peak) for target, peak in peaks]


def _plan(requests, records, budget_mib: float | None = BUDGET_MIB, error: str | None = None):
    return admission.plan_memory_claim(requests, records, budget_mib, error)


@pytest.fixture
def slots(tmp_path: Path) -> tuple[FakeWorld, Any]:
    """A simulated process table and the slot store over it."""
    world = FakeWorld()
    return world, make_store(tmp_path / "slots", world)


def _join(store, world: FakeWorld, pid: int, plan, *, role: str = job_slots.ROLE_INTERACTIVE):
    """Start simulated process *pid* and submit the claim of *plan* under *role*."""
    spawn(world, pid)
    return store.submit(job_slots.CLASS_MEMORY, pid=pid, memory=plan.claim, role=role)


def test_job_threads_at_start_skips_only_the_items_own_flow_token(
    slots: tuple[FakeWorld, Any],
) -> None:
    world, store = slots
    records = _history(("a", 40), ("b", 40), ("c", 40))
    own_flow, other_flow, sized = (
        _join(store, world, 101 + index, _plan(_synth(target), records))
        for index, target in enumerate("abc")
    )
    assert all(store.refresh(token).state == HOLDING for token in (own_flow, other_flow, sized))
    job_threads_at_start = admission.job_threads_at_start

    # Every holder counts for another Job: three holders on six cores.
    assert job_threads_at_start(store, 6) == 2
    # An item leaves out its own Flow's token only: two holders remain.
    assert job_threads_at_start(store, 6, own_flow=own_flow) == 3


def test_unknown_job_waits_for_an_empty_budget_runs_alone_and_blocks(
    slots: tuple[FakeWorld, Any],
) -> None:
    world, store = slots
    records = _history(("a", 400))
    holder = _join(store, world, 101, _plan(_synth("a"), records))
    # A phase never recorded in the Project, and an absent request list, cannot be sized.
    unknown = _plan((JobRequest("lint", "a"),), records)
    assert unknown.claim.run_alone and unknown.warning is None
    assert _plan(None, records).claim.run_alone
    assert _plan((), records).claim.run_alone
    waiting = _join(store, world, 102, unknown)
    assert store.refresh(holder).state == HOLDING
    assert store.refresh(waiting) == TokenState(QUEUED, position=0)

    store.release(holder)
    assert store.refresh(waiting).state == HOLDING
    # While it runs alone, even a small Job waits.
    small = _join(store, world, 103, _plan(_synth("a"), records))
    assert store.refresh(small) == TokenState(QUEUED, position=0)
    store.release(waiting)
    assert store.refresh(small).state == HOLDING


def test_a_job_with_wall_clock_history_never_jumps_ahead(tmp_path: Path) -> None:
    # Wall-clock in the later Job's history: its own, or none (borrowed).
    for name, later_wall_s in {"own": 48.0, "borrowed": None}.items():
        world = FakeWorld()
        store = make_store(tmp_path / name, world)
        # Estimates: holder 1,000 MiB, front 500 MiB (blocked), later 100 MiB (fits now).
        records = [
            _record("holder", "synth", 800, wall_s=480.0),
            _record("front", "synth", 400, wall_s=480.0),
            _record("later", "synth", 80, wall_s=later_wall_s),
        ]
        plans = [_plan(_synth(target), records) for target in ("holder", "front", "later")]
        holder, front, later = (
            _join(store, world, 101 + index, plan) for index, plan in enumerate(plans)
        )

        assert store.refresh(holder).state == HOLDING, name
        assert store.refresh(front).state == QUEUED, name
        assert store.refresh(later) == TokenState(QUEUED, position=1), name
        store.release(holder)
        assert store.refresh(later) == TokenState(QUEUED, position=0), name
        assert store.refresh(front).state == HOLDING, name
        assert store.refresh(later).state == HOLDING, name
        assert "wall_s" not in plans[2].claim.to_payload(), name


def test_queued_interactive_job_starts_before_an_earlier_background_job(
    slots: tuple[FakeWorld, Any],
) -> None:
    world, store = slots
    records = [
        _record("holder", "synth", 800, wall_s=480.0),
        _record("big", "synth", 400, wall_s=480.0),
        _record("small", "synth", 80, wall_s=48.0),
    ]
    holder = _join(store, world, 101, _plan(_synth("holder"), records))
    assert store.refresh(holder).state == HOLDING
    background = _join(
        store, world, 102, _plan(_synth("small"), records), role=job_slots.ROLE_BACKGROUND
    )
    interactive = _join(store, world, 103, _plan(_synth("big"), records))

    assert store.refresh(background) == TokenState(QUEUED, position=1)
    assert store.refresh(interactive) == TokenState(QUEUED, position=0)
    assert store.refresh(holder).state == HOLDING  # never displaced
    store.release(holder)
    assert store.refresh(background) == TokenState(QUEUED, position=0)
    assert store.refresh(interactive).state == HOLDING
    assert store.refresh(background).state == HOLDING


_OVER = "Memory estimate 2500 MiB exceeds the Memory Budget of 1000 MiB; this Job ran alone."
_NO_BUDGET = "Memory Budget unavailable (no MemTotal); this Job ran alone."
_UNESTIMATED = (JobRequest("sim", "t", test_runs=("x",)),)
_NOTE = (
    "No memory measurement yet for {}; this Job ran alone, "
    "and later runs are sized from its measurement."
)


# A 2,000 MiB peak is a 2,500 MiB estimate against 1,000 MiB. ``MemoryClaim`` refuses a
# reservation of 0, so a zero peak cannot hold a share. One known and one unknown phase:
# the Job still needs the whole budget. A size-dependent phase never borrows another
# Target's peak (#4536): its Target's first run runs alone and says so.
@pytest.mark.parametrize(
    ("requests", "records", "budget", "error", "warning", "unmeasured"),
    [
        (_synth("big"), _history(("big", 2000)), 1000.0, None, _OVER, None),
        (_synth("a"), _history(("a", 0)), BUDGET_MIB, None, None, None),
        (_UNESTIMATED, [_record("t", "sim_build", 100)], BUDGET_MIB, None, None, None),
        (_synth("a"), _history(("a", 400)), None, "no MemTotal", _NO_BUDGET, None),
        (
            _synth("chip"),
            _history(("block", 400)),
            BUDGET_MIB,
            None,
            _NOTE.format("synth on Target chip"),
            "synth on Target chip",
        ),
        (
            (JobRequest("fpga", "chip"),),
            [_record("block", "fpga_impl", 400)],
            BUDGET_MIB,
            None,
            _NOTE.format("fpga_impl on Target chip"),
            "fpga_impl on Target chip",
        ),
        (
            _synth("big", "chip"),
            _history(("big", 2000)),
            1000.0,
            None,
            f"{_OVER}\n{_NOTE.format('synth on Target chip')}",
            "synth on Target chip",
        ),
    ],
    ids=[
        "larger-than-budget",
        "zero-peak",
        "unestimated-phase",
        "unavailable-budget",
        "unmeasured-synth-target",
        "unmeasured-fpga-target",
        "over-budget-and-unmeasured",
    ],
)
def test_job_without_a_fitting_estimate_runs_alone(
    requests: tuple[JobRequest, ...],
    records: list[dict[str, Any]],
    budget: float | None,
    error: str | None,
    warning: str | None,
    unmeasured: str | None,
) -> None:
    plan = _plan(requests, records, budget, error)

    assert plan.claim.run_alone
    assert plan.warning == warning
    assert plan.claim.unmeasured == unmeasured


def test_job_larger_than_the_budget_holds_the_store_alone(slots: tuple[FakeWorld, Any]) -> None:
    world, store = slots
    plan = _plan(_synth("big"), _history(("big", 2000)), budget_mib=1000.0)

    assert store.refresh(_join(store, world, 101, plan)).state == HOLDING


def _booley_dir(tmp_path: Path) -> Path:
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    return booley_dir


def _write_history(booley_dir: Path, document: object) -> None:
    path = history_path(booley_dir)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(document), encoding="utf-8")


def _measure(booley_dir: Path | None, requests):
    return admission.measure_memory_claim(booley_dir, requests)


def test_measure_reads_the_history_and_the_pinned_budget(
    tmp_path: Path, pin_memory_budget: Callable[[int], None]
) -> None:
    pin_memory_budget(1200)
    booley_dir = _booley_dir(tmp_path)
    _write_history(booley_dir, {"$schema": SCHEMA, "records": _history(("a", 400))})

    plan = _measure(booley_dir, _synth("a"))

    assert (plan.claim.reservation_mb, plan.claim.budget_mb) == (500.0, 1200.0)


def test_doctor_run_unmeasured_notice_omits_future_sizing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin_memory_budget: Callable[[int], None]
) -> None:
    pin_memory_budget(1000)
    booley_dir = _booley_dir(tmp_path)
    _write_history(booley_dir, {"$schema": SCHEMA, "records": _history(("big", 2000))})

    monkeypatch.setenv(resource_history.DOCTOR_RUN_ENV, "1")
    unmeasured = _measure(booley_dir, _synth("chip"))
    assert unmeasured.claim.run_alone
    assert unmeasured.claim.unmeasured == "synth on Target chip"
    doctor_note = "No memory measurement yet for synth on Target chip; this Job ran alone."
    assert unmeasured.warning == doctor_note
    assert _measure(booley_dir, _synth("big", "chip")).warning == f"{_OVER}\n{doctor_note}"
    sizing = admission.MemorySizing(booley_dir)
    sizing.plan_work_item(JobRequest("synth", "chip"), build=True)
    assert sizing.warnings == [doctor_note]

    for value in (None, ""):
        if value is None:
            monkeypatch.delenv(resource_history.DOCTOR_RUN_ENV, raising=False)
        else:
            monkeypatch.setenv(resource_history.DOCTOR_RUN_ENV, value)
        assert _measure(booley_dir, _synth("chip")).warning == _NOTE.format("synth on Target chip")


@pytest.mark.parametrize(
    ("case", "expected_error"),
    [
        pytest.param("foreign-legacy-json", ValueError, id="foreign-legacy-json"),
        pytest.param("corrupt-sqlite", ValueError, id="corrupt-sqlite"),
        pytest.param("unreadable-sqlite", OSError, id="unreadable-sqlite"),
    ],
)
def test_unreadable_history_reads_as_empty_and_the_job_runs_alone(
    tmp_path: Path,
    pin_memory_budget: Callable[[int], None],
    caplog: pytest.LogCaptureFixture,
    case: str,
    expected_error: type[Exception],
) -> None:
    pin_memory_budget(1200)
    booley_dir = _booley_dir(tmp_path)
    db_path = booley_dir / "common" / "runtime" / "jobs" / "slots" / "admission.db"
    if case == "foreign-legacy-json":
        _write_history(booley_dir, {"$schema": "foreign", "records": []})
    else:
        # Seed a valid legacy JSON too: SQLite errors must not silently fall back to it.
        _write_history(booley_dir, {"$schema": SCHEMA, "records": _history(("a", 400))})
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if case == "corrupt-sqlite":
            db_path.write_bytes(b"not sqlite")
        else:
            db_path.mkdir()

    with pytest.raises(expected_error):
        resource_history.load_records(booley_dir)
    assert _measure(booley_dir, _synth("a")).claim.run_alone
    assert "Resource History unreadable; sizing Jobs as unknown" in caplog.text
    # No Booley Directory has no history at all.
    assert _measure(None, _synth("a")).claim.run_alone


def test_unreadable_memory_runs_alone_with_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    fail_budget(monkeypatch)

    plan = _measure(None, _synth("a"))

    assert plan.claim.run_alone
    assert plan.warning == "Memory Budget unavailable (MemTotal unreadable); this Job ran alone."


# --- request producers -------------------------------------------------------------


_PAIR_CORE = """CAPI=2:
name: acme:lib:toy:1.0
targets:
  synth_before: {flow: generic, flow_options: {tool: yosys}}
  synth_after: {flow: generic, flow_options: {tool: yosys}}
"""


def _synth_flow(tmp_path: Path):
    """A synth Flow and its ``synth_after`` Target handle."""
    (tmp_path / "toy.core").write_text(_PAIR_CORE, encoding="utf-8")
    handle = TargetCatalog.build(tmp_path).select("synth_after", for_flow="synth")
    return AsicSynthesizeFlow(), handle


def _selection(handle: Any, *, matches: bool = True) -> Any:
    return SimpleNamespace(handles=(handle,), matches=lambda *_args: matches)


def test_target_selection_invocation_sizes_its_prepared_targets(tmp_path: Path) -> None:
    flow, handle = _synth_flow(tmp_path)
    flow._args = SimpleNamespace(
        work_dir=tmp_path, target="synth_after", baseline=None, frontend=None, synth_mode=None
    )

    def invocation(selection: Any) -> TargetSelectionInvocation:
        # Private seam: the Flow's run step is the callable the invocation wraps.
        return TargetSelectionInvocation(flow, selection, flow._run)

    assert invocation(_selection(handle)).job_requests() == _synth("synth_after")
    # No selection, or one for another request, is not a known footprint.
    assert invocation(None).job_requests() is None
    assert invocation(_selection(handle, matches=False)).job_requests() is None


def test_lint_requests_every_target_it_lints() -> None:
    from booley.flows.job_estimates import HistoryKey, phase_keys
    from booley.flows.lint.flow import LintFlow
    from tests.target_test_support import make_target_handle

    handles = tuple(make_target_handle("/work", name, drivable_by=("lint",)) for name in "ab")

    requests = LintFlow().memory_job_requests(handles)

    assert requests == (JobRequest("lint", "a"), JobRequest("lint", "b"))
    assert phase_keys(requests[0]) == (HistoryKey("a", "lint", (), ""),)


def test_ordinary_run_invocation_is_unknown() -> None:
    assert OrdinaryRunInvocation(lambda: None).job_requests() is None  # type: ignore[arg-type,return-value]


def _sim_flow(**args: Any) -> SimulateFlow:
    flow = SimulateFlow()
    flow._args = SimpleNamespace(coverage=False, trace=False, work_dir=Path(), **args)
    return flow


def test_elab_only_sim_job_runs_no_simulator_process(tmp_path: Path) -> None:
    flow = _sim_flow()
    flow.args.coverage = True  # type: ignore[union-attr]
    handle = SimpleNamespace(selector="top")

    requests = flow.memory_job_requests((handle,))  # type: ignore[arg-type]

    assert requests == (JobRequest("sim", "top", test_runs=(), flags=("coverage",)),)


def _prepared(
    *, selected: tuple[str, ...] = ("top",), baselines: tuple[str, ...] = (), resume: object = None
) -> PreparedSimulationEndpoint:
    handles = tuple(SimpleNamespace(selector=name) for name in (*selected, *baselines))
    return PreparedSimulationEndpoint(handles, resume, selected, {"top": ["smoke"]})  # type: ignore[arg-type]


def _resolve(
    monkeypatch: pytest.MonkeyPatch, flow: SimulateFlow, *, refuse: bool = False
) -> list[str]:
    """Replace Test Run resolution with a recorded stand-in; returns the Targets asked."""
    asked: list[str] = []

    def resolve(target: str, _map: Any) -> tuple[()]:
        if refuse:
            raise ValueError("no such Test")
        asked.append(target)
        return ()

    # Private seam: resolving Test Runs reads a registered test plan from a real
    # Simulation Target; the stand-in fixes what resolution returns.
    monkeypatch.setattr(
        flow, "_registered_test_plan", lambda target, _map: SimpleNamespace(target=target)
    )
    monkeypatch.setattr(flow, "_resolve_test_runs", resolve)
    monkeypatch.setattr(
        "booley.flows.sim.flow.sim_job_request",
        lambda plan, runs, *, flags, pre_sim_commands=False: JobRequest(
            "sim",
            plan.target,
            test_runs=("smoke",),
            flags=flags,
            pre_sim_commands=pre_sim_commands,
        ),
    )
    return asked


@pytest.mark.parametrize(
    ("prepared", "refuse", "expected", "asked"),
    [
        # A baseline on a selected Target re-runs that Target's keys: no extra request.
        pytest.param(
            _prepared(baselines=("top",)),
            False,
            (JobRequest("sim", "top", test_runs=("smoke",)),),
            ["top"],
            id="resolved",
        ),
        # A resume has no Test Runs yet.
        pytest.param(_prepared(resume=object()), False, None, [], id="resume"),
        pytest.param(_prepared(), True, None, [], id="unresolvable"),
    ],
)
def test_simulation_record_is_sized_from_its_resolved_test_runs(
    monkeypatch: pytest.MonkeyPatch,
    prepared: PreparedSimulationEndpoint,
    refuse: bool,
    expected: tuple[JobRequest, ...] | None,
    asked: list[str],
) -> None:
    flow = _sim_flow()
    seen = _resolve(monkeypatch, flow, refuse=refuse)

    assert flow.simulation_record_job_requests(prepared) == expected
    assert seen == asked


def test_work_item_claim_reserves_its_build_only_when_it_builds() -> None:
    """A work item reserves its run; its build too only when it builds inside itself (#3772)."""
    records = [
        _record("top", "sim_prepare", 50),
        _record("top", "sim_build", 400),
        _record("top", "sim_run", 100, test_run="smoke"),
    ]
    request = JobRequest("sim", "top", test_runs=("smoke",))

    def size(request, *, build, records=records, budget=BUDGET_MIB, error=None):
        return admission.plan_work_item_claim(
            request, build=build, records=records, budget_mb=budget, budget_error=error
        )

    settled = size(request, build=False).claim
    building = size(request, build=True).claim
    assert (settled.reservation_mb, settled.run_alone) == (125.0, False)
    assert (building.reservation_mb, building.run_alone) == (500.0, False)
    # An item whose Target does not resolve, or whose run has no estimate, runs alone.
    unknown = size(None, build=False)
    assert (unknown.claim, unknown.warning) == (
        job_slots.MemoryClaim(budget_mb=BUDGET_MIB, run_alone=True),
        None,
    )
    unestimated = size(
        request,
        build=False,
        records=[_record("top", "sim_prepare", 50), _record("top", "sim_build", 400)],
    )
    assert unestimated.claim.run_alone and unestimated.unsized
    # Over the budget it runs alone, with the warning a Job gets; without a budget too.
    huge = [_record("top", "sim_prepare", 50), _record("top", "sim_run", 2000, test_run="smoke")]
    over = size(request, build=False, records=huge)
    assert over.claim.run_alone and not over.unsized
    assert over.warning == (
        "Memory estimate 2500 MiB exceeds the Memory Budget of 1200 MiB; this Job ran alone."
    )
    unavailable = size(request, build=False, budget=None, error="no MemTotal").warning
    assert unavailable == "Memory Budget unavailable (no MemTotal); this Job ran alone."


def test_settled_work_item_reserves_sim_prepare_with_its_run() -> None:
    """A work item reusing a settled build still runs FuseSoC setup, so it reserves it (#3787)."""
    request = JobRequest("sim", "top", test_runs=("smoke",))

    def size(records):
        plan = admission.plan_work_item_claim(
            request, build=False, records=records, budget_mb=BUDGET_MIB, budget_error=None
        )
        return plan.claim

    with_setup = size(
        [
            _record("top", "sim_prepare", 300),
            _record("top", "sim_build", 400),
            _record("top", "sim_run", 100, test_run="smoke"),
        ]
    )
    # The largest of setup (300) and run (100), plus the 25 % margin; the build is not reserved.
    assert (with_setup.reservation_mb, with_setup.run_alone) == (375.0, False)
    # No setup history yet: the unknown-phase rule applies and the item runs alone.
    without_setup = size(
        [_record("top", "sim_build", 400), _record("top", "sim_run", 100, test_run="smoke")]
    )
    assert without_setup.run_alone


def test_work_item_request_resolves_each_target_plan_once(monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _sim_flow()
    flow.begin_invocation()
    plans: list[str] = []

    def plan_of(selector: str) -> Any:
        plans.append(selector)
        if selector == "gone":
            raise ValueError("no such Target")
        return SimpleNamespace(target=selector)

    # Private seam: resolving Test Runs reads a registered test plan from a real
    # Simulation Target; the stand-in fixes what resolution returns.
    monkeypatch.setattr(flow, "_target_test_plan", plan_of)
    monkeypatch.setattr(
        "booley.flows.sim.flow.sim_job_request",
        lambda plan, runs, *, flags: JobRequest(
            "sim", plan.target, test_runs=tuple(run.name for run in runs), flags=flags
        ),
    )
    runs = (SimpleNamespace(name="smoke"),)

    first = flow.work_item_job_request("top", runs, ("trace",))  # type: ignore[arg-type]
    second = flow.work_item_job_request("top", runs, ())  # type: ignore[arg-type]

    assert first == JobRequest("sim", "top", test_runs=("smoke",), flags=("trace",))
    assert second == JobRequest("sim", "top", test_runs=("smoke",))
    assert plans == ["top"]
    # A Target that does not resolve is unknown, not an error: its item runs alone.
    assert flow.work_item_job_request("gone", runs, ()) is None  # type: ignore[arg-type]


def test_job_thread_count_prefers_the_admission_then_the_inherited_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(admission.JOB_THREADS_ENV, raising=False)
    assert admission.job_thread_count() is None

    monkeypatch.setenv(admission.JOB_THREADS_ENV, "3")
    assert admission.job_thread_count() == 3
    with admission.fixed_job_threads(5):
        assert admission.job_thread_count() == 5
    assert admission.job_thread_count() == 3

    # Only Booley writes the variable: a malformed value is a defect, not ignored.
    monkeypatch.setenv(admission.JOB_THREADS_ENV, "many")
    with pytest.raises(ValueError, match="many"):
        admission.job_thread_count()


def test_specialist_claim_reserves_fixed_constant_per_concurrent_call() -> None:
    """Specialists reserve fixed 512 MiB per concurrent call; over/missing budget runs alone (AC2)."""
    single = admission.plan_specialist_claim(1, 2048.0)
    assert single.claim == job_slots.MemoryClaim(budget_mb=2048.0, reservation_mb=512.0)
    assert not hasattr(single.claim, "companion")
    assert single.warning is None and single.phases == () and not single.unsized

    multi = admission.plan_specialist_claim(2, 2048.0)
    assert multi.claim == job_slots.MemoryClaim(budget_mb=2048.0, reservation_mb=1024.0)
    assert multi.warning is None

    over = admission.plan_specialist_claim(2, 1000.0)
    assert over.claim == job_slots.MemoryClaim(budget_mb=1000.0, run_alone=True)
    assert over.warning is not None and "1024 MiB" in over.warning and "1000 MiB" in over.warning
    assert not over.unsized

    missing = admission.plan_specialist_claim(1, None, "no cgroup")
    assert missing.claim == job_slots.MemoryClaim(budget_mb=0.0, run_alone=True)
    assert missing.warning is not None and "no cgroup" in missing.warning
    assert not missing.unsized

    for bad in (0, -1, True):
        with pytest.raises(ValueError, match="concurrent_calls"):
            admission.plan_specialist_claim(bad, 2048.0)

    for budget_mib in (None, 0.0, 1000.0):
        coordinator = admission.plan_coordinator_claim(budget_mib).claim
        assert coordinator == job_slots.MemoryClaim(
            budget_mb=budget_mib or 0.0, reservation_mb=0.0
        )


@pytest.mark.parametrize(
    ("swap_mib", "synth_mib"),
    [pytest.param(4096, 1100.0, id="swap"), pytest.param(0, 1250.0, id="no-swap")],
)
def test_estimate_margin_follows_the_sandbox_swap_allowance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap_mib: int, synth_mib: float
) -> None:
    pin_budget(monkeypatch, 8000, swap_mib=swap_mib)
    booley_dir = _booley_dir(tmp_path)
    records = [*_history(("a", 1000)), _record("", "sim_build", 1000)]
    _write_history(booley_dir, {"$schema": SCHEMA, "records": records})

    assert _measure(booley_dir, _synth("a")).claim.reservation_mb == pytest.approx(synth_mib)
    sized = admission.MemorySizing(booley_dir).plan_work_item(JobRequest("synth", "a"), build=True)
    assert sized.claim.reservation_mb == pytest.approx(synth_mib)
    # Specialists use a fixed per-call reservation, unaffected by swap margin or history.
    specialist_claim = admission.measure_specialist_claim().claim
    assert specialist_claim.reservation_mb == pytest.approx(512.0)


def test_job_threads_leave_zero_mib_coordinator_holders_out(slots: tuple[FakeWorld, Any]) -> None:
    world, store = slots
    records = _history(("a", 40), ("b", 40))
    tokens = [
        _join(store, world, 101 + index, _plan(_synth(target), records))
        for index, target in enumerate("ab")
    ]
    for index in range(2):
        spawn(world, 201 + index)
        claim = admission.plan_coordinator_claim(BUDGET_MIB).claim
        tokens.append(store.submit(job_slots.CLASS_MEMORY, pid=201 + index, memory=claim))
    assert [store.refresh(token).state for token in tokens] == [HOLDING] * 4

    # Two reserving Flow claims and two 0 MiB coordinators over 8 cores: only reserving holders divide them.
    assert admission.job_threads_at_start(store, 8) == 4

    # A reserving Specialist counts uniformly as an ordinary reserving holder.
    spawn(world, 203)
    spec_claim = admission.plan_specialist_claim(1, BUDGET_MIB).claim
    spec_token = store.submit(job_slots.CLASS_MEMORY, pid=203, memory=spec_claim)
    assert store.refresh(spec_token).state == HOLDING
    assert admission.job_threads_at_start(store, 9) == 3

    # A Flow claim that shrinks to 0 MiB keeps the share it was admitted with.
    assert store.shrink_reservation(tokens[0], 0)
    assert not tokens[0].memory.reserves
    assert admission.job_threads_at_start(store, 9) == 3


def test_an_unsized_item_is_planned_again_only_when_the_history_file_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin_budget(monkeypatch, 1200)
    booley_dir = _booley_dir(tmp_path)
    request = JobRequest("synth", "a")
    sizing = admission.MemorySizing(booley_dir)
    db_path = booley_dir / "common" / "runtime" / "jobs" / "slots" / "admission.db"

    def append(target: str, peak: float) -> None:
        resource_history.append_records(
            booley_dir, [{**_record(target, "synth", peak), "finished_at": utc_now_rfc3339()}]
        )

    append("other", 100)
    assert db_path.is_file()

    item = sizing.plan_work_item(request, build=True)
    assert item.claim.run_alone and "No memory measurement yet" in sizing.warnings[0]

    # The same committed revision: nothing is read again.
    assert item.replan(item.claim) is item.claim

    from booley.runtime import admission_db

    # Pin a read snapshot so SQLite keeps the WAL uncheckpointed while the commit lands.
    wal_path = Path(f"{db_path}-wal")
    with admission_db.open_read(db_path) as conn:
        assert admission_db.read_store_meta(conn, db_path) is not None
        before_stat = db_path.stat()
        before_wal = wal_path.stat().st_size if wal_path.exists() else 0
        append("a", 400)
        after_stat = db_path.stat()
        assert (after_stat.st_mtime_ns, after_stat.st_size) == (
            before_stat.st_mtime_ns,
            before_stat.st_size,
        )
        assert wal_path.stat().st_size > before_wal
        assert item.replan(item.claim).reservation_mb == 500.0
        assert sizing.warnings == []
    # A sized claim is final.
    append("a", 800)
    assert item.replan(item.claim).reservation_mb == 500.0


def test_an_unsized_item_over_the_budget_warns_once_the_history_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin_budget(monkeypatch, 1200)
    booley_dir = _booley_dir(tmp_path)
    sizing = admission.MemorySizing(booley_dir)
    item = sizing.plan_work_item(JobRequest("synth", "a"), build=True)
    resource_history.append_records(
        booley_dir, [{**_record("a", "synth", 2000), "finished_at": utc_now_rfc3339()}]
    )

    assert item.replan(item.claim).run_alone
    assert len(sizing.warnings) == 1
    assert "No memory measurement yet" not in sizing.warnings[0]


def test_read_sandbox_limit_and_next_reservation_cover_fallback_and_held_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime.resource_history import HistoryKey
    from tests.memory_budget_support import fail_budget

    fail_budget(monkeypatch)
    assert admission.read_sandbox_limit_and_margin() == (None, 0, admission.ESTIMATE_MARGIN)

    big_key = HistoryKey("top", "sim_build", (), "")
    small_key = HistoryKey("top", "sim_run", (), "smoke")
    records = [_record("top", "sim_build", 800), _record("top", "sim_run", 100, test_run="smoke")]
    with admission.held_claim(None, keys=(big_key, small_key)):
        assert admission.next_reservation_mb(records, 1.25, (small_key,)) == 1000.0
    assert admission.next_reservation_mb([], 1.25, ()) is None

    # Split-phase synthesis uses held JobRequest split phases, not the larger overall "synth" bound.
    split_records = [
        {**_record("soc", "yosys", 600), "oom_lower_bound_mb": 900.0},
        {**_record("soc", "synth", 1000), "oom_lower_bound_mb": 1500.0},
    ]
    split_request = JobRequest("synth", "soc", split_phases=("yosys",))
    with admission.held_claim(None, requests=(split_request,)):
        assert (
            admission.next_reservation_mb(
                split_records,
                1.25,
                (HistoryKey("soc", "synth", (), ""), HistoryKey("soc", "yosys", (), "")),
            )
            == 900.0
        )

    # plan_work_item populates keys respecting build=True vs build=False.
    pin_budget(monkeypatch, 4096)
    sizing = admission.MemorySizing(_booley_dir(tmp_path))
    sim_request = JobRequest("sim", "top", test_runs=("smoke",))
    with_build = sizing.plan_work_item(sim_request, build=True)
    without_build = sizing.plan_work_item(sim_request, build=False)
    assert with_build.keys is not None and big_key in with_build.keys
    assert without_build.keys is not None and big_key not in without_build.keys
    with admission.held_claim(None, keys=with_build.keys):
        assert admission.next_reservation_mb(records, 1.25, (small_key,)) == 1000.0
    with admission.held_claim(None, keys=without_build.keys):
        assert admission.next_reservation_mb(records, 1.25, (small_key,)) == 125.0
