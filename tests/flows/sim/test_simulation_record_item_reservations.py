"""Each Simulation Record work item holds its own Memory Reservation (#3772, ADR 0087).

The Flow keeps one reservation for its
shared builds, then drops to zero and each later item takes a claim of its own
(#3773: one lane per core, the claims decide how many run at once).
The Simulation Record, slot store and Flow claim are real and the simulators are fake.
The slot clock is fake too; the lane step machine's scenarios also control process
liveness, waits and thread order, with its actors as the foreign Jobs.
"""

from __future__ import annotations

import contextvars
import functools
import inspect
import json
import os
import threading
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.core.timefmt import utc_now_rfc3339
from booley.flows import endpoint_admission, memory_admission
from booley.flows.endpoint_admission import AdmissionContext, AdmissionGate
from booley.flows.endpoint_session import _attach_memory_warning
from booley.flows.job_estimates import JobRequest
from booley.flows.memory_admission import MemorySizing, job_thread_count, measure_memory_claim
from booley.flows.sim import build_session
from booley.flows.sim.build_session import SimulationBuildLeaseTimeoutError
from booley.flows.sim.execution.record_executor import SimulationRecordExecutor
from booley.flows.sim.record import capacity, coordinator
from booley.flows.sim.record.bundle_store import SimulatorBundleStore
from booley.flows.sim.record.capacity import SimulationRecordCapacity
from booley.flows.sim.record.checkpoint import SimulationCheckpointWriter
from booley.flows.sim.record.codec import canonical_json_bytes
from booley.flows.sim.record.coordinator import (
    NewSimulationRecordRunRequest,
    SimulationRecord,
    SimulationRecordPolicy,
)
from booley.flows.sim.record.flow_claim import WorkItemRequest
from booley.flows.sim.record.model import SimulationRecordManifest, create_simulation_record_plan
from booley.flows.sim.record.planning import finalize_manifest
from booley.flows.sim.record.scheduler import ScheduledAttempt
from booley.flows.sim.record.test_run_report import simulation_record_test_run_rows
from booley.flows.synth.flow import AsicSynthesizeFlow
from booley.runtime import job_slots, resource_history
from booley.runtime.endpoint_execution import EndpointOutcome, job_attempt, note_job_oom_kill
from booley.runtime.execution_records import execution_paths
from booley.runtime.job_slots import (
    CLASS_MEMORY,
    ROLE_INTERACTIVE,
    ClaimAbortedError,
    ClaimLostError,
    MemoryClaim,
)
from booley.runtime.resource_history import SCHEMA
from booley.runtime.supervised_execution import current_supervised_execution
from tests.flows.sim.simulation_record_test_support import (
    _PARALLEL_SYNC_TIMEOUT_S,
    _failed_shared_outcome,
    _manifest_for,
    _parallel_environment,
    _ParallelExecution,
    _ParallelGroup,
    _scheduled_attempt,
    announced_attempts,
    committed_results,
    publish_record,
    recorded_manifest,
    recovery_of,
)
from tests.flows.test_endpoint_admission import _selection_prepared
from tests.job_slot_steps import (
    DRAIN_STEP_CAP,
    Actor,
    FakeProcessWorld,
    StepEvent,
    Worker,
    stepped_file_lock_wait,
    stepped_turn,
    thread_name,
)
from tests.memory_budget_support import pin_budget
from tests.test_job_slot_lane_step_machine import (
    _PARENT_EXECUTION,
    LaneStepMachine,
    ScheduledRun,
    _no_inherited_execution,  # noqa: F401 -- an autouse fixture of the lane step machine
    _stepped_record_lock,  # noqa: F401 -- an autouse fixture of the lane step machine
    _waits,
    build_machine,  # noqa: F401 -- a fixture
)

NAMES = ("alpha", "beta", "gamma")
BUDGET_MIB = 1000.0
# History peaks (MiB); the estimator adds 25 %. The build is the largest phase.
PREPARE_PEAK = 50.0  # FuseSoC setup (#3787): every item runs it, so every item reserves it
BUILD_PEAK = 400.0
RUN_PEAKS = {"alpha": 100.0, "beta": 200.0, "gamma": 160.0}
FLOW_REQUESTS = (JobRequest("sim", "sim", test_runs=NAMES),)


def _record(
    target: str,
    phase: str,
    peak: float,
    *,
    test_run: str = "",
    flags=(),
    wall_s: float | None = 1.0,
) -> dict:
    return {
        "key": {"target": target, "phase": phase, "flags": list(flags), "test_run": test_run},
        "peak_memory_mb": peak,
        "wall_s": wall_s,
    }


def _history(*targets: str) -> list[dict]:
    """The history of a Simulation Record whose Targets are *targets*."""
    return [
        record
        for target in targets
        for record in (
            _record(target, "sim_prepare", PREPARE_PEAK),
            _record(target, "sim_build", BUILD_PEAK),
            *(_record(target, "sim_run", peak, test_run=name) for name, peak in RUN_PEAKS.items()),
        )
    ]


def _sizer(selector: str, runs: Sequence[object], flags: tuple[str, ...]) -> JobRequest:
    """The Flow's ``work_item_job_request``, without a Target plan to read."""
    return JobRequest("sim", selector, test_runs=tuple(run.name for run in runs), flags=flags)  # type: ignore[attr-defined]


def _inject_oom_kill(command: str) -> None:
    """Note an OOM kill of *command* in the current attempt, with the revision's own arguments.

    The kill is named by its command where ``note_job_oom_kill`` takes one.
    """
    if "command" in inspect.signature(note_job_oom_kill).parameters:
        note_job_oom_kill(command)
    else:
        note_job_oom_kill()


def _flow_attempt() -> AbstractContextManager[Any]:
    """The Flow's own attempt, opened with the revision's own arguments.

    An attempt that stops its commands after a kill is asked for where ``job_attempt`` offers it.
    """
    if "stop_on_oom" in inspect.signature(job_attempt).parameters:
        return job_attempt(stop_on_oom=True)
    return job_attempt()


class _ObservedGroup(_ParallelGroup):
    """A fake simulator group that reports to its scenario while an item runs."""

    def planning_disclosure(self):
        return getattr(self.state, "disclosures", {}).get(self.names[0], {})

    def compile(self):
        if getattr(self.state, "kill_build", False):
            # The OOM killer took the compiler of the item that builds: the build fails.
            self.state.kill_build = False
            _inject_oom_kill("make (sim_build, Target sim)")
            return SimpleNamespace(passed=False)
        return super().compile()

    def finish_build_failure(self):
        return _failed_shared_outcome()

    def launch_bundle(self, bundle_root: Path, evidence_root: Path, run_cwd: Path):
        with self.state.running():
            killed = self.state.observe(self.names[0])
            outcome = super().launch_bundle(bundle_root, evidence_root, run_cwd)
            if not killed:
                return outcome
            # The OOM killer took the simulator: the adapter reports a crash.
            (test,) = outcome.tests
            crashed = replace(test, verdict="fail", passed=False, crashed=True)
            return replace(outcome, passed=False, verdict="fail", tests=(crashed,))


class _ObservedExecution(_ParallelExecution):
    @contextmanager
    def ordinary_group(self, _handle, names, _test_runs=None):
        yield _ObservedGroup(self.state, names)


