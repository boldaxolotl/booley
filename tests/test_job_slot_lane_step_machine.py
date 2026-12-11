"""Simulation Record lanes interleaved with Job slot claimants, one filesystem step at a time.

This exercises a process ``R`` running a real ``SimulationRecordCapacity`` over
the shared SQLite ``SlotStore`` and a stepped Booley Directory: a lane's
execution record, its execution-owned claim, and every recovery are scheduling
points that can fail as sharing violations. R has up to two lanes, each one
thread that opens ``child_permit`` and takes commands (register or unregister a
fake supervised process, shrink, renew, close), and a supervisor that runs one
``recover_lost_children`` or ``cancel_waiters`` pass per operation. The
standalone claimants' ``reap`` is the independent reaper, recovering with the
real ``recover_execution`` (its ``/proc`` scan finds no process with a fresh
marker, so it proves every lane tree empty).
Lock waits are scheduling points too: the record's file lock and the registry's lock.
The rules never stop the pool after a failed recovery pass. A scenario may run the real lane
scheduler: its lane threads, start turn, collision wait, supervisor and deadline are steps on
the machine clock.
Execution recovery scans Linux ``/proc``, so the module runs on Linux only; its fake PIDs are
above the kernel's PID limit, so no cancellation signal reaches a real process.

Checks after every step, besides the base machine's I2:

- I1 (override) the holders' Memory Reservations sum to at most the budget.
- I4 (base, narrowed) process-owned entries only; I7 owns execution-owned ones.
- I6 an execution record once read terminal is never read non-terminal again.
- I7 every execution-owned entry is in use (its lane has not ended and R is alive, or it is
  R's Flow claim) or recoverable now.
- S (override) a live standalone waiter stays only while the holders leave its claim no room.
- S2 after the drain, two reaps leave no execution-owned entry but a live R's Flow claim.

``BOOLEY_HYPOTHESIS_EXPLORATORY=1`` selects the base machine's exploratory budget.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, Phase, note, settings, target
from hypothesis import strategies as st
from hypothesis.errors import InvalidArgument
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from booley.core import booley_dir_parts
from booley.core.atomic_files import atomic_write_json
from booley.core.sharing_retry import read_file_bytes
from booley.flows import endpoint_admission
from booley.flows.endpoint_admission import AdmissionContext
from booley.flows.sim.execution.contract import PreSimScopeStoppedError
from booley.flows.sim.record import SimulationCheckpointWriter, coordinator
from booley.flows.sim.record.bundle_store import SimulatorBundleStore
from booley.flows.sim.record.capacity import (
    ChildPermit,
    SimulationRecordCapacity,
    SimulationRecordCapacityError,
)
from booley.flows.sim.record.child_protocol import (
    ChildExecutionRegistry,
    recover_interrupted_attempts,
)
from booley.flows.sim.record.codec import SimulationRecordIntegrityError
from booley.flows.sim.record.model import SimulationAttempt
from booley.flows.sim.record.planning import manifest_digest
from booley.flows.sim.record.scheduler import (
    BoundedSimulationRecordScheduler,
    SimulationRecordSchedulingError,
)
from booley.runtime import admission_db, execution_records, job_slots
from booley.runtime.execution_records import (
    ExecutionId,
    execution_paths,
    read_json,
    request_cancellation,
)
from booley.runtime.execution_recovery import recover_execution
from booley.runtime.job_slots import (
    CLASS_MEMORY,
    ROLE_INTERACTIVE,
    ClaimAbortedError,
    ClaimLostError,
    MemoryClaim,
    SlotRecovery,
)
from booley.runtime.pid import ProcessIdentity
from tests.flows.sim.simulation_record_test_support import (
    _named_manifest,
    _own_attempt_run_directory,
    _pinned_lanes,
    _planned,
    _scheduled_attempt,
    publish_record,
    recovery_of,
)
from tests.job_slot_steps import (
    DRAIN_STEP_CAP,
    FIRST_ACTOR_PID,
    LOCK_WAIT_KINDS,
    READ_KINDS,
    Actor,
    ActorKilled,
    FakeProcessWorld,
    StepCondition,
    StepEvent,
    StepLock,
    StepScheduler,
    Worker,
    stepped_file_lock_wait,
    stepped_root,
    stepped_turn,
    thread_name,
)

_LOAD_INDEPENDENT = (HealthCheck.too_slow,)
_UNTARGETED = (Phase.explicit, Phase.reuse, Phase.generate, Phase.shrink)
PR_SETTINGS = settings(
    derandomize=True,
    phases=_UNTARGETED,
    max_examples=50,
    stateful_step_count=100,
    deadline=None,
    suppress_health_check=_LOAD_INDEPENDENT,
)
EXPLORATORY_SETTINGS = settings(
    derandomize=False,
    max_examples=800,
    stateful_step_count=200,
    deadline=None,
    suppress_health_check=_LOAD_INDEPENDENT,
)

_SLOTS = 2
_CLAIM = MemoryClaim(budget_mb=2, reservation_mb=1)
_ROLES = (job_slots.ROLE_INTERACTIVE, job_slots.ROLE_BACKGROUND)
_OPERATIONS = ("submit", "refresh", "refresh", "renew", "renew", "release", "cancel", "reap")
_MAX_TOKENS = 2
_ADVANCES = ("step", "fault", "fault", "run", "run", "finish")
_ACTORS = 3


def _no_sleep(_seconds: float) -> None:
    """A retry sleep that returns at once."""


def _fields(name: str) -> tuple[str, int, str] | None:
    """(state, owner PID, name without its state prefix) of an entry file name."""
    parts = name.removesuffix(".json").split("-")
    if len(parts) != 5 or parts[0] not in ("h", "w") or not parts[3].isdigit():
        return None
    return parts[0], int(parts[3]), "-".join(parts[1:])


def _pid(name: str) -> int:
    fields = _fields(name)
    assert fields is not None
    return fields[1]


def _trace(line: str) -> None:
    with contextlib.suppress(InvalidArgument):
        note(line)


def _has_waiter(actor: Actor) -> bool:
    return any(not token.is_holder for token in actor.tokens)


def _visible(worker: Worker) -> bool:
    assert worker.pending is not None
    kind, name = worker.pending
    if kind in LOCK_WAIT_KINDS or kind == "sleep":
        return True
    return kind not in READ_KINDS and not name.endswith(".tmp")


def _token_to_payload(token: job_slots.SlotToken) -> dict[str, Any]:
    return {
        "lease_id": token.lease_id,
        "execution_id": token.execution_id,
        "owner_kind": token.owner_kind,
        "lease_state": token.lease_state,
        "owner_identity": (
            token.owner_identity.to_payload() if token.owner_identity is not None else None
        ),
        "memory": token.memory.to_payload() if token.memory is not None else None,
    }


class JobSlotStepMachine(RuleBasedStateMachine):
    """Three processes over one SQLite slots store, interleaved one filesystem step at a time."""

    def __init__(self, parent: Path, *, recovery: job_slots.SlotRecovery | None = None) -> None:
        super().__init__()
        parent.mkdir(parents=True, exist_ok=True)
        self._temporary = tempfile.TemporaryDirectory(dir=parent)
        self._slots_real = Path(self._temporary.name) / "slots"
        self.memory_dir = self._slots_real / job_slots.CLASS_MEMORY
        self.world = FakeProcessWorld()
        self.scheduler = StepScheduler(self.world, trace=_trace)
        root = stepped_root(self._slots_real, self.scheduler)
        self.actors = [
            Actor(i, self.world, self.scheduler, root, self._recover, recovery=recovery)
            for i in range(_ACTORS)
        ]
        self._seen: set[str] = set()
        self._gone: set[str] = set()
        self.scheduler.checks = [
            self._check_one_holder_per_slot,
            self._check_no_entry_returns,
            self._check_entry_owners,
        ]

    def teardown(self) -> None:
        with contextlib.suppress(InvalidArgument):
            target(float(self.scheduler.conflicts), label="conflicting steps")
        try:
            if self.scheduler.violation is None:
                self._wind_down()
        finally:
            self.scheduler.abort()
            self._temporary.cleanup()

    def _wind_down(self) -> None:
        self.scheduler.drain()
        self._settle_waiters()

    def _recover(self, caller: Actor, identity: ProcessIdentity | None) -> bool:
        victim = next(
            (
                actor
                for actor in self.actors
                if identity is not None
                and not actor.killed
                and actor.pid == identity.pid
                and self.world.generations[actor.pid] == identity.start_ticks
            ),
            None,
        )
        if victim is not None:
            self.scheduler.kill(victim)
            if victim is caller:
                raise ActorKilled
        return True

    def start_operation(self, actor: Actor, op: str, role: str, pick: int) -> Worker:
        holders = [token for token in actor.tokens if token.is_holder]
        if op == "renew" and not holders:
            op = "refresh"
        if op in ("refresh", "release") and not actor.tokens:
            op = "submit"
        if op == "submit" and len(actor.tokens) >= _MAX_TOKENS:
            op = "release"
        pool = holders if op == "renew" else actor.tokens
        token = pool[pick % len(pool)] if pool else None
        operation = self._operation(actor, op, role, pick, token)
        worker = self.scheduler.start(actor, op, operation)
        if token is not None and op == "release":
            actor.releasing[token.lease_id] = worker
        return worker

    def _operation(
        self, actor: Actor, op: str, role: str, pick: int, token: job_slots.SlotToken | None
    ) -> Callable[[], Any]:
        store = actor.store

        def forget() -> None:
            actor.tokens = [held for held in actor.tokens if held is not token]

        def submit() -> None:
            actor.tokens.append(
                store.submit(job_slots.CLASS_MEMORY, pid=actor.pid, role=role, memory=_CLAIM)
            )

        def refresh() -> None:
            assert token is not None
            if store.refresh(token).state == job_slots.LOST:
                forget()

        def release() -> None:
            assert token is not None
            store.release(token)
            forget()

        operations: dict[str, Callable[[], Any]] = {
            "submit": submit,
            "refresh": refresh,
            "renew": lambda: store.renew(token) if token is not None else False,
            "release": release,
            "cancel": lambda: store.cancel_waiter(self._cancel_target(pick)),
            "reap": lambda: store.reap(job_slots.CLASS_MEMORY),
        }
        return operations[op]

    def _cancel_target(self, pick: int) -> int:
        queued = [a for a in self.actors if not a.killed and _has_waiter(a)]
        wanted = self.actors[pick % _ACTORS]
        pool = [wanted] if wanted in queued else queued or self.actors
        return pool[pick % len(pool)].pid

    def _idle(self) -> list[Actor]:
        return [actor for actor in self.actors if not actor.killed and not actor.busy]

    def _parked(self, which: int) -> Worker:
        parked = self.scheduler.parked()
        return parked[which % len(parked)]

    @precondition(lambda self: bool(self._idle()))
    @rule(
        who=st.integers(0, 99),
        op=st.sampled_from(_OPERATIONS),
        role=st.sampled_from(_ROLES),
        pick=st.integers(0, 99),
    )
    def begin(self, who: int, op: str, role: str, pick: int) -> None:
        idle = self._idle()
        self.start_operation(idle[who % len(idle)], op, role, pick)

    @precondition(lambda self: bool(self._idle()))
    @rule(
        picks=st.lists(
            st.tuples(st.sampled_from(_OPERATIONS), st.sampled_from(_ROLES), st.integers(0, 99)),
            min_size=_ACTORS,
            max_size=_ACTORS,
        )
    )
    def begin_together(self, picks: list[tuple[str, str, int]]) -> None:
        for actor, (op, role, pick) in zip(self._idle(), picks, strict=False):
            self.start_operation(actor, op, role, pick)

    @precondition(lambda self: bool(self.scheduler.parked()))
    @rule(which=st.integers(0, 99), how=st.sampled_from(_ADVANCES))
    def advance(self, which: int, how: str) -> None:
        worker = self._parked(which)
        if how == "finish":
            self.scheduler.finish(worker)
            return
        if how == "run":
            self._run_to_visible(worker)
        else:
            self.scheduler.grant(worker, fail=how == "fault")

    def _run_to_visible(self, worker: Worker) -> None:
        self.scheduler.grant(worker)
        while worker.state == "parked" and not _visible(worker):
            self.scheduler.grant(worker)

    @precondition(lambda self: bool(self.scheduler.parked()))
    @rule(turns=st.lists(st.integers(0, 99), min_size=1, max_size=2 * _ACTORS))
    def take_turns(self, turns: list[int]) -> None:
        for which in turns:
            if self.scheduler.parked():
                self._run_to_visible(self._parked(which))

    @precondition(lambda self: any(_has_waiter(a) for a in self._idle()))
    @rule(who=st.integers(0, 99), own=st.sampled_from(("release", "refresh")))
    def gang_up(self, who: int, own: str) -> None:
        victims = [actor for actor in self._idle() if _has_waiter(actor)]
        victim = victims[who % len(victims)]
        for actor in self._idle():
            op = own if actor is victim else "cancel"
            self.start_operation(actor, op, job_slots.ROLE_INTERACTIVE, victim.index)

    @precondition(lambda self: any(not actor.killed for actor in self.actors))
    @rule(who=st.integers(0, 99), recycle=st.booleans())
    def crash(self, who: int, recycle: bool) -> None:
        live = [actor for actor in self.actors if not actor.killed]
        victim = live[who % len(live)]
        self.scheduler.kill_and_wait(victim)
        if recycle:
            victim.restart()

    @precondition(lambda self: any(actor.killed for actor in self.actors))
    @rule(who=st.integers(0, 99))
    def restart(self, who: int) -> None:
        dead = [actor for actor in self.actors if actor.killed]
        dead[who % len(dead)].restart()

    @invariant()
    def invariants_hold_between_rules(self) -> None:
        self.scheduler.check()

    def read_entries(self) -> dict[str, dict[str, Any] | None]:
        """Entry name -> payload, read from SQLite around the stepped scheduler."""
        holders, waiters = job_slots.SlotStore(self._slots_real).observe(job_slots.CLASS_MEMORY)
        return {token.path.name: _token_to_payload(token) for token in (*holders, *waiters)}

    @staticmethod
    def read_payload(path: Path) -> dict[str, Any] | None:
        try:
            payload = json.loads(read_file_bytes(path, sleep=_no_sleep).decode("utf-8"))
        except (FileNotFoundError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def _check_one_holder_per_slot(self) -> None:
        holders = [name for name in self.read_entries() if name.startswith("h-")]
        assert len(holders) <= _SLOTS, f"I1: {len(holders)} holders for {_SLOTS} slots: {holders}"

    def _check_no_entry_returns(self) -> None:
        present = {fields[2] for name in self.read_entries() if (fields := _fields(name))}
        self._gone |= self._seen - present
        assert not self._gone & present, f"I2: entries came back: {sorted(self._gone & present)}"
        self._seen |= present

    def _check_entry_owners(self) -> None:
        for name, payload in self.read_entries().items():
            fields = _fields(name)
            if payload is None or fields is None or payload.get("owner_kind") == "execution":
                continue
            owner = self._owner_of(fields[1])
            if self._recoverable(owner, fields[0], payload) or self._in_use(owner, payload):
                continue
            raise AssertionError(f"I4: {name} belongs to no live token of {owner.name}")

    def _owner_of(self, pid: int) -> Actor:
        return self.actors[pid - FIRST_ACTOR_PID]

    def _owner_gone(self, owner: Actor, payload: dict[str, Any]) -> bool:
        identity = ProcessIdentity.from_payload(payload.get("owner_identity"))
        return (
            owner.killed
            or not self.world.is_pid_alive(owner.pid)
            or (identity is not None and identity.start_ticks != self.world.generations[owner.pid])
        )

    def _recoverable(self, owner: Actor, _state: str, payload: dict[str, Any]) -> bool:
        return (
            self._owner_gone(owner, payload)
            or payload.get("lease_state") == job_slots.LEASE_CANCELLING
        )

    def _in_use(self, owner: Actor, payload: dict[str, Any]) -> bool:
        lease_id = payload.get("lease_id")
        if any(token.lease_id == lease_id for token in owner.tokens):
            return True
        releasing = owner.releasing.get(str(lease_id))
        if releasing is not None and any(
            w.root is releasing and w.state != "done" for w in self.scheduler.workers
        ):
            return True
        running = owner.operation
        return (
            running is not None
            and running.state != "done"
            and running.label in ("submit", "acquire")
        )

    def _settle_waiters(self) -> None:
        for _round in range(2):
            waiting = [
                (token.path.name, actor, token)
                for actor in self.actors
                if not actor.killed
                for token in actor.tokens
                if not token.is_holder
            ]
            for _name, actor, token in sorted(waiting, key=lambda item: item[0]):
                with contextlib.suppress(ActorKilled):
                    actor.store.refresh(token)
        self._check_no_waiter_stuck()

    def _check_no_waiter_stuck(self) -> None:
        entries = self.read_entries()
        stuck = [
            name
            for name, payload in entries.items()
            if name.startswith("w-")
            and payload is not None
            and not self._owner_gone(self._owner_of(_pid(name)), payload)
        ]
        assert not stuck or self._budget_is_full(entries), (
            f"S: live waiters {stuck} are kept out of a free slot"
        )

    @staticmethod
    def _budget_is_full(entries: dict[str, dict[str, Any] | None]) -> bool:
        return sum(name.startswith("h-") for name in entries) >= _SLOTS


def _step_until(machine: JobSlotStepMachine, worker: Worker, kind: str, prefix: str) -> None:
    """Grant *worker* steps until the next one is *kind* on a file named *prefix*..."""
    for _ in range(500):
        if (
            worker.pending is not None
            and worker.pending[0] == kind
            and worker.pending[1].startswith(prefix)
        ):
            return
        machine.scheduler.grant(worker)
    raise AssertionError(f"{worker.label} never reached {kind} {prefix}")


pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="execution recovery scans Linux /proc"
)

LANE_PR_SETTINGS = settings(PR_SETTINGS, max_examples=20)

_RECORD_INDEX = 3

_PARENT_EXECUTION = ExecutionId("a" * 32)
_MAX_LANES = 2
_MAX_REGISTERED = 2
_SETTLE_STEPS = 400
_COMMANDS = ("register", "register", "unregister", "unregister", "shrink", "renew", "close")
# Most rule picks do nothing special: a cancellation or a crash ends what the others build on.
_RARE = 10
# What a lane or the supervisor may end with: the checks judge the state it leaves.
_OUTCOMES = (
    ClaimAbortedError,
    ClaimLostError,
    SimulationRecordCapacityError,
    SimulationRecordIntegrityError,
    OSError,
)


@functools.cache
def _manifest() -> Any:
    return _named_manifest(("alpha", "beta"))


class FakeProcess:
    """A child no kernel knows: its PID is above the kernel limit, so no signal reaches a process."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        self.returncode = self.returncode or 0
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9

    terminate = kill


@dataclass(eq=False)
class Lane:
    """One lane thread of R: its identity, its fake processes and how it ended."""

    number: int
    work_item_id: str
    worker: Worker | None = None
    execution_id: str | None = None
    permit: ChildPermit | None = None
    registered: list[FakeProcess] = field(default_factory=list)
    shrinks: int = 0
    outcome: BaseException | None = None
    # A scheduled lane: its item's execute returned; a later item took its thread.
    returned: bool = False
    superseded: bool = False

    @property
    def label(self) -> str:
        return f"lane-{self.number}"

    @property
    def ended(self) -> bool:
        return self.superseded or (self.worker is not None and self.worker.state == "done")

    @property
    def idle(self) -> bool:
        return self.worker is not None and self.worker.state == "idle"

    def bind(self, execution_id: str) -> None:
        self.execution_id = str(execution_id)


@dataclass(eq=False)
class ScheduledRun:
    """One ``run`` of the real lane scheduler by R, and how it ended."""

    store: SimulatorBundleStore
    worker: Worker | None = None
    error: Exception | None = None

    def lane_workers(self, scheduler: Any) -> list[Worker]:
        """The threads the run started, once each took a step."""
        return [w for w in scheduler.workers if w.root is self.worker and w is not self.worker]


def _record_attempt(store: Any, manifest: Any, attempt: Any, child_id: str) -> None:
    published = SimulationAttempt(
        {
            "$schema": "booley.simulation-attempt/v2",
            "simulation_record_id": manifest.document["simulation_record_id"],
            "manifest_sha256": manifest_digest(manifest),
            "workload_sha256": manifest.document["fingerprints"]["workload_sha256"],
            "work_item_id": attempt.item["work_item_id"],
            "attempt_id": attempt.attempt_id,
            "attempt_ordinal": attempt.ordinal,
            "producer_invocation_id": 1,
            "build_variant_id": "variant:" + "0" * 64,
            "run_directory": {
                "kind": "literal",
                "configured": "run",
                "resolved": "run",
                "collision_key": "run",
                "owned": True,
            },
            "child_execution_id": child_id,
            "child_entry_sha256": None,
            "pre_sim_build_access": "immutable",
            "policy": {"timeout_seconds": None, "no_kill": False, "diagnostic": False},
            "started_at": "2026-09-22T14:00:00Z",
        }
    )
    SimulationCheckpointWriter.open(
        store.root.parent, manifest, checkout_root=store.root.parent
    ).record_active_attempt(published)