@dataclass
class _Scenario:
    """One Flow admission with its slot store, and what each item saw while it ran."""

    tmp_path: Path
    project: Path
    state: SimpleNamespace
    admission: AdmissionContext
    store: job_slots.SlotStore
    seen: dict[str, dict[str, list[object]]] = field(default_factory=dict)
    # Every attempt the executor announced to the checkpoint.
    attempts: list[Mapping[str, Any]] = field(default_factory=list)
    hooks: dict[str, Callable[[], None]] = field(default_factory=dict)
    # Per item: does its own child execution hold a Memory Reservation while it runs?
    holds_own: dict[str, bool] = field(default_factory=dict)
    # Item name -> how many of its next launches the OOM killer takes; each launch's own
    # claim (``(run_alone, killed)``) and whether it was killed, in launch order.
    kills: dict[str, int] = field(default_factory=dict)
    launches: dict[str, list[tuple[bool, bool]]] = field(default_factory=dict)
    # Per item: the Job thread count it saw while it ran (``None`` when it has none).
    threads: dict[str, int | None] = field(default_factory=dict)
    # Per item: the Memory Reservation its commands saw held (``None`` when it ran alone).
    held_mb: dict[str, float | None] = field(default_factory=dict)
    # Items running now, the most at once, and the Simulation Record lane threads that ran items.
    active: int = 0
    peak: int = 0
    lanes: set[str] = field(default_factory=set)
    _gate: threading.Lock = field(default_factory=threading.Lock)
    # Step-machine scenarios: each idle item's thread and scope, the items that closed with a
    # cancelled scope, the record's outcomes and each lane execution's own token.
    idle: dict[str, tuple[Worker, Any]] = field(default_factory=dict)
    cancelled: list[str] = field(default_factory=list)
    outcomes: list[Any] = field(default_factory=list)
    # Lane threads ``pause_admitted`` held before they counted threads, in admission order.
    admitted: list[Worker] = field(default_factory=list)
    pause_admitted: bool = False
    flow_attempt: Any = None

    @property
    def flow_token(self) -> job_slots.SlotToken:
        assert isinstance(self.admission.outer_token, job_slots.SlotToken)
        return self.admission.outer_token

    def observe(self, name: str) -> bool:
        """Record who holds memory while item *name* runs (the Flow apart from the items).

        Returns whether the OOM killer takes this launch's simulator.
        """
        holders = self.store.observe(CLASS_MEMORY)[0]
        flow = [_held(token) for token in holders if token.lease_id == self.flow_token.lease_id]
        items = [_held(token) for token in holders if token.lease_id != self.flow_token.lease_id]
        self.seen[name] = {"flow": flow, "items": items}
        scope = current_supervised_execution()
        own_id = None if scope is None else scope.execution_id
        self.holds_own[name] = own_id is not None and any(
            token.execution_id == own_id for token in holders
        )
        self.threads[name] = job_thread_count()
        self.held_mb[name] = memory_admission.held_reservation_mb()
        if name in self.hooks:
            self.hooks[name]()
        own = [token for token in holders if token.execution_id == own_id and own_id is not None]
        killed = self.kills.get(name, 0) > 0
        with self._gate:
            self.launches.setdefault(name, []).append(
                (bool(own and own[0].memory is not None and own[0].memory.run_alone), killed)
            )
            if killed:
                self.kills[name] -= 1
        if killed:
            _inject_oom_kill("verilator (sim_run, Target sim)")
        return killed

    @contextmanager
    def running(self) -> Iterator[None]:
        """Count one item as running on the calling lane thread."""
        with self._gate:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.lanes.add(threading.current_thread().name)
        try:
            yield
        finally:
            with self._gate:
                self.active -= 1

    def record(self) -> SimulatorBundleStore:
        return SimulatorBundleStore(self.tmp_path / "reports" / "000001" / "targets/sim/record")

    def request(
        self, manifest: SimulationRecordManifest, number: int = 1
    ) -> NewSimulationRecordRunRequest:
        invocation = self.tmp_path / "reports" / f"{number:06d}"
        invocation.mkdir(parents=True, exist_ok=True)
        return NewSimulationRecordRunRequest(
            create_simulation_record_plan(manifest),
            self.project,
            invocation.parent,
            SimulationRecordPolicy(),
            invocation,
            self.admission,
        )

    def simulation_record(
        self, work_item_request: WorkItemRequest | None = _sizer
    ) -> SimulationRecord:
        executor = SimulationRecordExecutor(
            invoke=lambda *_args, **_kwargs: None,  # type: ignore[arg-type]
            execution_factory=lambda _options: _ObservedExecution(self.state),  # type: ignore[arg-type,return-value]
        )
        return SimulationRecord(executor, work_item_request=work_item_request)


# ``_scenario``'s keyword options -> a scenario over the test's lane step machine.
_Stepped = Callable[..., AbstractContextManager[_Scenario]]


def _own_lanes(scenario: _Scenario) -> list[bool]:
    """Per item in manifest order: did it run as a lane of its own (child execution)?"""
    attempts = sorted(scenario.attempts, key=lambda a: (a["work_item_id"], a["attempt_ordinal"]))
    return [attempt["child_execution_id"] is not None for attempt in attempts]


def _held(token: job_slots.SlotToken) -> object:
    """What a holder reserves: MiB, or ``"alone"``."""
    assert token.memory is not None
    return "alone" if token.memory.run_alone else token.memory.reservation_mb


@contextmanager
def _scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    flow_requests: Sequence[JobRequest] | None = FLOW_REQUESTS,
    history: Sequence[dict] = (),
    cores: int = 1,
    machine: LaneStepMachine | None = None,
) -> Iterator[_Scenario]:
    """The Flow of a Simulation Record, admitted under a 1,000 MiB Memory Budget on *cores* cores.

    With a *machine*, its Simulation Record process R is the Flow, over the stepped slots.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    project, state = _parallel_environment(tmp_path)
    booley_dir = project / ".booley"
    pin_budget(monkeypatch, 1000)
    # The container's cores, as the CPU budget reads them (affinity bounded by the cgroup quota).
    # Private seam: AdmissionGate.enter calls available_cpu_count with defaults, so no public
    # argument sets the core count.
    monkeypatch.setattr("booley.runtime.cpu_budget._affinity_cpu_count", lambda: cores)
    monkeypatch.setattr("booley.runtime.cpu_budget._cgroup_cpu_count", lambda _read_text: None)
    path = booley_dir / "common" / "runtime" / "resources" / "history.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"$schema": SCHEMA, "records": list(history)}), encoding="utf-8")
    monkeypatch.setattr(
        "booley.flows.sim.execution.record_executor.TargetCatalog.build",
        lambda _root: SimpleNamespace(
            select=lambda *_args, **_kwargs: state.handle,
            # A synthesis Job plans its tools from the Target's flow options.
            inspect=lambda _handle: SimpleNamespace(flow_options={}),
        ),
    )
    # Private seam: the fake simulators stand in for the Pre-Sim hook runner, which has no public
    # injection point on the executor.
    monkeypatch.setattr(
        "booley.flows.sim.execution.record_executor.run_pre_sim_commands",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setenv("BOOLEY_RUNTIME_EXECUTION_ID", "a" * 32)
    monkeypatch.delenv("BOOLEY_SLOTS_DIR", raising=False)
    monkeypatch.delenv(job_slots.INHERITED_SLOT_ENV, raising=False)
    monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    prepared = (
        None
        if flow_requests is None
        else SimpleNamespace(invocation=SimpleNamespace(job_requests=lambda: tuple(flow_requests)))
    )
    if machine is not None:
        admission = _machine_admission(machine, monkeypatch, booley_dir, flow_requests)
        scenario = _Scenario(tmp_path, project, state, admission, machine.record.store)
        scenario.attempts = announced_attempts(monkeypatch)
        state.observe, state.running = scenario.observe, scenario.running
        _pause_admitted_lanes(monkeypatch, scenario, machine)
        yield scenario
        return
    # A lease clock that never moves: no lease expires.
    clocked = functools.partial(job_slots.SlotStore, now=FakeProcessWorld().now)
    monkeypatch.setattr(job_slots, "SlotStore", clocked)  # boundary: the slot stores' clock
    store = job_slots.SlotStore(job_slots.slots_dir(booley_dir))
    with AdmissionGate(AsicSynthesizeFlow(), prepared).enter() as admission:  # type: ignore[arg-type]
        scenario = _Scenario(tmp_path, project, state, admission, store)
        scenario.attempts = announced_attempts(monkeypatch)
        state.observe = scenario.observe
        state.running = scenario.running
        yield scenario


def _machine_admission(
    machine: LaneStepMachine,
    monkeypatch: pytest.MonkeyPatch,
    booley_dir: Path,
    flow_requests: Sequence[JobRequest] | None,
) -> AdmissionContext:
    """R admitted as the Flow: ``AdmissionGate`` would name this process's real PID."""
    store = machine.record.store
    assert machine.record.flow_token is not None
    store.release(machine.record.flow_token)
    token = store.acquire(
        CLASS_MEMORY,
        pid=machine.record.pid,
        execution_id=_PARENT_EXECUTION,
        memory=measure_memory_claim(booley_dir, flow_requests).claim,
    )
    # Private: the builder AdmissionGate names a lost Flow slot with.
    cause = endpoint_admission._admission_cancellation_cause(store, token)
    stepped = functools.partial(
        coordinator.BoundedSimulationRecordScheduler,
        clock=machine.world.now,
        event=lambda: StepEvent(machine.scheduler),
        take_turn=stepped_turn(machine.scheduler),
    )
    monkeypatch.setattr(  # boundary: the lane scheduler's clock and waits
        coordinator, "BoundedSimulationRecordScheduler", stepped
    )
    monkeypatch.setattr(  # boundary: the Simulation slot's file-lock wait
        build_session, "wait_for_file_lock", stepped_file_lock_wait
    )
    # I7 knows R's machine lanes only; this record's lanes keep theirs in the project.
    machine.scheduler.checks.remove(machine._check_execution_entries)
    return AdmissionContext(
        "managed",
        store,
        token,
        ROLE_INTERACTIVE,
        _PARENT_EXECUTION,
        None,
        # The unstepped scope watchers must not scan the stepped slots between steps.
        lambda: machine.scheduler.owns_caller() and cause() is not None,
        cause,
        memory_sizing=MemorySizing(booley_dir),
    )