class RecordProcess(Actor):
    """The Simulation Record process: a real capacity over R's store and the stepped Booley Directory."""

    def __init__(
        self,
        world: FakeProcessWorld,
        scheduler: Any,
        root: Path,
        booley_dir: Path,
        recover: Callable[[Actor, Any], bool],
        recovery: SlotRecovery,
    ) -> None:
        self.booley_dir = booley_dir
        self.lanes: list[Lane] = []
        self.supervisor: Worker | None = None
        self.cancelled = False
        self.capacity: SimulationRecordCapacity
        self.flow_token: job_slots.SlotToken | None = None
        self._locks: dict[ExecutionId, StepLock] = {}
        super().__init__(
            _RECORD_INDEX, world, scheduler, root, recover, name="R", recovery=recovery
        )
        self._open_capacity()

    def _open_capacity(self) -> None:
        """Build the process: the Flow's claim (once), then a capacity whose lane locks are steps."""
        self.lanes = []
        self.supervisor = None
        self.cancelled = False
        self._locks = {}
        self.open_capacity()

    def open_capacity(
        self,
        *,
        manifest: Any = None,
        lanes: int = _MAX_LANES,
        timeout: float | None = None,
        cancellation: Callable[[], bool] = lambda: False,
        cause: Callable[[], str | None] | None = None,
        claim: Callable[[Any], Any] | None = None,
    ) -> None:
        """A capacity under the Flow's claim, with *lanes* pinned."""
        claim = claim or (lambda _item: _planned(_CLAIM))
        self.manifest = manifest or _manifest()
        if self.flow_token is None:
            # As ``flow_claim.py`` does before items take their own claims: admitted, then zero.
            self.flow_token = self.store.acquire(
                CLASS_MEMORY, pid=self.pid, execution_id=_PARENT_EXECUTION, memory=_CLAIM
            )
            self.store.shrink_reservation(self.flow_token, 0)
        admission = AdmissionContext(
            "managed",
            self.store,
            self.flow_token,
            job_slots.ROLE_INTERACTIVE,
            _PARENT_EXECUTION,
            timeout,
            cancellation,
        )
        if cause is not None:
            admission = replace(admission, cancellation_cause=cause)
        self.capacity = _pinned_lanes(
            admission, self.manifest, self.booley_dir, claim, lanes=lanes
        )
        # Private: the registry's per-execution lock is an in-process lock held across filesystem
        # steps. No public entry point exchanges it, and a plain threading.Lock held across a
        # step stalls the scheduler, so its waiters are made steps.
        self.capacity._lanes._record_lock = self._step_lock  # type: ignore[method-assign]

    def _step_lock(self, execution_id: ExecutionId) -> StepLock:
        return self._locks.setdefault(execution_id, StepLock(self.scheduler))

    def restart(self) -> None:
        """A new process on the same PID: no lanes, and the old Flow claim left to be recovered."""
        super().restart()
        self._open_capacity()


class LaneStepMachine(JobSlotStepMachine):
    """The three standalone claimants plus one Simulation Record process with lanes."""

    def __init__(self, parent: Path) -> None:
        self._torn_down = False
        super().__init__(parent, recovery=self._execution_recovery())
        # The scope watcher only polls ``cancelled``; no scenario registers a process in a run.
        self.scheduler.unstepped_prefixes = ("booley-record-process-cancellation",)
        self.booley_real = Path(self._temporary.name) / "booley"
        self.booley_real.mkdir()
        self.booley_dir = stepped_root(self.booley_real, self.scheduler)
        self._record_registry = ChildExecutionRegistry.from_project_data(
            _manifest(), self.booley_dir
        )
        root = self.actors[0].root
        self.record = RecordProcess(
            self.world,
            self.scheduler,
            root,
            self.booley_dir,
            self._recover,
            self._execution_recovery(),
        )
        self._terminal_ids: set[str] = set()
        self._lanes_opened = 0
        self._fake_pids = 0
        self._step_reads: dict[str, Any] | None = None
        self.scheduler.checks = [
            self._begin_checks,
            *self.scheduler.checks,
            self._check_terminal_records,
            self._check_execution_entries,
            self._end_checks,
        ]

    def teardown(self) -> None:
        if not self._torn_down:
            self._torn_down = True
            self._end_checks()  # a failed check skipped it; teardown reads afresh
            super().teardown()

    # ----------------------------------------------------------- recovery

    def _execution_recovery(self) -> SlotRecovery:
        """How every store recovers an execution-owned entry: the real recovery, stepped."""
        return SlotRecovery(
            execution_is_terminal=lambda execution_id: self._record_registry.is_terminal(
                ExecutionId(execution_id)
            ),
            cancel_execution=lambda execution_id: request_cancellation(
                execution_paths(execution_id, booley_dir=self.booley_dir)
            ),
            recover_execution=lambda execution_id: recover_execution(
                execution_id, booley_dir=self.booley_dir
            ),
        )

    # ------------------------------------------------------ lane operations

    def start_lane(self) -> Lane:
        """Open a lane of R; its thread parks at its first filesystem step."""
        record = self.record
        self._lanes_opened += 1
        items = _manifest().document["work_items"]
        lane = Lane(
            self._lanes_opened, str(items[self._lanes_opened % len(items)]["work_item_id"])
        )
        record.lanes.append(lane)
        lane.worker = self.scheduler.start(record, lane.label, lambda: self._run_lane(lane))
        return lane

    def _run_lane(self, lane: Lane) -> None:
        record = self.record
        try:
            with record.capacity.child_permit(
                lane.work_item_id,
                attempt_id=f"attempt-{lane.number}",
                attempt_ordinal=lane.number,
                attempt_directory=Path("attempt"),
                publish=lane.bind,
                memory=_planned(_CLAIM),
            ) as permit:
                lane.permit = permit
                while (name := self.scheduler.await_command()) != "close":
                    self._lane_command(lane, record, permit, name)
        except _OUTCOMES as exc:
            lane.outcome = exc

    def _lane_command(
        self, lane: Lane, record: RecordProcess, permit: ChildPermit, name: str
    ) -> None:
        processes = permit.scope.processes
        if name == "register":
            self._fake_pids += 1
            process = FakeProcess(FIRST_ACTOR_PID + 1000 + self._fake_pids)
            lane.registered.append(process)
            processes.register(process)  # type: ignore[arg-type]
        elif name == "unregister":
            processes.unregister(lane.registered.pop(0))  # type: ignore[arg-type]
        elif name == "shrink":
            lane.shrinks += 1
            record.store.shrink_reservation(permit.token, 0.5 if lane.shrinks == 1 else 0)
        elif name == "renew":
            record.store.renew(permit.token)

    def command_lane(self, lane: Lane, name: str) -> None:
        """Give an idle lane a command: ``unregister`` with nothing registered becomes ``register``,
        and ``close`` or ``register`` with the process set full becomes ``unregister``."""
        assert lane.worker is not None
        if name == "unregister" and not lane.registered:
            name = "register"
        if name == "close" and lane.registered:
            name = "unregister"
        if name == "register" and len(lane.registered) >= _MAX_REGISTERED:
            name = "unregister"
        self.scheduler.command(lane.worker, name)

    def start_supervisor(self, which: str) -> Worker:
        """One supervisor pass of R: it parks at its first filesystem or lock step."""
        record = self.record
        capacity = record.capacity
        if which == "cancel":
            record.cancelled = True

        def work() -> None:
            try:
                if which == "cancel":
                    capacity.cancel_waiters("machine cancel")
                else:
                    capacity.recover_lost_children()
            except _OUTCOMES:
                pass

        record.supervisor = self.scheduler.start(record, f"supervise-{which}", work)
        return record.supervisor

    # ------------------------------------------------------- lane scheduler

    def run_scheduler(
        self,
        items: Any = None,
        *,
        finish: Callable[[Lane], None] = lambda _lane: None,
        collision_key: str | None = None,
    ) -> ScheduledRun:
        """R runs the real lane scheduler; each item idles until ``close``, then *finish*es."""
        record = self.record
        run = ScheduledRun(SimulatorBundleStore(Path(self._temporary.name) / "record"))
        publish_record(run.store.root, record.manifest, Path(self._temporary.name))

        def allocate(item: Any) -> Any:
            attempt = _scheduled_attempt(run.store, item)
            return replace(attempt, collision_key=collision_key or attempt.collision_key)

        def prepare(attempt: Any, child_id: str) -> None:
            worker = self.scheduler.current_worker()
            for lane in record.lanes:
                lane.superseded |= lane.worker is worker
            item = str(attempt.item["work_item_id"])
            record.lanes.append(Lane(len(record.lanes) + 1, item, worker, str(child_id)))
            _record_attempt(run.store, record.manifest, attempt, child_id)

        def execute(attempt: Any, child_id: str | None) -> None:
            worker = self.scheduler.current_worker()
            lane = next(x for x in record.lanes if x.worker is worker and not x.returned)
            if attempt.build_settled is not None:  # its build settles at once
                attempt.build_settled()
            # Private: no public entry point hands the scheduler's permit to the item it runs.
            held = record.capacity._held.values()
            lane.permit = next((p for p in held if str(p.child_execution_id) == child_id), None)
            while self.scheduler.await_command() != "close":
                pass
            finish(lane)
            lane.returned = True

        pool = BoundedSimulationRecordScheduler(
            record.capacity,
            allocate=allocate,
            execute=execute,
            prepare_child=prepare,
            clock=self.world.now,
            event=lambda: StepEvent(self.scheduler),
            take_turn=stepped_turn(self.scheduler),
            condition=lambda: StepCondition(self.scheduler),
        )

        def schedule() -> None:
            try:
                pool.run(items or record.manifest.document["work_items"])
            except Exception as exc:  # noqa: BLE001 -- the scenario judges it
                run.error = exc
            finally:
                record.store.release(record.flow_token)  # as the endpoint's ``finally``

        run.worker = self.scheduler.start(record, "schedule", schedule)
        return run

    def run_lanes(self, run: ScheduledRun, until: Callable[[], bool]) -> None:
        """Step the run's lane threads, not its supervisor, until *until* holds."""
        for _ in range(DRAIN_STEP_CAP):
            if until():
                return
            lanes = [w for w in run.lane_workers(self.scheduler) if w.state == "parked"]
            # Runnable before waiting, then the least-stepped, so every waiter gets turns.
            self.scheduler.grant(min(lanes, key=lambda w: (_waits(w), w.steps, thread_name(w))))
        raise AssertionError("the lanes did not get there")

    def start_idle(self, count: int, **kwargs: Any) -> tuple[ScheduledRun, list[Lane]]:
        """A run stepped until *count* items idle; the lanes are in the order they started."""
        run = self.run_scheduler(**kwargs)
        self.run_lanes(run, lambda: len(self._idle_lanes()) == count)
        return run, self._idle_lanes()

    def close_item(self, run: ScheduledRun, lane: Lane) -> None:
        """Close one item and run its lane to its end."""
        self.command_lane(lane, "close")
        self.run_lanes(run, lambda: lane.ended)

    def supervise(self, run: ScheduledRun, passes: int = 1) -> None:
        """Grant the supervisor's timed wait *passes* times, each with the pass it starts; a
        run that ended takes none, and the scenario judges how it ended."""
        worker = run.worker
        assert worker is not None
        for _ in range(passes):
            if worker.state != "parked":
                return
            for _ in range(DRAIN_STEP_CAP):
                self.scheduler.grant(worker)
                if worker.state != "parked" or worker.pending == ("lock_wait", "event"):
                    break
            else:
                raise AssertionError("the supervisor pass did not end")

    # ---------------------------------------------------------------- rules

    def _record_alive(self) -> bool:
        return not self.record.killed

    def _idle_lanes(self) -> list[Lane]:
        lanes = self.record.lanes if self._record_alive() else []
        return [lane for lane in lanes if lane.idle and not lane.returned]

    def _registering_lanes(self) -> list[Lane]:
        return [lane for lane in self._idle_lanes() if len(lane.registered) == 1]

    def _lost_lanes(self) -> list[Lane]:
        return [
            lane
            for lane in self.record.lanes
            if not lane.ended and lane.permit and lane.permit.lease_health.lost.is_set()
        ]

    def _supervisor_free(self) -> bool:
        supervisor = self.record.supervisor
        return self._record_alive() and (supervisor is None or supervisor.state == "done")

    def _can_open_lane(self) -> bool:
        lanes = self.record.lanes
        return (
            self._record_alive()
            and not self.record.cancelled
            and sum(not lane.ended for lane in lanes) < _MAX_LANES
        )

    def _open_registered_lane(self) -> Lane | None:
        """A lane that runs, with no fault, to its first command and registers a process."""
        lane = self.start_lane()
        self.settled(lane.worker)
        if lane.idle:
            self.command_lane(lane, "register")
            self.settled(lane.worker)
        return lane if lane in self._registering_lanes() else None

    @precondition(lambda self: self._can_open_lane())
    @rule(settle=st.booleans())
    def open_lane(self, settle: bool) -> None:
        """Open a lane, and with *settle* run it, with no fault, to its first command."""
        self.settled(self.start_lane().worker, settle)

    @precondition(lambda self: bool(self._idle_lanes()))
    @rule(which=st.integers(0, 99), name=st.sampled_from(_COMMANDS), settle=st.booleans())
    def command_a_lane(self, which: int, name: str, settle: bool) -> None:
        idle = self._idle_lanes()
        lane = idle[which % len(idle)]
        self.command_lane(lane, name)
        self.settled(lane.worker, settle)

    def settled(self, worker: Worker | None, settle: bool = True) -> None:
        """With *settle*, run *worker* without faults to its next command or its end, or until
        it waits (for a lock, or for admission, which may never come): the rules' steps are few."""
        for _ in range(_SETTLE_STEPS if settle else 0):
            if worker is None or worker.state != "parked" or worker.pending is None:
                return
            if worker.pending[0] in (*LOCK_WAIT_KINDS, "sleep"):
                return
            self.scheduler.grant(worker)

    @precondition(lambda self: self._supervisor_free() and bool(self._lost_lanes()))
    @rule()
    def recover_lost_children(self) -> None:
        """The supervisor's recovery pass, once a lane's lease is lost."""
        self.start_supervisor("recover")

    @precondition(lambda self: self._supervisor_free() and not self.record.cancelled)
    @rule(pick=st.integers(0, _RARE))
    def cancel_record(self, pick: int) -> None:
        """The supervisor's cancellation pass (rare: it ends admission for good)."""
        if pick == 0:
            self.start_supervisor("cancel")

    @rule(seconds=st.integers(1, 61), pick=st.integers(0, 2 * _RARE))
    def advance_clock(self, seconds: int, pick: int) -> None:
        """Time passes, but a lane's lease should usually outlive the schedule."""
        if pick == 0:
            self.world.clock += seconds

    @precondition(lambda self: bool(self._registering_lanes()) or self._can_open_lane())
    @rule(which=st.integers(0, 99), lapse=st.booleans(), lead=st.integers(0, 2))
    def contend_record(self, which: int, lapse: bool, lead: int) -> None:
        """A lane unregisters its last process, while every reaper and the supervisor recover it.

        With *lapse* the lane's lease has run out. The lane takes *lead* steps, then the
        recoveries run to their ends: the lane's record write meets a recovery that began
        before it and finished within it, at a different step each time.
        """
        lanes = self._registering_lanes() or [self._open_registered_lane()]
        lane = lanes[which % len(lanes)]
        if lane is None:
            return
        if lapse and lane.permit is not None:
            self.record.store.begin_token_recovery(lane.permit.token)
        self.command_lane(lane, "unregister")
        assert lane.worker is not None
        for _ in range(lead):
            if lane.worker.state == "parked":
                self.scheduler.grant(lane.worker)
        recoveries = [
            self.start_operation(actor, "reap", job_slots.ROLE_INTERACTIVE, 0)
            for actor in self._idle()
        ]
        if self._supervisor_free():
            recoveries.append(self.start_supervisor("recover"))
        for worker in recoveries:
            self.settled(worker)

    @rule(pick=st.integers(0, _RARE), recycle=st.booleans())
    def crash_record(self, pick: int, recycle: bool) -> None:
        """R dies (rarely: its lanes and supervisor go with it), and its PID may start a new
        process at once; or else a dead R restarts."""
        if pick != 0:
            return
        if self._record_alive():
            self.scheduler.kill_and_wait(self.record)
        if recycle or not self._record_alive():
            self.record.restart()

    # ------------------------------------------------------------- checks

    def _owner_of(self, pid: int) -> Actor:
        if pid == self.record.pid:
            return self.record
        assert FIRST_ACTOR_PID <= pid < FIRST_ACTOR_PID + _RECORD_INDEX, (
            f"an entry names PID {pid}, which no simulated process has"
        )
        return super()._owner_of(pid)

    def _reserved_mb(self, payload: dict[str, Any]) -> float:
        memory = payload.get("memory")
        reserved = memory.get("reservation_mb") if isinstance(memory, dict) else None
        return float(reserved) if isinstance(reserved, int | float) else 0.0

    def _check_one_holder_per_slot(self) -> None:
        holders = [
            payload
            for name, payload in self.read_entries().items()
            if name.startswith("h-") and payload is not None
        ]
        reserved = sum(map(self._reserved_mb, holders))
        # A scenario's claims may carry a larger Memory Budget than the machine's own.
        budgets = (p["memory"]["budget_mb"] for p in holders if p.get("memory"))
        budget = min(budgets, default=_CLAIM.budget_mb)
        assert reserved <= budget, f"I1: holders reserve {reserved} MB of {budget} MB"

    def _begin_checks(self) -> None:
        self._step_reads = {}  # the checks of one step read the directories once between them

    def _end_checks(self) -> None:
        self._step_reads = None

    def _read_once(self, key: str, read: Callable[[], Any]) -> Any:
        if self._step_reads is None:
            return read()
        if key not in self._step_reads:
            self._step_reads[key] = read()
        return self._step_reads[key]

    def read_entries(self) -> dict[str, dict[str, Any] | None]:
        return self._read_once("entries", super().read_entries)

    def _step_records(self) -> dict[str, dict[str, Any] | None]:
        """Execution ID -> record payload (None when unreadable), read around the scheduler."""
        return self._read_once("records", self._read_records)

    def _read_records(self) -> dict[str, dict[str, Any] | None]:
        root = booley_dir_parts.EXECUTIONS.under(self.booley_real)
        directories = sorted(root.iterdir()) if root.is_dir() else []
        return {path.name: self.read_payload(path / "record.json") for path in directories}

    @staticmethod
    def _is_terminal_record(record: dict[str, Any] | None) -> bool:
        return (
            record is not None
            and record.get("state") == "terminal"
            and record.get("tree_terminal") is True
        )

    def _check_terminal_records(self) -> None:
        for execution_id, record in self._step_records().items():
            if self._is_terminal_record(record):
                self._terminal_ids.add(execution_id)
            elif record is not None and execution_id in self._terminal_ids:
                raise AssertionError(
                    f"I6: the record of {execution_id} was terminal and reads {record.get('state')!r}"
                )

    def _check_execution_entries(self) -> None:
        records = self._step_records()
        for name, payload in self.read_entries().items():
            fields = _fields(name)
            if payload is None or fields is None or payload.get("owner_kind") != "execution":
                continue
            execution_id = str(payload.get("execution_id"))
            owner = self._owner_of(fields[1])
            in_use = self._execution_in_use(owner, execution_id)
            recoverable = (
                self._is_terminal_record(records.get(execution_id))
                or self._recoverable(owner, fields[0], payload)
                or payload.get("lease_state") == job_slots.LEASE_CANCELLING
            )
            assert in_use or recoverable, (
                f"I7: {name} of {execution_id} is neither in use nor recoverable: "
                f"record {records.get(execution_id)}"
            )

    def _execution_in_use(self, owner: Actor, execution_id: str) -> bool:
        if owner is not self.record or self.record.killed:
            return False
        if execution_id == _PARENT_EXECUTION:
            return True  # R's Flow claim
        return any(
            lane.execution_id == execution_id and not lane.ended for lane in self.record.lanes
        )

    def _is_flow_claim(self, payload: dict[str, Any]) -> bool:
        return payload.get("execution_id") == _PARENT_EXECUTION and not self.record.killed

    def _budget_is_full(self, entries: dict[str, dict[str, Any] | None]) -> bool:
        reserved = sum(
            self._reserved_mb(payload)
            for name, payload in entries.items()
            if name.startswith("h-") and payload is not None
        )
        return _CLAIM.budget_mb - reserved < _CLAIM.reservation_mb

    # ------------------------------------------------------------ teardown

    def _wind_down(self) -> None:
        """Cancel the record, close its lanes, drain, then judge S and S2."""
        if self._record_alive():
            # First: a lane still waiting for admission stops only once the record is cancelled.
            self.start_supervisor("cancel")
            self._close_lanes()
        super()._wind_down()
        self._check_executions_recovered()

    def _close_lanes(self) -> None:
        for _ in range(4 * _MAX_LANES * (_MAX_REGISTERED + 2)):
            # Idle lanes first: a drain cannot end the waits that depend on them.
            for lane in self._idle_lanes():
                assert lane.worker is not None
                self.scheduler.command(lane.worker, "unregister" if lane.registered else "close")
            self.scheduler.drain(until_idle=True)
            if not self._idle_lanes():
                return
        raise AssertionError("lanes did not close")

    def _check_executions_recovered(self) -> None:
        """Two reaps leave no execution-owned entry: recovery happened, whatever the record says."""
        reaper = next((actor for actor in self.actors if not actor.killed), None)
        if reaper is None and self._record_alive():
            reaper = self.record
        if reaper is None:
            return
        for _ in range(2):
            with contextlib.suppress(ActorKilled):
                reaper.store.reap(CLASS_MEMORY)
        left = [
            name
            for name, payload in self.read_entries().items()
            if payload is not None
            and payload.get("owner_kind") == "execution"
            and not self._is_flow_claim(payload)
        ]
        assert not left, f"S2: execution-owned entries survive two reaps: {left}"