def _pause_admitted_lanes(
    monkeypatch: pytest.MonkeyPatch, scenario: _Scenario, machine: LaneStepMachine
) -> None:
    """For ``pause_admitted``, hold each lane before it counts threads: no public entry point
    stops there.
    """
    acquire = scenario.store.acquire

    def remember(*args: Any, **kwargs: Any) -> job_slots.SlotToken:
        token = acquire(*args, **kwargs)
        if scenario.pause_admitted:
            scenario.admitted.append(machine.scheduler.current_worker())
            machine.scheduler.await_command()
        return token

    monkeypatch.setattr(scenario.store, "acquire", remember)


def _step(machine: LaneStepMachine, until: Callable[[], bool]) -> None:
    """Grant runnable threads before waiting ones, which take turns, until *until*."""
    turns: Counter[Worker] = Counter()
    for _ in range(DRAIN_STEP_CAP):
        if until():
            return
        parked = machine.scheduler.parked()
        if not parked:
            break
        worker = min(parked, key=lambda w: (_waits(w), turns[w], thread_name(w)))
        turns[worker] += _waits(worker)
        machine.scheduler.grant(worker)
    raise AssertionError("the schedule did not get there")


def _step_past_waits(machine: LaneStepMachine) -> None:
    """Step until every waiting thread has tried again at least twice."""
    seen: set[tuple[Worker, int]] = set()

    def tried() -> bool:
        parked = machine.scheduler.parked()
        seen.update((w, w.steps) for w in parked if _waits(w))
        return all(sum(worker is w for worker, _ in seen) > 2 for w in parked)

    _step(machine, tried)


def _start_record(
    machine: LaneStepMachine,
    scenario: _Scenario,
    manifests: Sequence[SimulationRecordManifest],
    record: SimulationRecord | None = None,
) -> ScheduledRun:
    """R publishes and runs a Simulation Record of each manifest, under the Flow's attempt."""
    record = record or scenario.simulation_record()
    requests = [scenario.request(manifest, number) for number, manifest in enumerate(manifests, 1)]
    run = ScheduledRun(scenario.record())

    def work() -> None:
        try:
            for request in requests:
                record.publish_new(request)
            with _flow_attempt() as scenario.flow_attempt:
                scenario.outcomes.extend(record.run(request) for request in requests)
        except Exception as exc:  # noqa: BLE001 -- the scenario judges it
            run.error = exc

    run.worker = machine.scheduler.start(machine.record, "record", work)
    return run


def _finish(machine: LaneStepMachine, run: ScheduledRun) -> None:
    assert run.worker is not None
    worker = run.worker
    _step(machine, lambda: worker.state == "done")


def _idle_until_closed(
    machine: LaneStepMachine, scenario: _Scenario, name: str
) -> Callable[[], None]:
    """A hook that holds item *name* until the scenario closes it."""

    def hook() -> None:
        scope = current_supervised_execution()
        assert scope is not None
        scenario.idle[name] = (machine.scheduler.current_worker(), scope)
        machine.scheduler.await_command()
        if scope.cancelled():
            scenario.cancelled.append(name)

    return hook


def _close(machine: LaneStepMachine, scenario: _Scenario, *names: str) -> None:
    for name in names:
        machine.scheduler.command(scenario.idle[name][0], "close")


def _foreign_job(machine: LaneStepMachine, actor: Actor, claim: MemoryClaim) -> None:
    """A Job of another process queues for *claim* and holds it until released."""

    def acquire() -> None:
        actor.store.acquire(
            CLASS_MEMORY,
            pid=actor.pid,
            memory=claim,
            poll_interval=0.01,
            on_submitted=actor.tokens.append,
        )

    machine.scheduler.start(actor, "acquire", acquire)


def _release(machine: LaneStepMachine, actor: Actor) -> Worker:
    return machine.start_operation(actor, "release", ROLE_INTERACTIVE, 0)


def _holds(actor: Actor) -> bool:
    return bool(actor.tokens) and actor.tokens[0].is_holder


def _waiting(scenario: _Scenario) -> int:
    return len(scenario.store.observe(CLASS_MEMORY)[1])


def _alone() -> MemoryClaim:
    return MemoryClaim(budget_mb=BUDGET_MIB, run_alone=True)


@pytest.fixture
def machine(build_machine: Callable[[], LaneStepMachine]) -> LaneStepMachine:  # noqa: F811
    return build_machine()


@pytest.fixture
def stepped(machine: LaneStepMachine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Stepped:
    return functools.partial(_scenario, tmp_path, monkeypatch, machine=machine)


@pytest.mark.parametrize(
    ("history", "alpha", "beta", "gamma", "warned"),
    [
        pytest.param(_history("sim"), [125.0], [250.0], [200.0], False, id="shared-build"),
        # Without a measured FuseSoC setup the unknown-phase rule applies to every item (#3787).
        pytest.param(
            [record for record in _history("sim") if record["key"]["phase"] != "sim_prepare"],
            ["alone"],
            ["alone"],
            ["alone"],
            False,
            id="no-sim-prepare-history",
        ),
        pytest.param(
            [*_history("sim"), _record("sim", "sim_run", 900.0, test_run="beta")],
            [125.0],
            ["alone"],
            [200.0],
            True,
            id="over-budget-item",
        ),
    ],
)
def test_items_after_the_shared_build_hold_their_own_reservations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    history: list[dict],
    alpha: list[object],
    beta: list[object],
    gamma: list[object],
    warned: bool,
) -> None:
    with _scenario(tmp_path, monkeypatch, history=history) as scenario:
        outcome = scenario.simulation_record().run(scenario.request(_manifest_for(NAMES)))
        (still_held,) = scenario.store.observe(CLASS_MEMORY)[0]
        assert _held(still_held) == 0
        assert scenario.store.observe(CLASS_MEMORY)[1] == []
        result = EndpointOutcome(report_text="RESULT: PASS")
        # Private seam: the over-budget warning is composed inside the endpoint session, which
        # this test does not run.
        _attach_memory_warning(result, scenario.admission)

    assert outcome.complete is True
    # The first item builds under the Flow. Once its build is ready the Flow drops its
    # reservation and the item takes its own run estimate (no build); the others hold theirs, or run alone
    # when the history cannot size them.
    assert scenario.seen["alpha"] == {"flow": [0], "items": alpha}
    assert scenario.seen["beta"] == {"flow": [0], "items": beta}
    assert scenario.seen["gamma"] == {"flow": [0], "items": gamma}
    # Each item's commands see its own claim, never the Flow's (0 MiB by then).
    expected_held = [None if item == ["alone"] else item[0] for item in (alpha, beta, gamma)]
    assert [scenario.held_mb[name] for name in NAMES] == expected_held
    # Every item ran as a lane of its own: the first one prepared its lane before its build.
    assert _own_lanes(scenario) == [True, True, True]
    warning = "Memory estimate 1125 MiB exceeds the Memory Budget of 1000 MiB; this Job ran alone."
    if warned:
        assert result.detail["memory_admission_warning"] == warning
        assert result.report_text.splitlines() == ["RESULT: PASS", warning]
    else:
        assert "memory_admission_warning" not in result.detail