def _waits(worker: Worker) -> bool:
    return worker.pending is not None and worker.pending[0] in (*LOCK_WAIT_KINDS, "sleep")


def _flow_holds(machine: LaneStepMachine) -> bool:
    return any(
        name.startswith("h-") and payload and payload.get("execution_id") == _PARENT_EXECUTION
        for name, payload in machine.read_entries().items()
    )


def _holders(machine: LaneStepMachine) -> int:
    return sum(name.startswith("h-") for name in machine.read_entries())


# ------------------------------------------------------------------ fixtures


@pytest.fixture(autouse=True)
def _no_inherited_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    """``submit`` links no inherited execution, whatever environment the suite runs in."""
    monkeypatch.delenv(job_slots.RUNTIME_EXECUTION_ENV, raising=False)


@pytest.fixture(autouse=True)
def _stepped_record_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The execution record's file-lock wait is a scheduling point of the thread's scheduler."""
    monkeypatch.setattr(execution_records, "wait_for_file_lock", stepped_file_lock_wait)


@pytest.fixture
def build_machine(tmp_path: Path) -> Iterator[Callable[[], LaneStepMachine]]:
    """Builds the machine inside the test body and tears it down, with its threads, afterwards."""
    built: list[LaneStepMachine] = []

    def build() -> LaneStepMachine:
        built.append(LaneStepMachine(tmp_path))
        return built[-1]

    yield build
    for machine in reversed(built):
        machine.teardown()


# --------------------------------------------------------------------- tests


def _run_lane_to_idle(machine: LaneStepMachine, lane: Lane) -> None:
    machine.settled(lane.worker)
    assert lane.idle, f"{lane.label} did not reach its first command: {lane.outcome!r}"


def _execution_claims(machine: LaneStepMachine) -> list[dict[str, Any]]:
    payloads = (payload for payload in machine.read_entries().values() if payload is not None)
    return [payload for payload in payloads if payload.get("owner_kind") == "execution"]


def _queue_lane(machine: LaneStepMachine) -> tuple[Lane, Worker]:
    """Two standalone holders fill the budget, so a new lane waits at its admission poll."""
    for actor in machine.actors[:2]:
        for op in ("submit", "refresh"):
            machine.scheduler.finish(machine.start_operation(actor, op, ROLE_INTERACTIVE, 0))
    lane = machine.start_lane()
    machine.settled(lane.worker)
    assert lane.worker is not None and lane.worker.pending == ("sleep", "")
    return lane, lane.worker


def _lane_record(machine: LaneStepMachine, lane: Lane) -> dict[str, Any]:
    assert lane.execution_id is not None
    record = execution_paths(lane.execution_id, booley_dir=machine.booley_real).record
    payload = machine.read_payload(record)
    assert payload is not None
    return payload


def test_execution_record_checks_run_after_every_step(
    build_machine: Callable[[], LaneStepMachine],
) -> None:
    # I6: a record read terminal and then waiting again.
    machine = build_machine()
    lane = machine.start_lane()
    _run_lane_to_idle(machine, lane)
    assert lane.execution_id is not None
    record = execution_paths(lane.execution_id, booley_dir=machine.booley_real).record
    waiting = record.read_bytes()
    reaper = machine.start_operation(machine.actors[1], "reap", job_slots.ROLE_INTERACTIVE, 0)
    record.write_bytes(
        waiting.replace(b'"state": "waiting"', b'"state": "terminal"').replace(
            b'"tree_terminal": false', b'"tree_terminal": true'
        )
    )
    machine.scheduler.grant(reaper)
    record.write_bytes(waiting)
    with pytest.raises(AssertionError, match="I6"):
        machine.scheduler.grant(reaper)

    # I7: an execution-owned entry of no lane, with a live owner, a live lease and a waiting record.
    machine = build_machine()
    reaper = machine.start_operation(machine.actors[1], "reap", job_slots.ROLE_INTERACTIVE, 0)
    identity = machine.world.capture_identity(machine.record.pid)
    assert identity is not None
    db_path = admission_db.slots_db_path(machine._slots_real)
    with admission_db.open_write(db_path) as conn:
        admission_db.ensure_claims_schema(conn, db_path)
        conn.execute(
            "INSERT INTO claims ("
            "lease_id, job_class, state, priority, seq, pid, entry_n, role, argv_json, "
            "created_at, promoted_at, timeout_s, schema_version, execution_id, owner_kind, "
            "lease_state, lease_generation, owner_pid, owner_identity_kind, "
            "owner_identity_scope, owner_start_token, budget_mb, reservation_mb, run_alone, "
            "seats_json, unmeasured, queue_reason, job_json, admitted"
            ") VALUES ("
            "'orphan-i7', 'memory', 'holding', 0, 99, ?, 1, 'interactive', '[]', "
            "'2026-10-08T10:00:00Z', '2026-10-08T10:00:00Z', NULL, ?, ?, 'execution', "
            "'active', 0, ?, ?, ?, ?, 2.0, 1.0, 0, '{}', NULL, NULL, NULL, 99"
            ")",
            (
                machine.record.pid,
                job_slots.SLOT_SCHEMA_VERSION,
                "b" * 32,
                identity.pid,
                identity.identity_kind,
                identity.identity_scope,
                str(identity.start_token),
            ),
        )
    with pytest.raises(AssertionError, match="I7"):
        machine.scheduler.grant(reaper)

    # S2: recovery refuses an execution whose context names another one, and leaves its entry.
    machine = build_machine()
    lane = machine.start_lane()
    _run_lane_to_idle(machine, lane)
    assert lane.execution_id is not None
    context = execution_paths(lane.execution_id, booley_dir=machine.booley_real).context
    context.write_bytes(context.read_bytes().replace(lane.execution_id.encode(), b"c" * 32))
    machine.scheduler.kill_and_wait(machine.record)
    with pytest.raises(AssertionError, match="S2"):
        machine.teardown()


def test_lock_waiters_let_the_holder_run(build_machine: Callable[[], LaneStepMachine]) -> None:
    machine = build_machine()
    lane = machine.start_lane()
    assert lane.worker is not None
    _run_lane_to_idle(machine, lane)
    assert lane.permit is not None
    # A lost lease keeps the lane from confirming it, so the supervisor may recover it.
    lane.permit.lease_health.lost.set()
    machine.scheduler.command(lane.worker, "close")
    _step_until(machine, lane.worker, "open_write", "record.lock")  # inside mark_terminal's lock
    supervisor = machine.start_supervisor("recover")
    for _ in range(50):
        machine._run_to_visible(supervisor)
        if supervisor.pending is not None and supervisor.pending[0] == "wait":
            break
    assert supervisor.pending is not None and supervisor.pending[0] == "wait"
    machine.scheduler.drain()
    assert lane.ended
    assert supervisor.state == "done"


def test_a_cancel_withdraws_a_queued_lane_claim(
    build_machine: Callable[[], LaneStepMachine],
) -> None:
    machine = build_machine()
    lane, worker = _queue_lane(machine)
    machine.scheduler.finish(machine.start_supervisor("cancel"))
    machine.scheduler.finish(worker)
    assert lane.permit is None and isinstance(lane.outcome, ClaimLostError)
    assert not [name for name in machine.read_entries() if name.startswith("w-")]


def test_a_cancel_after_a_waiting_lane_is_promoted_retires_it_as_an_abort(
    build_machine: Callable[[], LaneStepMachine],
) -> None:
    machine = build_machine()
    lane, worker = _queue_lane(machine)
    release = machine.start_operation(machine.actors[0], "release", ROLE_INTERACTIVE, 0)
    machine.scheduler.finish(release)
    machine.scheduler.finish(worker)  # promoted, it runs to its first command
    assert lane.idle and lane.permit is not None
    machine.scheduler.finish(machine.start_supervisor("cancel"))
    machine.command_lane(lane, "close")  # then the lane confirms its lease
    machine.scheduler.finish(worker)
    assert isinstance(lane.outcome, ClaimAbortedError) and "cancellation" in str(lane.outcome)
    assert not lane.permit.lease_health.lost.is_set()
    assert _lane_record(machine, lane)["terminal_cause"] == "orphan_recovered"
    assert [claim["execution_id"] for claim in _execution_claims(machine)] == [_PARENT_EXECUTION]


def test_the_scheduler_starts_only_its_bounded_lane_threads(
    build_machine: Callable[[], LaneStepMachine],
) -> None:
    machine = build_machine()
    manifest = _named_manifest(("alpha", "beta", "gamma", "delta"))
    machine.record.open_capacity(manifest=manifest, lanes=3)
    run, _ = machine.start_idle(2)
    # The third lane is alive too, waiting for room in the budget.
    machine.run_lanes(
        run, lambda: any(w.pending == ("sleep", "") for w in run.lane_workers(machine.scheduler))
    )
    machine._close_lanes()
    threads = sorted(thread_name(w) for w in run.lane_workers(machine.scheduler))
    assert threads == ["booley-record-child-1", "booley-record-child-2", "booley-record-outer"]
    assert run.worker is not None and run.worker.state == "done" and run.error is None


def test_a_lane_past_the_cancel_deadline_holds_the_outer_slot_within_lanes(
    build_machine: Callable[[], LaneStepMachine],
) -> None:
    machine = build_machine()
    cancelled = threading.Event()
    machine.record.open_capacity(timeout=1.0, cancellation=cancelled.is_set)
    earlier = set(threading.enumerate())
    run, (alpha, beta) = machine.start_idle(2)
    cancelled.set()
    held = [_holders(machine)]
    machine.close_item(run, alpha)  # beta ignores the cancellation
    machine.supervise(run)
    machine.world.advance(1.0)
    machine.supervise(run)
    assert isinstance(run.error, SimulationRecordSchedulingError)
    assert "bounded shutdown" in str(run.error)
    assert beta.work_item_id in recovery_of(run.store).interrupted
    assert _flow_holds(machine)  # past the endpoint's release
    # The cancellation recovered beta's claim, so A and B fit beside the Flow's; C does not.
    for actor in machine.actors:
        for op in ("submit", "refresh"):
            machine.scheduler.finish(machine.start_operation(actor, op, ROLE_INTERACTIVE, 0))
    first, second, third = (actor.tokens[0] for actor in machine.actors)
    assert first.is_holder and second.is_holder and not third.is_holder
    assert _flow_holds(machine) and max(*held, _holders(machine)) <= _MAX_LANES + 1
    alive = {
        t.name for t in set(threading.enumerate()) - earlier if t.name.startswith("booley-record-")
    }
    assert beta.worker is not None and beta.worker.thread is not None
    assert alive == {beta.worker.thread.name, "booley-record-process-cancellation"}
    machine.command_lane(beta, "close")
    machine.scheduler.drain(until_idle=True)
    assert not _flow_holds(machine)
    for actor, op in zip(machine.actors, ("release", "refresh", "refresh"), strict=True):
        machine.scheduler.finish(machine.start_operation(actor, op, ROLE_INTERACTIVE, 0))
    assert third.is_holder
    for actor in machine.actors[1:]:
        machine.scheduler.finish(machine.start_operation(actor, "release", ROLE_INTERACTIVE, 0))
    assert machine.read_entries() == {}


def test_a_failed_recovery_pass_still_holds_the_outer_slot_until_lanes_exit(
    build_machine: Callable[[], LaneStepMachine], monkeypatch: pytest.MonkeyPatch
) -> None:
    machine = build_machine()
    machine.record.open_capacity(timeout=1.0)
    run, _ = machine.start_idle(2)

    def failing_recovery() -> None:
        # The owner loop must survive a recovery error (for example a file error). Patched:
        # no public entry point makes a lost child's recovery write fail.
        raise OSError("recovery write failed")

    monkeypatch.setattr(machine.record.capacity, "recover_lost_children", failing_recovery)
    machine.supervise(run)
    machine.world.advance(1.0)
    machine.supervise(run)
    assert isinstance(run.error, SimulationRecordSchedulingError)
    assert "bounded shutdown" in str(run.error)
    assert _flow_holds(machine)  # past the endpoint's release
    machine._close_lanes()
    assert machine.read_entries() == {}


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [("lease_lost", "lease lost"), ("token_missing", "Memory Reservation missing")],
    ids=["lease_lost", "token_missing"],
)
def test_the_outer_lane_names_the_lost_slot(
    build_machine: Callable[[], LaneStepMachine], scenario: str, reason: str
) -> None:
    machine = build_machine()
    token = machine.record.flow_token
    assert token is not None
    cause = endpoint_admission._admission_cancellation_cause(machine.record.store, token)
    machine.record.open_capacity(
        lanes=1, cancellation=lambda: cause() is not None, cause=cause, claim=lambda _item: None
    )
    messages: list[str] = []

    def publish(_lane: Lane) -> None:
        try:
            coordinator.raise_if_cancelled_before_publication()
        except SimulationRecordCapacityError as exc:
            messages.append(str(exc))

    items = machine.record.manifest.document["work_items"][:1]
    run, (item,) = machine.start_idle(1, items=items, finish=publish)
    if scenario == "lease_lost":
        token.lease_health.lost.set()
    else:
        job_slots.SlotStore(machine._slots_real).release(token)  # as a reaper would
    machine.supervise(run)  # its argument-less cancel_waiters must not mask the cause
    machine.close_item(run, item)
    (message,) = messages
    assert "outer lane" in message and reason in message and token.path.name in message
    machine.scheduler.drain()
    assert scenario == "lease_lost" or job_slots.SlotStore(machine._slots_real).token_absent(token)


def test_normal_work_runtime_does_not_consume_the_shutdown_budget(
    build_machine: Callable[[], LaneStepMachine],
) -> None:
    machine = build_machine()
    machine.record.open_capacity(timeout=0.01)
    run, _ = machine.start_idle(2)
    machine.world.advance(0.04)
    machine.supervise(run, passes=2)
    assert run.worker is not None and run.worker.state == "parked"  # still supervising
    machine._close_lanes()
    assert run.worker is not None and run.worker.state == "done" and run.error is None


def _end_run(machine: LaneStepMachine, run: ScheduledRun) -> None:
    """Run what is left of *run*, its supervisor included, to the end."""
    machine.scheduler.drain(until_idle=True)
    assert run.worker is not None and run.worker.state == "done"


def _tick(machine: LaneStepMachine, lane: Lane) -> None:
    """One renewal tick of the lane's lease, which finds its entry gone."""
    assert lane.permit is not None
    record, token = machine.record, lane.permit.token
    tick = machine.scheduler.start(record, "tick", lambda: record.store.renew(token))
    machine.scheduler.finish(tick)
    assert token.lease_health.lost.is_set()