def test_a_job_queued_behind_an_item_names_its_run_flow_target_and_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holders list names the item's run, Flow, own Target and test, not a pid (#4487).

    The Job names two Targets, the Simulation Record one: the item shows its own. The Flow
    holds nothing by then, so it is not listed.
    """
    monkeypatch.setenv("BOOLEY_RUN_ID", "run-4487")
    requests = (*FLOW_REQUESTS, JobRequest("sim", "other", test_runs=NAMES))
    said: list[str] = []
    with _scenario(
        tmp_path, monkeypatch, history=_history("sim", "other"), flow_requests=requests
    ) as scenario:

        def queue_behind_beta() -> None:
            waiter = scenario.store.submit(
                CLASS_MEMORY,
                pid=os.getpid(),
                memory=MemoryClaim(budget_mb=BUDGET_MIB, reservation_mb=900.0),
            )
            try:
                wait = scenario.store.memory_wait(os.getpid())
                assert wait is not None
                said.append(wait.describe())
            finally:
                scenario.store.release(waiter)

        scenario.hooks["beta"] = queue_behind_beta
        outcome = scenario.simulation_record().run(scenario.request(_manifest_for(NAMES)))

    assert outcome.complete is True
    assert said == [
        "needs 900 MiB; 750 MiB free of the 1,000 MiB Memory Budget; "
        "largest holders: run-4487 (synth, sim, beta) 250 MiB"
    ]


def test_resumed_simulation_record_items_take_their_own_claims_after_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resume has no Flow estimate (run-alone); its frozen manifest says what it traces."""
    history = [
        *_history("sim"),
        *(
            _record("sim", "sim_run", peak, test_run=name, flags=("trace",))
            for name, peak in {"alpha": 300.0, "beta": 400.0, "gamma": 360.0}.items()
        ),
    ]
    document = json.loads(canonical_json_bytes(_manifest_for(NAMES).document))
    document.pop("fingerprints")
    document["workload"]["trace"] = True
    manifest = finalize_manifest(document)
    with _scenario(tmp_path, monkeypatch, flow_requests=None, history=history) as scenario:
        store = scenario.record()
        publish_record(store.root, manifest, tmp_path)
        SimulationCheckpointWriter.open(
            store.root.parent, manifest, checkout_root=scenario.project
        ).publish_initial()
        invocation = scenario.tmp_path / "reports" / "000001"
        outcome = scenario.simulation_record().run(
            NewSimulationRecordRunRequest(
                create_simulation_record_plan(manifest),
                scenario.project,
                invocation.parent,
                SimulationRecordPolicy(),
                record_directory=store.root,
                invocation_directory=invocation,
                admission=scenario.admission,
            )
        )

    assert outcome.complete is True
    # The Flow was run-alone until the build settled; the traced run keys are larger.
    assert scenario.seen == {
        "alpha": {"flow": [0], "items": [375.0]},
        "beta": {"flow": [0], "items": [500.0]},
        "gamma": {"flow": [0], "items": [450.0]},
    }


def _disclosures() -> dict[str, dict]:
    return {
        name: {
            "planner": f"fake-{name}",
            "scratch_inputs": [],
            "generated_files": [],
            "tool_provenance": {"kind": "fake", "version": "1", "contract_version": "1"},
            "cleanup": {"removed": True},
        }
        for name in NAMES
    }


@pytest.mark.parametrize("case", ["alone", "sized", "several"])
def test_stepped_record_completes_beside_a_queued_foreign_job(
    machine: LaneStepMachine, stepped: _Stepped, case: str
) -> None:
    """A foreign run-alone Job queued ahead of the items runs mid-run; the items wait for it."""
    options: dict = {"alone": {"flow_requests": None, "history": ()}}.get(
        case, {"history": _history("sim")}
    )
    manifests = [_manifest_for(NAMES)]
    if case == "several":  # a second Simulation Record, in its own store, with a build of its own
        manifests.append(manifests[0])
    actor = machine.actors[0]
    with stepped(**options) as scenario:
        scenario.state.disclosures = _disclosures()
        _foreign_job(machine, actor, _alone())
        _step(machine, lambda: _waiting(scenario) == 1)
        run = _start_record(machine, scenario, manifests)
        _step(machine, lambda: _holds(actor) and _waiting(scenario) == 1)
        started_after = list(scenario.state.completion_order)
        _release(machine, actor)
        _finish(machine, run)
        assert scenario.store.observe(CLASS_MEMORY)[1] == []

    assert run.error is None
    assert [outcome.complete for outcome in scenario.outcomes] == [True] * len(manifests)
    ran = scenario.state.completion_order
    assert len(ran) == 3 * len(manifests)
    assert len(started_after) < len(ran), case


def _coverage_manifest() -> SimulationRecordManifest:
    """One coverage aggregate item: it builds inside itself and owes no shared build."""
    from tests.flows.sim.simulation_record_test_support import _maximum_hook_selection_manifest

    return _maximum_hook_selection_manifest(("alpha",))[0]


def _flow_claim(scenario: _Scenario):
    """A ``FlowClaim`` over the Flow's admission."""
    from booley.flows.sim.record.flow_claim import FlowClaim

    assert scenario.admission.memory_sizing is not None
    return FlowClaim(scenario.admission, scenario.admission.memory_sizing, _sizer)


@pytest.mark.parametrize("case", ["coverage-record", "shared-build", "two-builds"])
def test_stepped_later_job_starts_once_the_flow_drops_its_reservation(
    machine: LaneStepMachine, stepped: _Stepped, tmp_path: Path, case: str
) -> None:
    """The Flow keeps its reservation until the last shared build settles.

    A Job queued behind it starts then, in submission order: before the item's own claim.
    """
    manifest = {
        "coverage-record": _coverage_manifest,
        "shared-build": lambda: _manifest_for(NAMES),
        "two-builds": lambda: _manifest_for(NAMES),
    }[case]()
    items = [
        dict(item) for item in manifest.document["work_items"][: 2 if case == "two-builds" else 1]
    ]
    if case == "two-builds":
        items[1]["build_variant_id"] = "variant:" + "1" * 64
    record_store = SimulatorBundleStore(tmp_path / "record-store")
    publish_record(record_store.root, manifest, tmp_path)
    later = machine.actors[0]
    seen: list[tuple[str, object]] = []
    holders: list[object] = []
    with stepped(flow_requests=None) as scenario:
        flow_claim = _flow_claim(scenario)
        flow_claim.expect(record_store.root, items)
        lanes = SimulationRecordCapacity(
            scenario.admission,
            manifest,
            scenario.project / ".booley",
            lambda item: flow_claim.item_claim(record_store.root, manifest, item),
        )
        _foreign_job(machine, later, MemoryClaim(budget_mb=BUDGET_MIB, reservation_mb=100.0))
        _step(machine, lambda: _waiting(scenario) == 1)

        def execute(attempt: ScheduledAttempt, _child_id: str | None) -> None:
            if attempt.build_settled is not None:
                # What the coordinator does when the shared build is ready.
                flow_claim.settle(record_store.root, attempt.item)
                attempt.build_settled()
            tokens = scenario.store.observe(CLASS_MEMORY)[0]
            flow = next(t for t in tokens if t.lease_id == scenario.flow_token.lease_id)
            seen.append(("queued" if later.tokens else "ran", _held(flow)))
            holders[:] = [_held(token) for token in tokens]

        pool = coordinator.BoundedSimulationRecordScheduler(
            lanes, allocate=lambda item: _scheduled_attempt(record_store, item), execute=execute
        )
        run = ScheduledRun(record_store)
        run.worker = machine.scheduler.start(machine.record, "schedule", lambda: pool.run(items))
        _step(machine, lambda: _holds(later))
        _release(machine, later)
        _finish(machine, run)

    first = [("queued", "alone")] if case == "two-builds" else []
    assert seen == [*first, ("ran", 0.0)]
    # The last item ran alone: the Flow reserves nothing and no other claim holds memory.
    assert set(holders) == {0.0, "alone"} and len(holders) == 2


def test_an_item_claim_fails_the_record_when_the_flow_cannot_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _coverage_manifest()
    with _scenario(tmp_path, monkeypatch, flow_requests=None) as scenario:
        claim = _flow_claim(scenario)
        claim.expect(tmp_path, manifest.document["work_items"])
        scenario.store.release(scenario.flow_token)
        with pytest.raises(capacity.SimulationRecordCapacityError, match="could not drop"):
            claim.item_claim(tmp_path, manifest, manifest.document["work_items"][0])


def test_flow_claim_waits_only_for_the_running_simulation_records_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _manifest_for(NAMES)
    items = manifest.document["work_items"]
    other = tmp_path / "other-store"
    with _scenario(tmp_path, monkeypatch, history=_history("sim")) as scenario:
        claim = _flow_claim(scenario)
        # Two Simulation Records published, each owing its shared build.
        claim.expect(tmp_path, items)
        claim.expect(other, items)
        assert not claim.release(tmp_path)
        claim.settle(tmp_path, items[0])
        # The later Simulation Record's build does not keep the Flow's reservation.
        assert claim.release(tmp_path)
        assert _held(scenario.store.observe(CLASS_MEMORY)[0][0]) == 0
        assert claim.release(other)  # idempotent, once dropped
        # Its building item reserves the build nobody settled (the Flow is zero now).
        building = claim.item_claim(other, manifest, items[0])
        assert building is not None and building.claim.reservation_mb == 500.0
        # A drop the store refuses (the Flow's lease is gone) leaves items under the Flow.
        scenario.store.release(scenario.flow_token)
        assert not _flow_claim(scenario).release(tmp_path)


def _with_pre_sim_commands(manifest: SimulationRecordManifest, item: dict) -> tuple[object, dict]:
    document = json.loads(canonical_json_bytes(manifest.document))
    document["workload"]["source_recipe"]["pre_sim_commands"] = ["make prepare"]
    return SimpleNamespace(document=document), item


def _as_coverage_test_run(manifest: SimulationRecordManifest, item: dict) -> tuple[object, dict]:
    return manifest, {**item, "kind": "coverage_test_run"}


def _under_coverage_and_trace(
    manifest: SimulationRecordManifest, item: dict
) -> tuple[object, dict]:
    traced = json.loads(canonical_json_bytes(manifest.document))
    traced.pop("fingerprints")
    traced["workload"].update(coverage=True, trace=True)
    return finalize_manifest(traced), item


@pytest.mark.parametrize(
    ("variant", "reservation", "run_alone"),
    [
        pytest.param(_as_coverage_test_run, 500.0, False, id="coverage-test-run-builds"),
        # No history under the coverage and trace flags: the item runs alone.
        pytest.param(_under_coverage_and_trace, None, True, id="no-history-runs-alone"),
    ],
)
def test_item_reserves_its_build_when_the_shared_build_does_not_cover_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: Callable[[SimulationRecordManifest, dict], tuple[object, dict]],
    reservation: float | None,
    run_alone: bool,
) -> None:
    manifest = _manifest_for(NAMES)
    (item, *_) = manifest.document["work_items"]
    with _scenario(tmp_path, monkeypatch, history=_history("sim")) as scenario:
        claim = _flow_claim(scenario)
        claim.settle(tmp_path, item)  # the shared build is settled, but this variant builds again
        plain = claim.item_claim(tmp_path, manifest, item)
        varied_manifest, varied_item = variant(manifest, item)
        varied = claim.item_claim(tmp_path, varied_manifest, varied_item)  # type: ignore[arg-type]

    assert plain is not None and plain.claim.reservation_mb == 125.0
    assert varied is not None and varied.claim.run_alone is run_alone
    if reservation is not None:
        assert varied.claim.reservation_mb == reservation


@pytest.mark.parametrize(
    ("pre_sim_peak", "reservation"),
    [
        # Unmeasured Pre-Sim Commands reserve the Target's build estimate.
        pytest.param(None, 500.0, id="unmeasured"),
        pytest.param(240.0, 300.0, id="pre-sim-larger"),
        pytest.param(80.0, 125.0, id="run-larger"),
    ],
)
def test_item_with_pre_sim_commands_reserves_their_estimate_not_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pre_sim_peak: float | None, reservation: float
) -> None:
    sized: list[tuple[JobRequest, bool]] = []
    original = MemorySizing.plan_work_item

    def spy(self: MemorySizing, request: JobRequest | None, *, build: bool) -> Any:
        assert request is not None
        sized.append((request, build))
        return original(self, request, build=build)

    monkeypatch.setattr(MemorySizing, "plan_work_item", spy)
    manifest = _manifest_for(NAMES)
    (item, *_) = manifest.document["work_items"]
    history = _history("sim")
    if pre_sim_peak is not None:
        history.append(_record("sim", "sim_pre_run", pre_sim_peak))
    with _scenario(tmp_path, monkeypatch, history=history) as scenario:
        claim = _flow_claim(scenario)
        claim.settle(tmp_path, item)  # the shared build is settled
        with_hook_manifest, with_hook_item = _with_pre_sim_commands(manifest, item)
        claimed = claim.item_claim(tmp_path, with_hook_manifest, with_hook_item)  # type: ignore[arg-type]

    assert claimed is not None and not claimed.claim.run_alone
    assert claimed.claim.reservation_mb == reservation
    # The settled build is not the item's; its Pre-Sim Commands are.
    ((request, build),) = sized
    assert request.pre_sim_commands and not build


# --- One lane per core, items admitted by their own claims (#3773) ---

CORES = 4


def _names(count: int) -> tuple[str, ...]:
    return tuple(f"t{number:02d}" for number in range(count))


def _sized_history(names: Sequence[str], run_peak: float) -> list[dict]:
    """A history where every run of *names* peaks at *run_peak* MiB (the estimate adds 25 %)."""
    return [
        _record("sim", "sim_prepare", PREPARE_PEAK),
        _record("sim", "sim_build", BUILD_PEAK),
        *(_record("sim", "sim_run", run_peak, test_run=name) for name in names),
    ]


def _flow_requests(names: Sequence[str]) -> tuple[JobRequest, ...]:
    return (JobRequest("sim", "sim", test_runs=tuple(names)),)


def _sized(names: Sequence[str], run_peak: float, cores: int) -> dict[str, Any]:
    """The ``_scenario`` options of a Simulation Record of *names*, each run peaking at *run_peak*."""
    return {
        "flow_requests": _flow_requests(names),
        "history": _sized_history(names, run_peak),
        "cores": cores,
    }


def _simulation_record_lanes(scenario: _Scenario) -> set[str]:
    return {name for name in scenario.lanes if name.startswith("booley-record-")}


def test_stepped_items_after_the_first_measurement_run_together(
    machine: LaneStepMachine, stepped: _Stepped
) -> None:
    """With no history, the claim waiting behind the first item is sized once it is measured."""
    with stepped(flow_requests=FLOW_REQUESTS, cores=3) as scenario:
        for name in NAMES:
            scenario.hooks[name] = _idle_until_closed(machine, scenario, name)
        run = _start_record(machine, scenario, [_manifest_for(NAMES)])
        _step(machine, lambda: "alpha" in scenario.idle and _waiting(scenario) == 1)
        # Beta was planned before any measurement existed, so it waits to run alone.
        (beta,) = scenario.store.observe(CLASS_MEMORY)[1]
        assert beta.memory.run_alone
        # The first item's commands record their peaks, as they do while it runs.
        measured = [_record("sim", "sim_prepare", 50.0), _record("sim", "sim_build", 100.0)]
        measured += [_record("sim", "sim_run", 100.0, test_run=name) for name in NAMES]
        resource_history.append_records(
            scenario.project / ".booley",
            [{**record, "finished_at": utc_now_rfc3339()} for record in measured],
        )

        # Beta's entry is resized in place while alpha still holds its own.
        def resized_in_place() -> bool:
            queued = scenario.store.observe(CLASS_MEMORY)[1]
            return bool(queued) and not any(t.memory.run_alone for t in queued)

        _step(machine, resized_in_place)
        (resized,) = scenario.store.observe(CLASS_MEMORY)[1]
        assert resized.lease_id == beta.lease_id
        # Alpha is the only one that ran alone: once it is done, beta and gamma run together.
        _close(machine, scenario, "alpha")
        _step(machine, lambda: {"beta", "gamma"} <= set(scenario.idle))
        assert scenario.active == 2
        assert not any(token.memory.run_alone for token in scenario.store.observe(CLASS_MEMORY)[0])
        _close(machine, scenario, "beta", "gamma")
        _finish(machine, run)