def test_equal_collision_keys_never_run_together(
    build_machine: Callable[[], LaneStepMachine],
) -> None:
    machine = build_machine()
    run = machine.run_scheduler(collision_key="same-run-dir")

    def collided() -> bool:
        waiting = ("lock_wait", "condition")
        blocked = any(w.pending == waiting for w in run.lane_workers(machine.scheduler))
        return len(machine._idle_lanes()) + blocked > 1

    machine.run_lanes(run, collided)
    (first,) = machine._idle_lanes()
    machine.command_lane(first, "close")
    machine.run_lanes(run, lambda: bool(machine._idle_lanes()))
    assert _lane_record(machine, first)["state"] == "terminal"
    (second,) = machine._idle_lanes()
    machine.close_item(run, second)
    _end_run(machine, run)
    assert run.error is None
    assert machine.read_entries() == {}


@pytest.mark.parametrize("first", ["first-started", "last-started"])
def test_overlapping_lanes_finish_in_the_chosen_order_and_leave_no_child_claim(
    build_machine: Callable[[], LaneStepMachine], first: str
) -> None:
    machine = build_machine()
    run, lanes = machine.start_idle(2)  # both items run at once
    chosen, other = lanes if first == "first-started" else reversed(lanes)
    machine.close_item(run, chosen)
    assert other.idle and _lane_record(machine, other)["state"] == "waiting"
    machine.close_item(run, other)
    _end_run(machine, run)
    assert run.error is None
    for lane in lanes:
        assert lane.execution_id is not None
        assert execution_paths(lane.execution_id, booley_dir=machine.booley_real).context.is_file()
        record = _lane_record(machine, lane)
        assert LaneStepMachine._is_terminal_record(record)
        assert record["terminal_cause"] == "completed"
    assert machine.read_entries() == {}