@pytest.mark.parametrize(
    ("count", "run_peak", "parties"),
    [
        pytest.param(12, 100.0, CORES, id="twelve-items-one-lane-per-core"),
        pytest.param(6, 320.0, 2, id="budget-admits-two"),  # 400 MiB per item: two fit
        pytest.param(6, 100.0, CORES, id="four-items-each-hold-their-own-claim"),
        pytest.param(3, 100.0, 3, id="three-items-start-together"),
    ],
)
def test_stepped_items_run_in_parallel_each_on_their_own_reservation(
    machine: LaneStepMachine, stepped: _Stepped, count: int, run_peak: float, parties: int
) -> None:
    names = _names(count)
    with stepped(**_sized(names, run_peak, CORES)) as scenario:
        # The first *parties* items each hold a claim of their own and stay, so exactly that
        # many fit at once: the first takes its own when its build settles, then the rest follow.
        for name in names[:parties]:
            scenario.hooks[name] = _idle_until_closed(machine, scenario, name)
        run = _start_record(machine, scenario, [_manifest_for(names)])
        _step(machine, lambda: len(scenario.idle) == parties)
        _step_past_waits(machine)  # a further item gets its chance to start
        assert scenario.peak == parties
        _close(machine, scenario, *names[:parties])
        _finish(machine, run)
        assert scenario.peak == parties  # no later item exceeded it either
        (still_held,) = scenario.store.observe(CLASS_MEMORY)[0]
        assert _held(still_held) == 0
        assert scenario.store.observe(CLASS_MEMORY)[1] == []

    assert run.error is None and scenario.outcomes[0].complete is True
    assert sorted(scenario.state.completion_order) == list(names)
    assert len(_simulation_record_lanes(scenario)) <= CORES
    for name in names:
        assert scenario.seen[name]["flow"] == [0], name
        assert scenario.holds_own[name], name
    assert _own_lanes(scenario) == [True] * count
    # Items ran side by side, each on its own claim.
    assert max(len(seen["items"]) for seen in scenario.seen.values()) == parties


@pytest.mark.parametrize("siblings", [False, True], ids=["one-lane", "other-lanes-run"])
def test_stepped_build_lease_timeout_stops_only_that_item(
    machine: LaneStepMachine, stepped: _Stepped, siblings: bool
) -> None:
    names = _names(6) if siblings else NAMES
    options = _sized(names, 100.0, CORES) if siblings else {"history": _history("sim")}
    lost = "t02" if siblings else "beta"
    held = ["t01", lost] if siblings else [lost]  # a sibling lane runs while this item fails
    with stepped(**options) as scenario:
        for name in held:
            scenario.hooks[name] = _idle_until_closed(machine, scenario, name)

        def time_out() -> None:
            _idle_until_closed(machine, scenario, lost)()
            raise SimulationBuildLeaseTimeoutError("Simulation slot busy for 1s (#4843)")

        scenario.hooks[lost] = time_out
        run = _start_record(machine, scenario, [_manifest_for(names)])
        assert run.worker is not None
        worker = run.worker

        def lost_item_is_there() -> bool:
            siblings_idle = not siblings or "t01" in scenario.idle
            return (
                lost in scenario.idle
                and siblings_idle
                and worker.pending == ("lock_wait", "event")
            )

        _step(machine, lost_item_is_there)
        _close(machine, scenario, lost)
        if siblings:
            _step_past_waits(machine)  # the failure takes effect while the sibling still runs
            _close(machine, scenario, "t01")
        _finish(machine, run)
        assert scenario.admission.cancellation_cause() is None

    assert isinstance(run.error, SimulationBuildLeaseTimeoutError), run.error
    assert scenario.cancelled == []
    # Every other item ran and finished; the lease wait that timed out raised before its
    # simulator ran, so it never completes and publishes no result.
    assert sorted(scenario.state.completion_order) == sorted(n for n in names if n != lost)
    assert len(committed_results(scenario.record())) == len(names) - 1
    # The item is left interrupted, so a later resume runs it.
    manifest = recorded_manifest(scenario.record())
    (interrupted,) = recovery_of(scenario.record()).interrupted
    (item,) = (i for i in manifest.document["work_items"] if i["work_item_id"] == interrupted)
    assert list(item["selection"]["names"]) == [lost]


@pytest.mark.parametrize("parallel", [False, True], ids=["one-lane", "running-lanes"])
def test_stepped_lost_flow_lease_cancels_lanes_and_withdraws_the_queued_claim(
    machine: LaneStepMachine, stepped: _Stepped, parallel: bool
) -> None:
    names = _names(8) if parallel else NAMES
    # 400 MiB per item: two run, the third waits (one lane: a foreign Job holds the machine).
    options = _sized(names, 320.0, CORES) if parallel else {"history": _history("sim")}
    running = names[1:3] if parallel else ()  # items that run until the Flow's lease goes
    actor = machine.actors[0]
    with stepped(**options) as scenario:
        for name in running:
            scenario.hooks[name] = _idle_until_closed(machine, scenario, name)
        if not parallel:
            _foreign_job(machine, actor, _alone())
            _step(machine, lambda: _waiting(scenario) == 1)
        run = _start_record(machine, scenario, [_manifest_for(names)])
        assert run.worker is not None
        # The running items run (or the foreign Job starts once the Flow dropped) and the
        # next item's claim waits: now the Flow's lease goes.
        _step(
            machine,
            lambda: (
                set(running) <= set(scenario.idle)
                and (parallel or _holds(actor))
                and _waiting(scenario) == 1
            ),
        )
        _step_past_waits(machine)  # the claim's own thread now polls for admission
        _step(machine, lambda: run.worker.pending == ("lock_wait", "event"))
        scenario.store.release(scenario.flow_token)
        machine.supervise(run)  # its cancel_waiters pass, before any lane runs again
        assert _waiting(scenario) == 0
        for name in running:
            execution_id = scenario.idle[name][1].execution_id
            booley_dir = scenario.project / ".booley"
            assert execution_paths(execution_id, booley_dir=booley_dir).cancel.exists(), name
        _close(machine, scenario, *running)
        if not parallel:
            _release(machine, actor)
        _finish(machine, run)
        cause = scenario.admission.cancellation_cause()
        assert cause is not None and scenario.flow_token.path.name in cause
        assert scenario.store.observe(CLASS_MEMORY)[1] == []

    # Any lane may report the loss: a waiting claim, or a cancelled running item.
    errors = (ClaimAbortedError, ClaimLostError, capacity.SimulationRecordCapacityError)
    assert isinstance(run.error, errors), run.error
    assert sorted(scenario.cancelled) == list(running)
    started = names[:3] if parallel else names[:1]
    assert set(scenario.state.completion_order) <= set(started)
    # One lane: the foreign Job starts when the Flow drops, so the first item's own claim
    # waits behind it and is withdrawn with the Flow.
    assert (names[0] in scenario.state.completion_order) is parallel


def test_stepped_record_queues_one_item_claim_at_a_time(
    machine: LaneStepMachine, stepped: _Stepped
) -> None:
    names = _names(8)
    alone, other = machine.actors[:2]
    with stepped(**_sized(names, 100.0, CORES)) as scenario:
        _foreign_job(machine, alone, _alone())
        _step(machine, lambda: _waiting(scenario) == 1)
        run = _start_record(machine, scenario, [_manifest_for(names)])
        # The foreign Job runs once the first item finished (its claim holds the Flow's queue
        # place ahead of the run-alone Job). Exactly one item claim queues behind it: the
        # turn passes on only when that claim is admitted, however many lanes wait.
        _step(machine, lambda: _holds(alone) and _waiting(scenario) >= 1)
        _step_past_waits(machine)  # a second queued item claim would show up here
        (waiter,) = scenario.store.observe(CLASS_MEMORY)[1]
        assert waiter.pid == machine.record.pid
        # The other Job's claim queues beside the item claim.
        _foreign_job(machine, other, MemoryClaim(budget_mb=BUDGET_MIB, reservation_mb=100.0))
        _step(machine, lambda: _waiting(scenario) == 2)
        assert not _holds(other)
        _release(machine, alone)
        _finish(machine, run)

    assert run.error is None and scenario.outcomes[0].complete is True
    assert sorted(scenario.state.completion_order) == list(names)
    # Admitted lanes start items concurrently, so the order they record is a thread race: the
    # turn's order is pinned by the one queued item claim above, not by this list.
    assert sorted(scenario.seen) == list(names)


def _item_attempts(scenario: _Scenario) -> dict[str, tuple[int, dict]]:
    """Per item name: how many attempt directories it has, and its one published result."""
    found: dict[str, tuple[int, dict]] = {}
    for item in recovery_of(scenario.record()).items:
        assert item.result is not None, f"{item.work_item_id} has no result"
        directory = scenario.record().work_item_directory(item.work_item_id)
        found[item.result["observations"][0]["test"]] = (
            len(list(directory.glob("attempts/*"))),
            dict(item.result),
        )
    return found


def _failing_record(
    monkeypatch: pytest.MonkeyPatch, scenario: _Scenario, name: str
) -> SimulationRecord:
    """A record whose executor fails after item *name*'s OOM-killed launch."""
    record = scenario.simulation_record()
    assert record._executor is not None
    execute = record._executor.execute

    # The executor's evidence I/O is not reachable from a public entry point on demand.
    def execute_then_fail(request):
        before = len(scenario.launches.get(name, []))
        result = execute(request)
        launches = len(scenario.launches.get(name, []))
        if launches > before and scenario.kills[name] == 0:
            raise OSError("evidence write failed")
        return result

    monkeypatch.setattr(record._executor, "execute", execute_then_fail)
    return record


def _killed_beside_beta(
    machine: LaneStepMachine, scenario: _Scenario, name: str, record: SimulationRecord | None
) -> ScheduledRun:
    """Run the record with item *name*'s launch OOM-killed beside beta, until it ends."""
    scenario.kills[name] = 1
    scenario.hooks.update(
        {
            name: _idle_until_closed(machine, scenario, name),
            "beta": _idle_until_closed(machine, scenario, "beta"),
        }
    )
    run = _start_record(machine, scenario, [_manifest_for(NAMES)], record)
    assert run.worker is not None
    worker = run.worker
    _step(machine, lambda: {name, "beta"} <= set(scenario.idle))
    first = scenario.idle[name]
    _close(machine, scenario, name, "beta")
    # An item run again would idle a second time: the assertions below then name it.
    _step(machine, lambda: worker.state == "done" or scenario.idle[name] is not first)
    if scenario.idle[name] is not first:
        _close(machine, scenario, name)
    _finish(machine, run)
    return run


@pytest.mark.parametrize("raises", [False, True], ids=["completes", "execution-raises"])
@pytest.mark.parametrize(
    ("killed", "third"), [("gamma", "alpha"), ("alpha", "gamma")], ids=["later-item", "first-item"]
)
def test_stepped_oom_killed_item_runs_once_and_the_others_still_run(
    machine: LaneStepMachine,
    stepped: _Stepped,
    monkeypatch: pytest.MonkeyPatch,
    killed: str,
    third: str,
    raises: bool,
) -> None:
    """The killed item publishes one failed result naming the kill; the other items still run.

    With *raises*, its executor fails after the kill (for example on evidence I/O): the
    item is named all the same.
    """
    with stepped(history=_history("sim"), cores=2) as scenario:
        record = _failing_record(monkeypatch, scenario, killed) if raises else None
        run = _killed_beside_beta(machine, scenario, killed, record)
        assert scenario.store.observe(CLASS_MEMORY)[1] == []

    flow_attempt = scenario.flow_attempt
    if raises:
        assert isinstance(run.error, OSError) and "evidence write failed" in str(run.error)
        assert flow_attempt.final_item_kills == [killed]
        return
    assert run.error is None, repr(run.error)
    assert scenario.outcomes[0].complete is True
    attempts = _item_attempts(scenario)
    count, result = attempts[killed]
    assert count == 1, "the killed item was run again"
    assert len(scenario.launches[killed]) == 1
    assert result["grade"] != "pass"
    reason = result["observations"][0]["detail"]["reason"]
    assert reason.startswith("OOM-killed at the Sandbox's [sandbox].memory limit")
    for other in ("beta", third):
        # The items beside it were not stopped, and published their own single result.
        assert attempts[other][0] == 1 and len(scenario.launches[other]) == 1
    assert flow_attempt.final_item_kills == [killed]
    # The Flow's own attempt saw no kill: only the item's did.
    assert not flow_attempt.oom_killed.is_set()


def test_oom_kill_under_the_flow_claim_is_the_flows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first item's build runs under the Flow's claim: a kill of it is the Flow's."""
    with _scenario(tmp_path, monkeypatch, history=_history("sim")) as scenario:
        scenario.state.kill_build = True  # the OOM killer takes alpha's build
        with _flow_attempt() as flow_attempt:
            scenario.simulation_record().run(scenario.request(_manifest_for(NAMES)))

    attempts = _item_attempts(scenario)
    # Every item published its blocked result once: the kill was the Flow's, no item's.
    assert {name: count for name, (count, _result) in attempts.items()} == dict.fromkeys(NAMES, 1)
    assert flow_attempt.oom_killed.is_set()
    assert scenario.launches == {}  # nothing launched after the failed build


# --- Each item's own thread count (#3788) ---

EIGHT_CORES = 8


def _count_threads(machine: LaneStepMachine, scenario: _Scenario, number: int) -> None:
    """Step until the *number*th admitted lane waits, then run it to its item's idle hook.

    The lane has counted its threads only once it is idle there, not at its next filesystem step.
    """
    _step(machine, lambda: len(scenario.admitted) == number)
    worker = scenario.admitted[number - 1]
    machine.scheduler.command(worker, "go")
    machine.scheduler.finish(worker)
    assert worker.state == "idle"


def test_another_job_counts_the_flow_token_and_the_item_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = _names(2)
    history = [*_sized_history(names, 100.0), _record("a", "synth", 40.0)]
    with _scenario(
        tmp_path,
        monkeypatch,
        flow_requests=_flow_requests(names),
        history=history,
        cores=EIGHT_CORES,
    ) as scenario:
        seen: dict[str, int | None] = {}

        def admit_another_job() -> None:
            def run() -> None:
                flow = AsicSynthesizeFlow()
                with AdmissionGate(flow, _selection_prepared(flow, tmp_path / "other")).enter():
                    seen["count"] = job_thread_count()

            # A plain thread with a fresh context, as another process's Job would have.
            thread = threading.Thread(target=contextvars.Context().run, args=(run,))
            thread.start()
            thread.join(_PARALLEL_SYNC_TIMEOUT_S)
            assert not thread.is_alive()

        scenario.hooks["t01"] = admit_another_job
        outcome = scenario.simulation_record().run(scenario.request(_manifest_for(names)))

    assert outcome.complete is True
    assert scenario.holds_own["t01"]
    # The Flow's zero token, the running item's claim and the Job itself: three holders.
    assert seen["count"] == EIGHT_CORES // 3