def _execute_pre_cancelled_coverage(tmp_path):
    from booley.flows.sim.record.coverage_execution import CoverageAggregateExecutor
    from tests.flows.sim.simulation_record_test_support import (
        _maximum_hook_selection_plan,
        _request,
    )

    plan, _ = _maximum_hook_selection_plan(("alpha",))
    store = SimulatorBundleStore(tmp_path / "coverage-cancel")
    publish_record(store.root, plan.manifest, tmp_path)
    request = _request(
        store, plan.manifest, plan.manifest.document["work_items"][0], tmp_path, invocation=1
    )

    def must_not_spawn(*_args):
        pytest.fail("pre-cancelled coverage must not construct or spawn execution")

    executor = CoverageAggregateExecutor(plans={}, execution_factory=must_not_spawn)
    executor.prepare_attempt(request)
    try:
        executor.execute(request)
    except PreSimScopeStoppedError:
        assert not list(store.root.glob("**/pre-sim/*.json"))
        raise
    pytest.fail("actual coverage scope gate must raise PreSimScopeStoppedError")


@pytest.mark.parametrize("case", ["record_error", "coverage_scope_stop"])
def test_a_lane_that_lost_its_lease_keeps_its_own_terminal_cause(
    build_machine: Callable[[], LaneStepMachine],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
) -> None:
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path))  # for the coverage executor
    machine = build_machine()
    # Recovery never completes, so the terminal cause comes from the lane itself. Patched:
    # no public entry point makes a child's recovery fail.
    monkeypatch.setattr(ChildExecutionRegistry, "cancel", lambda _registry, _execution_id: False)
    losers: list[Lane] = []

    def finish(lane: Lane) -> None:
        if lane not in losers:
            return
        if case == "coverage_scope_stop":
            try:
                _execute_pre_cancelled_coverage(tmp_path)
            except PreSimScopeStoppedError as exc:
                raise SimulationRecordCapacityError("scope stopped") from exc
        raise SimulationRecordCapacityError("unrelated publication failure")

    run, (lost, other) = machine.start_idle(2, finish=finish)
    losers.append(lost)
    assert lost.permit is not None and other.worker is not None
    job_slots.SlotStore(machine._slots_real).release(lost.permit.token)  # as a reaper would
    _tick(machine, lost)
    machine.supervise(run)
    machine.close_item(run, lost)
    machine.command_lane(other, "close")
    machine.run_lanes(run, lambda: other.ended)
    _end_run(machine, run)
    assert isinstance(run.error, SimulationRecordCapacityError)
    cause = "lease_lost" if case == "coverage_scope_stop" else "record_error"
    assert _lane_record(machine, lost)["terminal_cause"] == cause
    assert _lane_record(machine, other)["terminal_cause"] == "completed"
    assert machine.read_entries() == {}