def _look_while_holders_change(
    machine: LaneStepMachine, lane: Worker, actor: Actor, claim: MemoryClaim
) -> None:
    """Have the idle item on *lane* read its count as *actor* takes and returns *claim*."""
    _foreign_job(machine, actor, claim)
    _step(machine, lambda: _holds(actor))
    machine.scheduler.command(lane, "look")
    machine.scheduler.finish(_release(machine, actor))
    machine.scheduler.command(lane, "look")
    machine.scheduler.command(lane, "close")


@pytest.mark.parametrize(
    ("order", "first", "count"),
    [
        # No early holder: t00, admitted alone, has every core; t01 shares them with t00.
        pytest.param("half-the-cores", EIGHT_CORES, EIGHT_CORES // 2, id="half-the-cores"),
        # The early holder, t00 and t01 hold memory; t00 counts the early holder and itself.
        pytest.param("before-release", EIGHT_CORES // 2, EIGHT_CORES // 3, id="before-release"),
        pytest.param("after-release", EIGHT_CORES // 2, EIGHT_CORES // 2, id="after-release"),
        pytest.param("after-return", EIGHT_CORES // 2, EIGHT_CORES, id="after-return"),
    ],
)
def test_stepped_item_thread_count_stays_fixed_while_holders_change(
    machine: LaneStepMachine, stepped: _Stepped, order: str, first: int, count: int
) -> None:
    """*order* says when t01 counts its threads; it keeps that count while holders change."""
    names = _names(2)
    early, other = machine.actors[:2]
    small = MemoryClaim(budget_mb=BUDGET_MIB, reservation_mb=50.0)
    counts: list[int | None] = []

    def watch_the_count() -> None:
        counts.append(job_thread_count())
        while machine.scheduler.await_command() != "close":
            counts.append(job_thread_count())

    with stepped(**_sized(names, 100.0, EIGHT_CORES)) as scenario:
        scenario.pause_admitted = True
        scenario.hooks["t00"] = _idle_until_closed(machine, scenario, "t00")
        scenario.hooks["t01"] = watch_the_count
        if order != "half-the-cores":
            _foreign_job(machine, early, small)
            _step(machine, lambda: _holds(early))
        run = _start_record(machine, scenario, [_manifest_for(names)])
        _count_threads(machine, scenario, 1)
        _step(machine, lambda: len(scenario.admitted) == 2)
        if order == "before-release":
            _count_threads(machine, scenario, 2)
            assert scenario.threads["t01"] == count
        if order != "half-the-cores":
            machine.scheduler.finish(_release(machine, early))
        if order == "after-return":
            _close(machine, scenario, "t00")
            _step(machine, lambda: len(scenario.store.observe(CLASS_MEMORY)[0]) == 2)
        if order != "before-release":
            _count_threads(machine, scenario, 2)
        _look_while_holders_change(machine, scenario.admitted[1], other, small)
        if order != "after-return":
            _close(machine, scenario, "t00")
        _finish(machine, run)

    assert run.error is None and [o.complete for o in scenario.outcomes] == [True]
    # The Flow's zero claim is never counted.
    assert scenario.threads["t00"] == first
    assert scenario.holds_own["t01"]
    assert [scenario.threads["t01"], *counts] == [count] * 4


def test_failed_item_thread_count_releases_the_item_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = _names(2)

    def unreadable(*_args: object, **_kwargs: object) -> int:
        raise OSError("slot directory unreadable")

    with _scenario(tmp_path, monkeypatch, **_sized(names, 100.0, CORES)) as scenario:
        monkeypatch.setattr(capacity, "job_threads_at_start", unreadable)
        with pytest.raises(OSError, match="unreadable"):
            scenario.simulation_record().run(scenario.request(_manifest_for(names)))
        holders, waiters = scenario.store.observe(CLASS_MEMORY)

    # Only the Flow's own claim remains: the item's claim was released with its lane.
    assert [token.lease_id for token in holders] == [scenario.flow_token.lease_id]
    assert waiters == []


def test_admitted_lane_exposes_planned_keys_to_next_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SimulationRecordCapacity.admitted_lane forwards PlannedMemory.keys into held_claim."""
    from booley.runtime.resource_history import HistoryKey

    records = [
        _record("sim", "sim_build", 800.0),
        _record("sim", "sim_prepare", 600.0),
        _record("sim", "sim_run", 100.0, test_run="alpha"),
    ]
    run_key = HistoryKey("sim", "sim_run", (), "alpha")
    observed: list[float | None] = []

    with _scenario(tmp_path, monkeypatch, **_sized(("alpha",), 100.0, CORES)) as scenario:
        scenario.hooks["alpha"] = lambda: observed.append(
            memory_admission.next_reservation_mb(records, 1.25, (run_key,))
        )
        outcome = scenario.simulation_record().run(scenario.request(_manifest_for(("alpha",))))

    assert outcome.complete
    # Item runs with build=False: sim_build (1000 MiB) is excluded, sim_prepare (750 MiB) is included.
    assert observed == [750.0]


# --- Longest expected item first (#7703) ---

LPT_NAMES = ("alpha", "beta", "gamma", "delta")
# Recorded run times (s) per Test, oldest first; gamma's newest and largest is an outlier.
LPT_WALL_S: dict[str, tuple[float | None, ...]] = {
    "alpha": (10.0, 10.0, 10.0),
    "beta": (30.0, 30.0),
    "gamma": (20.0, 20.0, 900.0),
    "delta": (None,),
}


def _lpt_options(names: Sequence[str], cores: int = CORES) -> dict[str, Any]:
    """The ``_scenario`` options where one 875 MiB item claim fits the budget at a time.

    The completion order is then the order the items started in.
    """
    history = [
        _record("sim", "sim_prepare", PREPARE_PEAK),
        _record("sim", "sim_build", BUILD_PEAK),
        *(
            _record("sim", "sim_run", 700.0, test_run=name, wall_s=wall_s)
            for name in names
            for wall_s in LPT_WALL_S[name]
        ),
    ]
    return {"flow_requests": _flow_requests(names), "history": history, "cores": cores}


@pytest.mark.parametrize("resumed", [False, True], ids=["new", "resumed"])
def test_items_start_longest_expected_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resumed: bool
) -> None:
    """Median run time orders the starts; delta has none and takes the phase median."""
    manifest = _manifest_for(LPT_NAMES)
    with _scenario(tmp_path, monkeypatch, **_lpt_options(LPT_NAMES)) as scenario:
        request = scenario.request(manifest)
        if resumed:
            store = scenario.record()
            publish_record(store.root, manifest, tmp_path)
            SimulationCheckpointWriter.open(
                store.root.parent, manifest, checkout_root=scenario.project
            ).publish_initial()
            request = replace(request, record_directory=store.root)
        outcome = scenario.simulation_record().run(request)

    assert outcome.complete is True
    assert scenario.peak == 1
    assert scenario.state.completion_order == ["beta", "gamma", "delta", "alpha"]
    # The report and the resume status lists stay in manifest order.
    assert [row["test"] for row in simulation_record_test_run_rows(outcome)] == list(LPT_NAMES)
    assert outcome.recovery.completed == create_simulation_record_plan(manifest).work_item_ids


@pytest.mark.parametrize("case", ["one-core", "one-item", "no-sizer", "unsized", "unreadable"])
def test_items_keep_manifest_order_without_several_lanes_or_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    names = ("beta",) if case == "one-item" else LPT_NAMES
    reads: list[Path] = []
    load_records = resource_history.load_records

    def spy(booley_dir: Path) -> list[dict[str, Any]]:
        reads.append(booley_dir)
        if case == "unreadable":
            raise OSError("history is unreadable")
        return load_records(booley_dir)

    sizers: dict[str, WorkItemRequest | None] = {
        "no-sizer": None,
        "unsized": lambda _selector, _runs, _flags: None,
    }
    cores = 1 if case == "one-core" else CORES
    with _scenario(tmp_path, monkeypatch, **_lpt_options(names, cores)) as scenario:
        monkeypatch.setattr(resource_history, "load_records", spy)  # boundary: the history read
        record = scenario.simulation_record(sizers.get(case, _sizer))
        outcome = record.run(scenario.request(_manifest_for(names)))

    assert outcome.complete is True
    assert scenario.state.completion_order == list(names)
    assert len(reads) == (1 if case == "unreadable" else 0)