def test_a_child_token_left_after_terminal_proof_fails_the_record(
    build_machine: Callable[[], LaneStepMachine], monkeypatch: pytest.MonkeyPatch
) -> None:
    machine = build_machine()
    # Report every token still present, as if the lane's release never landed. Patched:
    # no public entry point leaves a released token behind.
    monkeypatch.setattr(machine.record.store, "token_absent", lambda _token: False)
    items = machine.record.manifest.document["work_items"][:1]
    run, (lane,) = machine.start_idle(1, items=items)
    machine.close_item(run, lane)
    _end_run(machine, run)
    assert isinstance(run.error, SimulationRecordCapacityError)
    assert "child token remained after terminal proof" in str(run.error)


@pytest.mark.parametrize("reaper", ["record", "other-process"])
def test_reaping_a_terminal_lane_token_is_not_a_lost_lease(
    build_machine: Callable[[], LaneStepMachine], reaper: str
) -> None:
    machine = build_machine()
    record = machine.record
    items = record.manifest.document["work_items"][:1]
    run, (lane,) = machine.start_idle(1, items=items)
    assert lane.worker is not None and lane.execution_id is not None
    machine.command_lane(lane, "close")
    while _lane_record(machine, lane)["state"] != "terminal":  # not yet released
        machine.scheduler.grant(lane.worker)
    if reaper == "record":
        reap = machine.scheduler.start(record, "reap", lambda: record.store.reap(CLASS_MEMORY))
    else:
        reap = machine.start_operation(machine.actors[0], "reap", ROLE_INTERACTIVE, 0)
    machine.scheduler.finish(reap)
    assert [c["execution_id"] for c in _execution_claims(machine)] == [_PARENT_EXECUTION]
    _tick(machine, lane)
    supervisor = run.worker
    assert supervisor is not None
    machine.scheduler.grant(supervisor)  # one pass, up to its end or a lock the lane holds
    while supervisor.pending is not None and supervisor.pending[0] not in LOCK_WAIT_KINDS:
        machine.scheduler.grant(supervisor)
    machine.run_lanes(run, lambda: lane.ended)
    _end_run(machine, run)
    assert run.error is None
    assert _lane_record(machine, lane)["terminal_cause"] == "completed"
    assert not execution_paths(lane.execution_id, booley_dir=machine.booley_real).cancel.exists()
    assert record.capacity.cancellation_cause() is None
    assert machine.read_entries() == {}


def test_a_cancel_during_promotion_retires_the_scheduled_lane_as_an_abort(
    build_machine: Callable[[], LaneStepMachine],
) -> None:
    machine = build_machine()
    cancelled = threading.Event()
    machine.record.open_capacity(cancellation=cancelled.is_set)
    claimant = machine.actors[0]
    for op in ("submit", "refresh"):
        machine.scheduler.finish(machine.start_operation(claimant, op, ROLE_INTERACTIVE, 0))
    run = machine.run_scheduler()

    def queued() -> list[Worker]:
        return [w for w in run.lane_workers(machine.scheduler) if w.pending == ("sleep", "")]

    machine.run_lanes(run, lambda: bool(queued() and machine._idle_lanes()))
    (waiting,) = queued()
    (held,) = machine._idle_lanes()
    # Each attempt is published before its claim queues, naming a lane that still waits.
    published = [item.active_attempt for item in recovery_of(run.store).items]
    lanes = machine.record.lanes
    assert sorted(d["child_execution_id"] for d in published) == sorted(
        str(lane.execution_id) for lane in lanes
    )
    for lane in lanes:
        assert lane.execution_id is not None
        assert execution_paths(lane.execution_id, booley_dir=machine.booley_real).context.is_file()
        assert _lane_record(machine, lane)["state"] == "waiting"
    machine.scheduler.finish(machine.start_operation(claimant, "release", ROLE_INTERACTIVE, 0))
    while _holders(machine) < 3:  # the Flow's, the held item's, then the promoted claim
        machine.scheduler.grant(waiting)
    cancelled.set()
    machine.supervise(run)
    machine.command_lane(held, "close")
    _end_run(machine, run)
    assert isinstance(run.error, (ClaimAbortedError, ClaimLostError)), repr(run.error)
    assert all(LaneStepMachine._is_terminal_record(_lane_record(machine, lane)) for lane in lanes)
    assert machine.read_entries() == {}


@pytest.mark.parametrize("waiter_state", ["queued", "promoted", "queued-after-build"])
def test_no_item_starts_after_an_item_failed(
    build_machine: Callable[[], LaneStepMachine], waiter_state: str
) -> None:
    """A failed item stops the record before its slot frees: a waiting item never starts."""
    machine = build_machine()
    if waiter_state == "queued-after-build":  # the first item builds under the Flow's claim
        claims: list[Any] = [None]
        machine.record.open_capacity(
            claim=lambda _item: claims.pop() if claims else _planned(_CLAIM)
        )
    claimant = machine.actors[0]
    for op in ("submit", "refresh"):  # holds one slot: one item runs, the other queues
        machine.scheduler.finish(machine.start_operation(claimant, op, ROLE_INTERACTIVE, 0))
    failing: list[Lane] = []
    run = machine.run_scheduler(finish=lambda lane: lane in failing and _raise_item_failed())

    def queued() -> list[Worker]:
        return [w for w in run.lane_workers(machine.scheduler) if w.pending == ("sleep", "")]

    machine.run_lanes(run, lambda: bool(queued() and machine._idle_lanes()))
    (waiting,) = queued()
    (held,) = machine._idle_lanes()
    (waiter,) = (lane for lane in machine.record.lanes if lane.worker is waiting)
    assert held.permit is not None and held.worker is not None
    if waiter_state == "promoted":  # granted its slot, it has not yet started its item
        machine.scheduler.finish(machine.start_operation(claimant, "release", ROLE_INTERACTIVE, 0))
        while _holders(machine) < 3:  # the Flow's, the held item's, then the promoted claim
            machine.scheduler.grant(waiting)
    failing.append(held)
    machine.command_lane(held, "close")
    while not machine.record.store.token_absent(held.permit.token):  # the failed slot frees
        machine.scheduler.grant(held.worker)
    for _ in range(DRAIN_STEP_CAP):  # then the waiting lane alone takes its turns
        if waiter.idle or waiting.pending is None or waiting.pending[0] in LOCK_WAIT_KINDS:
            break
        machine.scheduler.grant(waiting)
    assert not waiter.idle, "an item started after another item failed"
    _end_run(machine, run)
    assert isinstance(run.error, RuntimeError) and str(run.error) == "item failed"
    assert waiter.permit is None
    assert LaneStepMachine._is_terminal_record(_lane_record(machine, waiter))
    assert [claim["execution_id"] for claim in _execution_claims(machine)] == []


def _raise_item_failed() -> None:
    raise RuntimeError("item failed")


@pytest.mark.parametrize("lanes_in", ["main", "checkout"])  # "checkout": recorded before #5913
def test_resume_keeps_run_directories_of_an_unrecoverable_lane(
    build_machine: Callable[[], LaneStepMachine],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    lanes_in: str,
) -> None:
    """Resume recovers every lane first: one that cannot be proven terminal keeps all runs."""
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path))  # for the run directories' checkout
    machine = build_machine()
    run, (recoverable, unfinished) = machine.start_idle(2)
    machine.close_item(run, recoverable)
    machine.scheduler.kill_and_wait(machine.record)  # the crash leaves the other lane's execution
    assert _lane_record(machine, unfinished)["state"] == "waiting"
    attempts: dict[str, dict[str, object]] = {}
    runs: list[Path] = []
    for lane in (recoverable, unfinished):  # the recoverable lane's attempt comes first
        directory, attempts[lane.work_item_id] = _own_attempt_run_directory(
            tmp_path, run.store, lane.work_item_id, lane.execution_id
        )
        runs.append(directory)
    other = tmp_path / "other"  # holds no lanes
    other.mkdir()
    main_dir, checkout = (machine.booley_real, other)
    if lanes_in == "checkout":
        main_dir, checkout = checkout, main_dir
    with monkeypatch.context() as patch:
        # Patched: no public entry point makes a child's recovery fail.
        patch.setattr(ChildExecutionRegistry, "cancel", lambda _registry, _execution_id: False)
        with pytest.raises(SimulationRecordIntegrityError, match="recovery is incomplete"):
            recover_interrupted_attempts(
                machine.record.manifest, attempts, checkout, main_booley_dir=main_dir
            )
    assert all(directory.exists() for directory in runs)


def test_interleaved_lane_schedules(tmp_path: Path) -> None:
    selected = (
        EXPLORATORY_SETTINGS
        if os.environ.get("BOOLEY_HYPOTHESIS_EXPLORATORY") == "1"
        else LANE_PR_SETTINGS
    )
    run_state_machine_as_test(lambda: LaneStepMachine(tmp_path), settings=selected)


def test_atomic_write_json_keeps_its_temporary_file_beside_the_named_directory(
    tmp_path: Path,
) -> None:
    real = tmp_path / "real" / "sub"
    real.mkdir(parents=True)
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    target = tmp_path / "link" / ".." / "record.json"
    atomic_write_json(target, {"state": "waiting"})
    assert read_json(target) == {"state": "waiting"}
    assert [path.name for path in tmp_path.rglob(".record.json.*")] == []
