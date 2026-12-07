"""Tests for the shared on-disk slot store (ADR 0028 job admission).

The store is pure + injectable, so multi-process interleavings are simulated
deterministically: each simulated process is its own SlotStore over the same
directory, with its own fake PID, and the test controls which PIDs are
"alive" and what /proc reports for them.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

from booley.core import booley_dir as runtime_booley_dir
from booley.core.atomic_files import atomic_write_json
from booley.runtime import admission_db, execution_records, job_slots, resource_history
from booley.runtime.execution_records import (
    PROTOCOL_VERSION,
    RUNTIME_EXECUTION_ENV,
    execution_paths,
    read_json,
)
from booley.runtime.job_slots import CLASS_MEMORY, HOLDING, QUEUED, ROLE_INTERACTIVE, SlotStore
from booley.runtime.pid import DEAD, REUSED, RUNNING, UNKNOWN, ProcessIdentity, ProcessObservation
from tests.sharing_error_support import hold_opens
from tests.time_budget import hang_guard_s


class FakeWorld:
    """Shared liveness/clock oracle for a set of simulated processes."""

    def __init__(self):
        self.alive: dict[int, list[str] | None] = {}  # pid -> argv (None = unknown)
        self.clock = 1_000_000.0

    def is_pid_alive(self, pid: int) -> bool:
        return pid in self.alive

    def read_cmdline(self, pid: int) -> list[str] | None:
        return self.alive.get(pid)

    def now(self) -> float:
        return self.clock

    def capture_identity(self, pid: int) -> ProcessIdentity | None:
        if pid not in self.alive:
            return None
        return ProcessIdentity(pid, "fake", self._start_ticks(pid))

    def observe_identity(self, identity: ProcessIdentity) -> ProcessObservation:
        if identity.pid not in self.alive:
            return ProcessObservation(DEAD)
        current = self.capture_identity(identity.pid)
        state = RUNNING if current == identity else REUSED
        return ProcessObservation(state)

    def _start_ticks(self, pid: int) -> int:
        argv = self.alive[pid]
        text = "\0".join(argv) if argv is not None else "unknown"
        return sum((index + 1) * ord(character) for index, character in enumerate(text))


@pytest.fixture()
def world():
    return FakeWorld()


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    return tmp_path / "slots"


def verified_inheritance(monkeypatch, world: FakeWorld, ancestors: set[tuple[int, int]]) -> None:
    """Make the fake world's ancestry decide which owners inherit an execution ID.

    Patched because the default verifier asks the host's real process ancestry,
    which the fake world cannot reach.
    """
    monkeypatch.setattr(
        job_slots,
        "verify_inherited_execution_id",
        lambda raw, *, booley_dir, owner_pid: execution_records.verify_inherited_execution_id(
            raw,
            booley_dir=booley_dir,
            owner_pid=owner_pid,
            observe_identity=world.observe_identity,
            ancestor_check=lambda owner, ancestor: (owner, ancestor) in ancestors,
        ),
    )


@pytest.fixture()
def booley_dir_cache():
    """A fresh Booley Directory resolution before and after the test."""
    runtime_booley_dir.reset_cache()
    yield
    runtime_booley_dir.reset_cache()


_ONE_MIB_CLAIM = job_slots.MemoryClaim(budget_mb=1024, reservation_mb=1)
# One holder at a time: a second claim waits behind it.
_ALONE = job_slots.MemoryClaim(budget_mb=1024, run_alone=True)
# Two claims hold together; a third waits.
_HALF = job_slots.MemoryClaim(budget_mb=2, reservation_mb=1)


def make_store(
    root: Path, world: FakeWorld, *, sleep=None, capture_identity=None, getpid=None, recovery=None
) -> SlotStore:
    """A simulated process. Its lease gates name the process *getpid* returns (the real
    test process by default): a test that holds a lease gate while another store looks
    at it names a live PID of the world."""
    return SlotStore(
        root,
        is_pid_alive=world.is_pid_alive,
        read_cmdline=world.read_cmdline,
        now=world.now,
        sleep=sleep or (lambda _seconds: None),
        capture_identity=capture_identity or world.capture_identity,
        observe_identity=world.observe_identity,
        recovery=recovery or job_slots.SlotRecovery(recover_process_owner=lambda _identity: True),
        getpid=getpid or os.getpid,
    )


def make_execution_store(
    root: Path,
    world: FakeWorld,
    *,
    execution_terminal,
    cancellations: list[str],
    inherited_execution_verifier=None,
    sleep=None,
) -> SlotStore:
    kwargs = {}
    if inherited_execution_verifier is not None:
        kwargs["inherited_execution_verifier"] = inherited_execution_verifier
    return SlotStore(
        root,
        is_pid_alive=world.is_pid_alive,
        read_cmdline=world.read_cmdline,
        now=world.now,
        sleep=sleep or (lambda _seconds: None),
        capture_identity=world.capture_identity,
        observe_identity=world.observe_identity,
        recovery=job_slots.SlotRecovery(
            execution_is_terminal=execution_terminal,
            cancel_execution=cancellations.append,
            recover_execution=lambda _execution_id: False,
            recover_process_owner=lambda _identity: False,
        ),
        **kwargs,
    )


def spawn(world: FakeWorld, pid: int, argv: list[str] | None = None):
    world.alive[pid] = argv


def active_execution_record(supervisor: ProcessIdentity) -> dict:
    return {
        "schema_version": PROTOCOL_VERSION,
        "state": "running",
        "runtime_identity": supervisor.identity_scope,
        "supervisor": supervisor.to_payload(),
        "leader": None,
        "exit_code": None,
        "tree_terminal": False,
        "terminal_cause": None,
        "updated_at": "1970-01-01T00:00:00Z",
    }


class TestSingleProcess:
    def test_first_claim_holds_immediately(self, root, world):
        spawn(world, 100)
        store = make_store(root, world)
        tok = store.submit(CLASS_MEMORY, memory=_ALONE, pid=100, role=ROLE_INTERACTIVE)
        assert store.refresh(tok).state == HOLDING
        assert tok.is_holder

    def test_cancel_refuses_a_holder_token(self, root, world):
        spawn(world, 100)
        store = make_store(root, world)
        token = store.submit(CLASS_MEMORY, memory=_ALONE, pid=100)
        assert store.refresh(token).state == HOLDING

        assert store.cancel_waiter_token(token) is False
        assert store.token_absent(token) is False

    def test_promotion_never_reactivates_a_recovery_claimed_waiter(self, root, world):
        spawn(world, 100)
        store = make_execution_store(
            root, world, execution_terminal=lambda _execution_id: False, cancellations=[]
        )
        waiter = store.submit(CLASS_MEMORY, memory=_ALONE, pid=100, execution_id="e" * 32)
        copy = store.observe(CLASS_MEMORY)[1][0]
        assert store.begin_token_recovery(copy) is True

        assert store.refresh(waiter).state == QUEUED

        holders, waiters = store.observe(CLASS_MEMORY)
        assert holders == []
        assert [t.lease_state for t in waiters] == [job_slots.LEASE_CANCELLING]

    def test_queue_positions_are_zero_based_and_ordered(self, root, world):
        spawn(world, 100)
        store = make_store(root, world)
        toks = [store.submit(CLASS_MEMORY, memory=_ALONE, pid=100) for _ in range(3)]
        assert store.refresh(toks[0]).state == HOLDING
        assert store.refresh(toks[1]).position == 0
        assert store.refresh(toks[2]).position == 1


def test_racing_claims_admit_one_and_the_loser_follows(root, world):
    spawn(world, 100)
    spawn(world, 200)
    a = make_store(root, world)
    b = make_store(root, world)
    tok_a = a.submit(CLASS_MEMORY, memory=_ALONE, pid=100)
    tok_b = b.submit(CLASS_MEMORY, memory=_ALONE, pid=200)
    winner, loser, winner_store, loser_store = (
        (tok_a, tok_b, a, b) if a.refresh(tok_a).state == HOLDING else (tok_b, tok_a, b, a)
    )
    assert loser_store.refresh(loser).state == QUEUED
    assert winner_store.refresh(winner).state == HOLDING
    winner_store.release(winner)
    winner_store.release(winner)  # idempotent
    assert loser_store.refresh(loser).state == HOLDING


class TestGhostReaping:
    def test_expired_lease_claims_recovery_without_freeing_capacity(self, root, world):
        execution_id = "b" * 32
        terminal = False
        cancellations: list[str] = []
        spawn(world, 100)
        store = make_execution_store(
            root,
            world,
            execution_terminal=lambda _execution_id: terminal,
            cancellations=cancellations,
        )
        token = store.submit(
            CLASS_MEMORY, memory=_ALONE, pid=100, timeout_s=60.0, execution_id=execution_id
        )
        assert store.refresh(token).state == HOLDING
        world.clock += 60.0 + job_slots.DEADLINE_SLACK_SECONDS + 1

        assert store.reap(CLASS_MEMORY) == []
        holder = store.snapshot(CLASS_MEMORY)[0][0]
        assert holder.lease_state == job_slots.LEASE_CANCELLING
        assert cancellations == [execution_id]
        assert store.renew(token) is False
        assert token.lease_health.lost.is_set()
        store.release(token)
        assert store.token_absent(token) is False

        terminal = True
        store.release(token)
        assert store.token_absent(token) is True

    def test_execution_id_is_inherited_and_persisted(
        self, tmp_path, world, monkeypatch, booley_dir_cache
    ):
        execution_id = "c" * 32
        project = tmp_path / ".booley"
        root = project / "runtime" / "jobs" / "slots"
        spawn(world, 50)
        spawn(world, 100)
        supervisor = world.capture_identity(50)
        assert supervisor is not None
        atomic_write_json(
            execution_paths(execution_id, booley_dir=project).record,
            active_execution_record(supervisor),
        )
        monkeypatch.setenv("BOOLEY_DIR", str(project))
        monkeypatch.setenv("BOOLEY_RUNTIME_EXECUTION_ID", execution_id)
        verified_inheritance(monkeypatch, world, {(100, 50)})
        terminal = False
        cancellations: list[str] = []
        store = make_execution_store(
            root,
            world,
            execution_terminal=lambda _execution_id: terminal,
            cancellations=cancellations,
        )
        token = store.submit(CLASS_MEMORY, memory=_ALONE, pid=100)
        assert store.refresh(token).state == HOLDING

        holder = store.snapshot(CLASS_MEMORY)[0][0]
        assert holder.execution_id == execution_id
        assert holder.owner_kind == "execution"
        assert holder.lease_id

        del world.alive[100]
        assert store.reap(CLASS_MEMORY) == []
        assert cancellations == [execution_id]
        assert store.snapshot(CLASS_MEMORY)[0][0].lease_state == job_slots.LEASE_CANCELLING

        terminal = True
        assert store.reap(CLASS_MEMORY) == [token.path.name]

    def test_one_runtime_execution_can_own_multiple_job_leases(self, tmp_path, world, monkeypatch):
        execution_id = "e" * 32
        project = tmp_path / ".booley"
        root = project / "runtime" / "jobs" / "slots"
        monkeypatch.setenv("BOOLEY_RUNTIME_EXECUTION_ID", execution_id)
        spawn(world, 50)
        spawn(world, 100)
        supervisor = world.capture_identity(50)
        assert supervisor is not None
        atomic_write_json(
            execution_paths(execution_id, booley_dir=project).record,
            active_execution_record(supervisor),
        )
        store = make_execution_store(
            root,
            world,
            execution_terminal=lambda _execution_id: False,
            cancellations=[],
            inherited_execution_verifier=lambda raw, _root, pid: (
                execution_records.verify_inherited_execution_id(
                    raw,
                    booley_dir=project,
                    owner_pid=pid,
                    observe_identity=world.observe_identity,
                    ancestor_check=lambda owner, ancestor: (owner, ancestor) == (100, 50),
                )
            ),
        )

        first = store.submit(CLASS_MEMORY, pid=100, memory=_ONE_MIB_CLAIM)
        second = store.submit(CLASS_MEMORY, pid=100, memory=_ONE_MIB_CLAIM)
        assert store.refresh(first).state == HOLDING
        assert store.refresh(second).state == HOLDING

        holders = store.snapshot(CLASS_MEMORY)[0]
        assert {token.execution_id for token in holders} == {execution_id}
        assert len({token.lease_id for token in holders}) == 2

    @pytest.mark.parametrize(
        "case",
        ["foreign-project", "non-ancestor", "project-unresolvable", "noncanonical-root", "none"],
    )
    def test_inherited_execution_id_is_refused(
        self, tmp_path, world, monkeypatch, booley_dir_cache, case
    ):
        execution_id = "7" * 32
        project = tmp_path / "current" / ".booley"
        project.mkdir(parents=True)
        root = (
            tmp_path / "override-slots"
            if case == "noncanonical-root"
            else (project / "runtime" / "jobs" / "slots")
        )
        record_project = tmp_path / "foreign" / ".booley" if case == "foreign-project" else project
        record_project.parent.mkdir(exist_ok=True)
        spawn(world, 50, ["supervisor"])
        spawn(world, 100, ["owner"])
        spawn(world, 200, ["waiter"])
        supervisor = world.capture_identity(50)
        assert supervisor is not None
        atomic_write_json(
            execution_paths(execution_id, booley_dir=record_project).record,
            active_execution_record(supervisor),
        )
        if case == "project-unresolvable":
            monkeypatch.delenv("BOOLEY_DIR", raising=False)
        else:
            monkeypatch.setenv("BOOLEY_DIR", str(project))
        if case == "none":
            monkeypatch.delenv(RUNTIME_EXECUTION_ENV, raising=False)
        else:
            monkeypatch.setenv(RUNTIME_EXECUTION_ENV, execution_id)
        # Ancestry holds for every case but the owner that is no descendant.
        verified_inheritance(monkeypatch, world, set() if case == "non-ancestor" else {(100, 50)})
        if case == "project-unresolvable":
            # No file-level setup makes project resolution fail; the patch is the only route.

            def fail_project_resolution(_start=None, *, cache_result=True):
                del cache_result
                raise RuntimeError("project unavailable")

            monkeypatch.setattr(runtime_booley_dir, "resolve_booley_dir", fail_project_resolution)
        cancellations: list[str] = []
        store = make_store(
            root,
            world,
            recovery=job_slots.SlotRecovery(
                execution_is_terminal=lambda _execution_id: False,
                cancel_execution=cancellations.append,
                recover_execution=lambda _execution_id: False,
                recover_process_owner=lambda _identity: True,
            ),
        )
        owner = store.submit(CLASS_MEMORY, memory=_ALONE, pid=100, argv=["owner"])
        assert store.refresh(owner).state == HOLDING
        waiter = store.submit(CLASS_MEMORY, memory=_ALONE, pid=200, argv=["waiter"])
        assert store.refresh(waiter).state == QUEUED

        assert owner.execution_id is None
        assert owner.owner_kind == "process"
        del world.alive[100]
        assert store.refresh(waiter).state == HOLDING
        assert store.token_absent(owner) is True
        assert cancellations == []

    @pytest.mark.skipif(sys.platform != "linux", reason="recovery scans Linux /proc")
    @pytest.mark.parametrize("owner", ["execution-missing", "execution-unrecoverable", "process"])
    def test_expired_lease_recovers_only_its_owner(
        self, tmp_path, monkeypatch, booley_dir_cache, owner
    ):
        project = tmp_path / ".booley"
        project.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(project))
        execution = owner != "process"
        # Unique: real recovery signals every host process carrying this ID (xdist workers too).
        execution_id = uuid.uuid4().hex
        clean_env = {
            key: value for key, value in os.environ.items() if key != RUNTIME_EXECUTION_ENV
        }
        sleeper = [sys.executable, "-c", "import time; time.sleep(120)"]
        process = subprocess.Popen(
            sleeper,
            env={**clean_env, RUNTIME_EXECUTION_ENV: execution_id} if execution else clean_env,
        )
        unrelated = subprocess.Popen(sleeper, env=clean_env)
        slots_root = project / "runtime" / "jobs" / "slots"
        store = SlotStore(slots_root)
        claim = (
            {"execution_id": execution_id, "timeout_s": 1.0} if execution else {"timeout_s": 1.0}
        )
        token = store.submit(CLASS_MEMORY, memory=_ALONE, pid=process.pid, **claim)
        assert store.refresh(token).state == HOLDING
        paths = execution_paths(execution_id, booley_dir=project)
        if owner == "execution-unrecoverable":
            atomic_write_json(
                paths.record,
                {
                    "schema_version": PROTOCOL_VERSION,
                    "state": "unrecoverable",
                    "tree_terminal": False,
                },
            )
        edit_entry(slots_root, token, promoted_at="1970-01-01T00:00:00Z")
        try:
            assert store.reap(CLASS_MEMORY) == [token.path.name]
            assert process.wait(timeout=hang_guard_s()) != 0
            assert unrelated.poll() is None
            if execution:
                terminal = read_json(paths.record)
                assert terminal["state"] == "terminal"
                assert terminal["tree_terminal"] is True
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=hang_guard_s())
            unrelated.kill()
            unrelated.wait(timeout=hang_guard_s())


class TestAcquire:
    def test_acquire_blocks_until_slot_frees(self, root, world):
        spawn(world, 100)
        spawn(world, 200)
        a = make_store(root, world)
        holder = a.submit(CLASS_MEMORY, memory=_ALONE, pid=100)
        assert a.refresh(holder).state == HOLDING

        positions: list[int] = []
        released = {"done": False}

        def sleep_then_release(_seconds):
            if not released["done"]:
                a.release(holder)
                released["done"] = True

        b = make_store(root, world, sleep=sleep_then_release)
        tok = b.acquire(
            CLASS_MEMORY, memory=_ALONE, pid=200, poll_interval=0.01, on_queued=positions.append
        )
        assert tok.is_holder
        assert positions == [0]

    def test_narration_repeats_while_position_is_unchanged(self, root, world):
        """A stuck queue must keep saying so, not narrate once and go quiet (F-27)."""
        spawn(world, 100)
        spawn(world, 200)
        a = make_store(root, world)
        holder = a.submit(CLASS_MEMORY, memory=_ALONE, pid=100)
        assert a.refresh(holder).state == HOLDING

        positions: list[int] = []
        polls = {"n": 0}

        def tick(_seconds):
            polls["n"] += 1
            world.clock += 10  # 10s per poll
            a.renew(holder)
            if polls["n"] >= 8:  # 80s of waiting, then let it through
                a.release(holder)

        b = make_store(root, world, sleep=tick)
        b.acquire(
            CLASS_MEMORY,
            memory=_ALONE,
            pid=200,
            on_queued=positions.append,
            narrate_interval_s=30.0,
        )

        # Position never moved, so without the periodic repeat this would be [0].
        assert positions == [0, 0, 0]

    def test_acquire_raises_when_entry_is_cancelled(self, root, world):
        # A live waiter's entry only vanishes via deliberate cancellation
        # (booley_cancel); re-queueing would undo it, so acquire must raise.
        spawn(world, 100)
        a = make_store(root, world)
        with pytest.raises(job_slots.ClaimLostError):
            a.acquire(
                CLASS_MEMORY,
                memory=_ALONE,
                pid=100,
                poll_interval=0.01,
                on_submitted=a.cancel_waiter_token,
            )


class TestSnapshot:
    def test_snapshot_orders_holders_then_waiters(self, root, world):
        spawn(world, 100)
        store = make_store(root, world)
        holder = store.submit(CLASS_MEMORY, memory=_ALONE, pid=100, argv=["sim"])
        assert store.refresh(holder).state == HOLDING
        store.submit(CLASS_MEMORY, memory=_ALONE, pid=100, argv=["synth"], role="background")
        holders, waiters = store.snapshot(CLASS_MEMORY)
        assert [t.argv for t in holders] == [["sim"]]
        assert [t.argv for t in waiters] == [["synth"]]
        assert waiters[0].role == "background"


def edit_entry(slots_root: Path, token: job_slots.SlotToken, **changes: object) -> None:
    """Update columns of *token*'s row in SQLite ``claims`` directly."""
    db_path = admission_db.slots_db_path(slots_root)
    assignments = ", ".join(f"{column} = ?" for column in changes)
    with admission_db.open_write(db_path) as conn:
        conn.execute(
            f"UPDATE claims SET {assignments} WHERE lease_id = ?",
            (*changes.values(), token.lease_id),
        )


def _holder(store, world, **kwargs) -> job_slots.SlotToken:
    token = store.submit(CLASS_MEMORY, memory=_ALONE, pid=100, **kwargs)
    store.refresh(token)
    return token


def _dead_owner(**changes):
    """A holder whose process died, its row edited by *changes*."""

    def setup(store, world, root, _terminal):
        token = _holder(store, world)
        if changes:
            edit_entry(root, token, **changes)
        del world.alive[100]
        return token

    return setup


def _dead_execution_owner(store, world, _root, _terminal):
    token = _holder(store, world, execution_id="a" * 32)
    del world.alive[100]
    return token


def _dead_waiter(store, world, _root, _terminal):
    spawn(world, 200)
    holder = store.submit(CLASS_MEMORY, memory=_ALONE, pid=200)
    assert store.refresh(holder).state == HOLDING
    ghost = store.submit(CLASS_MEMORY, memory=_ALONE, pid=100)
    del world.alive[100]
    return ghost


def _recycled_pid(store, world, _root, _terminal):
    spawn(world, 100, ["python", "-m", "booley.flows.sim"])
    token = _holder(store, world, argv=["python", "-m", "booley.flows.sim"])
    world.alive[100] = ["sshd"]  # PID 100 is recycled by an unrelated process
    return token


def _unknown_cmdline(store, world, _root, _terminal):
    spawn(world, 100, None)  # /proc unavailable: cannot judge
    return _holder(store, world, argv=["python", "-m", "x"])


def _terminal_execution(store, world, _root, terminal):
    token = _holder(store, world, execution_id="b" * 32)
    terminal["value"] = True
    return token


def _holder_past_work_deadline(store, world, _root, _terminal):
    token = _holder(store, world, timeout_s=60.0)
    world.clock += 60.0 + job_slots.DEADLINE_SLACK_SECONDS + 1
    return token


FUTURE_SCHEMA = job_slots.SLOT_SCHEMA_VERSION + 1

# id: (setup, reaped, executions cancelled). A reap removes an entry only when its
# owner is provably gone; every other row survives it.
REAP_ROWS = {
    "live-holder": (lambda store, world, _r, _t: _holder(store, world), False, []),
    "dead-process-owner": (_dead_owner(), True, []),
    "dead-waiter": (_dead_waiter, True, []),
    "recycled-pid-argv": (_recycled_pid, True, []),
    "unknown-cmdline": (_unknown_cmdline, False, []),
    "dead-owner-recovery-fails": (_dead_execution_owner, False, ["a" * 32]),
    "terminal-execution": (_terminal_execution, True, []),
    "execution-without-id": (_dead_owner(owner_kind="execution", execution_id=None), False, []),
    "future-schema": (_dead_owner(schema_version=FUTURE_SCHEMA), False, []),
    "holder-past-work-deadline-recovery-fails": (_holder_past_work_deadline, False, []),
}


@pytest.mark.parametrize("row", sorted(REAP_ROWS))
def test_reap_removes_only_provably_stale_entries(root, world, row):
    setup, reaped, cancelled = REAP_ROWS[row]
    spawn(world, 100)
    terminal = {"value": False}
    cancellations: list[str] = []
    store = make_execution_store(
        root,
        world,
        execution_terminal=lambda _execution_id: terminal["value"],
        cancellations=cancellations,
    )
    token = setup(store, world, root, terminal)

    assert store.reap(CLASS_MEMORY) == ([token.path.name] if reaped else [])
    assert store.token_absent(token) is reaped
    assert cancellations == cancelled


@pytest.mark.parametrize("broken", ["directory", "bytes"])
def test_job_budget_config_read_failure(tmp_path, monkeypatch, caplog, booley_dir_cache, broken):
    from booley.runtime import shared_infra

    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path))
    # private: the CWD config cache has no public reset; without this an earlier test's config answers.
    monkeypatch.setattr(shared_infra, "_TOML_CACHE", None)
    config = tmp_path / "booley.toml"
    if broken == "directory":
        config.mkdir()  # an OSError, not a missing file
        assert shared_infra.load_job_budget_config() == {}
        assert "Failed to load the shared Project job budget" in caplog.text
    else:
        config.write_bytes(b"\xff\xfe")  # not UTF-8: no handler turns it into a warning
        with pytest.raises(UnicodeDecodeError):
            shared_infra.load_job_budget_config()


class TestPromotionDeadline:
    """Holder deadlines anchor at PROMOTION, never at entry creation.

    Queue wait must not count against the run budget: an entry can
    legitimately queue for longer than its own timeout_s, and charging that
    wait would reap a live holder — freeing an occupied slot (overcommit).
    """

    def test_promotion_stamps_promoted_at(self, root, world):
        spawn(world, 100)
        store = make_store(root, world)
        tok = store.submit(CLASS_MEMORY, memory=_ALONE, pid=100, timeout_s=100)
        assert tok.promoted_at is None
        assert store.refresh(tok).state == HOLDING
        assert tok.promoted_at is not None
        # The stamp is durable: another store instance reads it back.
        reader = make_store(root, world)
        holders, _waiters = reader.snapshot(CLASS_MEMORY)
        assert holders[0].promoted_at == tok.promoted_at

    def test_queue_wait_does_not_count_against_holder_deadline(self, root, world):
        spawn(world, 100)
        spawn(world, 200)
        store = make_store(root, world)
        holder = store.submit(CLASS_MEMORY, memory=_ALONE, pid=100)
        assert store.refresh(holder).state == HOLDING
        waiter = store.submit(CLASS_MEMORY, memory=_ALONE, pid=200, timeout_s=100)
        assert store.refresh(waiter).state == QUEUED

        # Queue far past the waiter's own budget + slack: waiters have no
        # deadline, and the wait must not pre-charge the future holder.
        world.clock += 1_000
        assert store.reap(CLASS_MEMORY) == []
        store.release(holder)
        assert store.refresh(waiter).state == HOLDING

        # Freshly promoted: inside its (promotion-anchored) budget.
        world.clock += 100
        assert store.reap(CLASS_MEMORY) == []
        assert store.token_absent(waiter) is False

        # Now genuinely past promotion + budget + slack: reaped.
        world.clock += job_slots.DEADLINE_SLACK_SECONDS + 1
        assert store.reap(CLASS_MEMORY) == [waiter.path.name]


@pytest.mark.parametrize("failure", ["should-abort", "narration-raises"])
def test_failed_wait_withdraws_the_entry(root, world, failure):
    # Shutdown hook (the Runner's Ctrl+C path) or a narration hook blowing up: either must
    # withdraw our own entry, since a claim without a caller-held token is unreleasable
    # and, with the process alive, unreapable.
    spawn(world, 100)
    spawn(world, 200)
    store = make_store(root, world)
    holder = store.submit(CLASS_MEMORY, memory=_ALONE, pid=100)
    assert store.refresh(holder).state == HOLDING
    aborts = iter([False, True])

    def explode(_position):
        raise RuntimeError("narration boom")

    if failure == "should-abort":
        expected, kwargs = job_slots.ClaimAbortedError, {"should_abort": lambda: next(aborts)}
    else:
        expected, kwargs = RuntimeError, {"on_queued": explode}
    with pytest.raises(expected):
        store.acquire(CLASS_MEMORY, memory=_ALONE, pid=200, **kwargs)
    holders, waiters = store.snapshot(CLASS_MEMORY)
    assert [token.lease_id for token in holders] == [holder.lease_id]
    assert waiters == []


class TestSlotsDir:
    """Where the store lives. `.booley/runtime/` here is DOTLESS on
    purpose (init_cmd F-6): `.runtime/` is the multi-GB EDA scratch tree,
    `runtime/` is container-lifetime bookkeeping (doctor stamp, developer
    probe, slot store) that must survive a scratch wipe. Nothing else pinned
    this path, so "deduping" the two would have gone green."""

    def test_is_project_scoped_and_dotless(self, tmp_path, monkeypatch):
        from booley.core.booley_dir import reset_cache

        monkeypatch.delenv("BOOLEY_SLOTS_DIR", raising=False)
        monkeypatch.setenv("BOOLEY_DIR", str(tmp_path))
        reset_cache()
        try:
            assert job_slots.slots_dir() == tmp_path / "runtime" / "jobs" / "slots"
        finally:
            reset_cache()

    def test_env_override_wins_and_resolving_it_creates_nothing(self, tmp_path, monkeypatch):
        # Readers (mcp_server._job_phase) call this on hot paths; it must not
        # have runtime_dir()'s mkdir side effect.
        monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "elsewhere"))
        assert job_slots.slots_dir() == tmp_path / "elsewhere"
        assert not (tmp_path / "elsewhere").exists()


@pytest.mark.parametrize("retired", ["heavy", "light"])
def test_retired_class_holders_are_outside_admission(tmp_path, world, retired):
    """Entries an older version left in a retired class directory are never admitted or withdrawn."""
    root = tmp_path / "slots"
    for pid in (100, 200, 300):
        spawn(world, pid)
    store = make_store(root, world)
    alone = job_slots.MemoryClaim(budget_mb=1024, run_alone=True)
    holder = store.submit(CLASS_MEMORY, pid=100, memory=alone)
    waiter = store.submit(CLASS_MEMORY, pid=200, memory=alone)
    assert store.refresh(holder).state == HOLDING
    assert store.refresh(waiter).state == QUEUED
    edit_entry(root, holder, job_class=retired)
    edit_entry(root, waiter, job_class=retired)
    reloaded = make_store(root, world)
    assert reloaded.state_for_pid(100) is None
    assert reloaded.state_for_pid(200) is None
    assert reloaded.cancel_waiter(200) is False
    retired_holders, retired_waiters = reloaded.observe(retired)
    assert [t.lease_id for t in retired_holders] == [holder.lease_id]
    assert [t.lease_id for t in retired_waiters] == [waiter.lease_id]
    fresh = tmp_path / "fresh"
    with pytest.raises(ValueError):
        make_store(fresh, world).submit(retired, pid=300)
    assert not (fresh / admission_db.DB_FILENAME).exists()


def test_retired_class_directory_is_untouched_by_live_classes(tmp_path, world):
    """Old claims are outside the memory admission and cancellation surface."""
    roots = [tmp_path / "clean" / "slots", tmp_path / "legacy" / "slots"]
    legacy = roots[1] / "ticket"
    legacy.mkdir(parents=True)
    (legacy / "H-000-00001-100-0.json").write_bytes(b'{"role":"ticket","pid":100}\n')
    (legacy / "opaque.bin").write_bytes(b"\x00legacy claim\xff")
    before = {p.relative_to(legacy): p.read_bytes() for p in legacy.rglob("*") if p.is_file()}
    for pid in (100, 200, 300):
        spawn(world, pid)
    results = []
    for root in roots:
        store = make_store(root, world)
        first = store.submit(CLASS_MEMORY, memory=_ALONE, pid=100)
        memory = store.submit(CLASS_MEMORY, pid=200, memory=_ONE_MIB_CLAIM)
        states = [store.refresh(first).state, store.refresh(memory).state]
        waiter = store.submit(CLASS_MEMORY, memory=_ALONE, pid=300)
        reloaded = make_store(root, world)
        holders, waiting = reloaded.snapshot(CLASS_MEMORY)
        states += [(t.pid, t.role) for t in holders + waiting]
        states += [
            reloaded.state_for_pid(100),
            reloaded.state_for_pid(200),
            reloaded.state_for_pid(300),
        ]
        states += [reloaded.cancel_waiter(300), reloaded.refresh(waiter).state]
        results.append(states)
    assert results[0] == results[1]
    assert {
        p.relative_to(legacy): p.read_bytes() for p in legacy.rglob("*") if p.is_file()
    } == before


def test_persisted_legacy_role_reloads_behind_interactive(root, world):
    for pid in (100, 200, 300):
        spawn(world, pid)
    store = make_store(root, world)
    holder = store.submit(CLASS_MEMORY, memory=_ALONE, pid=100, argv=["sim"])
    assert store.refresh(holder).state == HOLDING
    legacy = store.submit(CLASS_MEMORY, memory=_ALONE, pid=200, role="ticket", argv=["synth"])
    interactive = store.submit(
        CLASS_MEMORY, memory=_ALONE, pid=300, role=ROLE_INTERACTIVE, argv=["lint"]
    )
    reloaded = make_store(root, world)
    holders, waiting = reloaded.snapshot(CLASS_MEMORY)
    assert [(t.pid, t.argv) for t in holders] == [(100, ["sim"])]
    assert [(t.pid, t.role, t.argv) for t in waiting] == [
        (interactive.pid, ROLE_INTERACTIVE, ["lint"]),
        (legacy.pid, "ticket", ["synth"]),
    ]


def test_default_recovery_keeps_a_cancelling_holder_while_its_record_is_unreadable(
    tmp_path, monkeypatch, booley_dir_cache
) -> None:
    """A lasting sharing error keeps the slot: release() must never raise."""
    project = tmp_path / ".booley"
    project.mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(project))
    execution_id = "f" * 32
    store = SlotStore(project / "runtime" / "jobs" / "slots")
    token = store.submit(CLASS_MEMORY, memory=_ALONE, pid=os.getpid(), execution_id=execution_id)
    assert store.refresh(token).state == HOLDING
    assert store.begin_token_recovery(token) is True  # the default cancel writes the real request
    record = execution_paths(execution_id, booley_dir=project).record
    atomic_write_json(
        record, {"schema_version": PROTOCOL_VERSION, "state": "terminal", "tree_terminal": True}
    )
    hold_opens(monkeypatch, {record: 10**6})

    store.release(token)

    assert store.token_absent(token) is False


def test_sqlite_wal_transitions_without_gates_or_lease_expiry(
    root: Path, world: FakeWorld
) -> None:
    """AC1: all admission transitions use SQLite WAL with no gates, renewal threads, or 30s expiry."""
    spawn(world, 101)
    spawn(world, 102)
    spawn(world, 103)
    store = make_store(root, world)
    db_path = root / admission_db.DB_FILENAME

    # Submit and promote through acquire on world.now so renewal runs on the same clock.
    holder = store.acquire(
        CLASS_MEMORY, pid=101, memory=job_slots.MemoryClaim(1000.0, reservation_mb=400.0)
    )
    try:
        assert db_path.is_file()
        with admission_db.open_read(db_path) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()
            assert mode is not None and str(mode[0]).lower() == "wal"
        assert not any(t.name.startswith("booley-lease-") for t in threading.enumerate())
        assert list(root.rglob("*.lock")) == []
        assert list(root.rglob("*.json")) == []

        # renew() confirms active holder state and bumps lease_generation without 30s expiry.
        world.clock += 3600.0
        assert store.renew(holder) is True
        assert holder.lease_generation == 1
        assert not holder.lease_health.lost.is_set()
        assert store.reap(CLASS_MEMORY) == []

        # shrink_reservation lowers active holder reservation in SQLite.
        assert store.shrink_reservation(holder, 200.0) is True
        holders, _ = store.observe(CLASS_MEMORY)
        assert len(holders) == 1 and holders[0].memory is not None
        assert holders[0].memory.reservation_mb == 200.0

        # cancel_waiter_token removes an active waiter.
        waiter = store.submit(
            CLASS_MEMORY, pid=102, memory=job_slots.MemoryClaim(1000.0, reservation_mb=900.0)
        )
        assert store.cancel_waiter_token(waiter) is True
        assert store.token_absent(waiter) is True

        # dead-PID reap removes a dead holder.
        third = store.submit(
            CLASS_MEMORY, pid=103, memory=job_slots.MemoryClaim(1000.0, reservation_mb=100.0)
        )
        assert store.refresh(third).state == HOLDING
        del world.alive[103]
        assert store.reap(CLASS_MEMORY) == [third.path.name]
        assert store.token_absent(third) is True
    finally:
        store.release(holder)
    assert store.token_absent(holder) is True
    assert store.observe(CLASS_MEMORY) == ([], [])
    assert list(root.rglob("*.lock")) == []
    assert list(root.rglob("*.json")) == []


def _lock_probing_recovery(
    db_path: Path, terminal: list[bool], lock_free_checks: list[str]
) -> job_slots.SlotRecovery:
    def probe(phase: str) -> None:
        with admission_db.open_write(db_path, busy_timeout_ms=100) as conn:
            conn.execute("SELECT 1").fetchone()
        lock_free_checks.append(phase)

    def recover_exec(_execution_id: str) -> bool:
        probe("recover_execution")
        return terminal[0]

    def recover_proc(_identity: ProcessIdentity | None) -> bool:
        probe("recover_process_owner")
        return terminal[0]

    return job_slots.SlotRecovery(
        execution_is_terminal=lambda _eid: terminal[0],
        cancel_execution=lambda _eid: probe("cancel_execution"),
        recover_execution=recover_exec,
        recover_process_owner=recover_proc,
    )


@pytest.mark.parametrize("owner_kind", ["execution", "process"])
def test_promoted_holder_cancel_race_terminates_outside_write_lock_and_waits_for_terminal_proof(
    root: Path, world: FakeWorld, owner_kind: str
) -> None:
    """AC3: promoted holder transitions to cancelling, terminates outside write lock, releases only on proof."""
    spawn(world, 201)
    spawn(world, 202)
    db_path = root / admission_db.DB_FILENAME
    terminal = [False]
    lock_free_checks: list[str] = []
    store = SlotStore(
        root,
        is_pid_alive=world.is_pid_alive,
        read_cmdline=world.read_cmdline,
        now=world.now,
        sleep=lambda _s: None,
        capture_identity=world.capture_identity,
        observe_identity=world.observe_identity,
        recovery=_lock_probing_recovery(db_path, terminal, lock_free_checks),
        getpid=lambda: 201,
    )
    exec_id = "e" * 32 if owner_kind == "execution" else None
    holder = store.submit(
        CLASS_MEMORY,
        pid=201,
        execution_id=exec_id,
        memory=job_slots.MemoryClaim(1000.0, reservation_mb=400.0, seats=(("sim", 1),)),
    )
    assert db_path.is_file()
    # Capture a stale pre-promotion waiter copy so cancel_waiter_token hits SQLite's state guard.
    stale_waiter = store.observe(CLASS_MEMORY)[1][0]
    assert stale_waiter.is_holder is False
    # Promotion wins the race against waiter cancellation.
    assert store.refresh(holder).state == HOLDING
    assert store.cancel_waiter_token(stale_waiter) is False
    assert store.cancel_waiter(201) is False

    # Transition holder to cancelling; capacity and Seat Cap stay held; cancel runs outside write lock.
    assert store.begin_token_recovery(holder) is True
    assert holder.lease_state == job_slots.LEASE_CANCELLING
    assert holder.lease_health.lost.is_set()
    if owner_kind == "execution":
        assert "cancel_execution" in lock_free_checks

    # Both a seated waiter (small memory, same seat) and an exclusive waiter stay queued.
    seated = store.submit(
        CLASS_MEMORY,
        pid=202,
        memory=job_slots.MemoryClaim(1000.0, reservation_mb=100.0, seats=(("sim", 1),)),
    )
    assert store.refresh(seated).state == QUEUED

    # release() and reap() must keep the holder while terminal proof is False.
    store.release(holder)
    assert store.token_absent(holder) is False
    assert store.reap(CLASS_MEMORY) == []
    expected_recover = (
        "recover_execution" if owner_kind == "execution" else "recover_process_owner"
    )
    assert expected_recover in lock_free_checks
    assert store.token_absent(holder) is False

    # Once terminal proof is established (even while PID 201 is still alive), reap() removes
    # the cancelling holder and unblocks the seated waiter.
    terminal[0] = True
    assert store.reap(CLASS_MEMORY) == [holder.path.name]
    assert store.token_absent(holder) is True
    assert store.refresh(seated).state == HOLDING


def test_cancelling_waiter_is_not_withdrawn_by_cancel_waiter(root: Path, world: FakeWorld) -> None:
    """cancel_waiter and cancel_waiter_token leave a cancelling waiter pinned until terminal proof."""
    spawn(world, 211)
    spawn(world, 212)
    store = make_store(
        root, world, recovery=job_slots.SlotRecovery(recover_process_owner=lambda _ident: False)
    )
    holder = store.submit(
        CLASS_MEMORY, pid=211, memory=job_slots.MemoryClaim(1000.0, reservation_mb=800.0)
    )
    assert store.refresh(holder).state == HOLDING
    waiter = store.submit(
        CLASS_MEMORY, pid=212, memory=job_slots.MemoryClaim(1000.0, reservation_mb=500.0)
    )
    assert store.begin_token_recovery(waiter) is True
    assert store.cancel_waiter_token(waiter) is False
    assert store.cancel_waiter(212) is False
    assert store.token_absent(waiter) is False


def test_observe_read_only_missing_claims_table_and_process_identity_unknown(
    tmp_path: Path, world: FakeWorld
) -> None:
    """AC4: observe() is read-only, treats missing claims table as empty, persists full identity, keeps UNKNOWN."""
    booley_dir = tmp_path / ".booley"
    slots_root = booley_dir / "runtime" / "jobs" / "slots"
    db_path = admission_db.admission_db_path(booley_dir)

    # Missing DB: observe returns empty without creating admission.db.
    plain_store = make_store(slots_root, world)
    assert plain_store.observe(CLASS_MEMORY) == ([], [])
    assert not db_path.exists()

    # Part-0 Resource-History-only DB without a claims table: observe returns empty without creating claims.
    resource_history.append_records(
        booley_dir,
        [
            {
                "key": {"target": "core", "phase": "sim", "flags": [], "test_run": ""},
                "peak_memory_mb": 64.0,
                "wall_s": 1.0,
                "finished_at": "2026-10-08T10:00:00Z",
            }
        ],
    )
    assert db_path.is_file()
    assert plain_store.observe(CLASS_MEMORY) == ([], [])
    with admission_db.open_read(db_path) as conn:
        assert "claims" not in admission_db.list_user_tables(conn)

    # Persist full ProcessIdentity (including unsigned 64-bit start_token > 2^63-1) and never reap UNKNOWN.
    large_token = (1 << 63) + 42
    live_identity = ProcessIdentity(
        pid=301,
        identity_scope="ps:host-scope",
        start_token=large_token,
        identity_kind="posix-ps-start",
    )
    spawn(world, 301)
    spawn(world, 302)
    observe_states = {301: RUNNING, 302: RUNNING}
    store = SlotStore(
        slots_root,
        is_pid_alive=world.is_pid_alive,
        read_cmdline=world.read_cmdline,
        now=world.now,
        sleep=lambda _s: None,
        capture_identity=lambda pid: live_identity if pid == 301 else world.capture_identity(pid),
        observe_identity=lambda ident: ProcessObservation(observe_states.get(ident.pid, DEAD)),
        getpid=lambda: 301,
    )
    holder = store.submit(
        CLASS_MEMORY, pid=301, memory=job_slots.MemoryClaim(1000.0, reservation_mb=250.0)
    )
    assert store.refresh(holder).state == HOLDING
    dead_waiter = store.submit(
        CLASS_MEMORY, pid=302, memory=job_slots.MemoryClaim(1000.0, reservation_mb=900.0)
    )
    observe_states[302] = DEAD
    del world.alive[302]

    # observe() is read-only: does not reap dead_waiter and reconstructs full ProcessIdentity.
    holders, waiters = store.observe(CLASS_MEMORY)
    assert len(holders) == 1 and len(waiters) == 1
    assert holders[0].owner_identity == live_identity
    assert waiters[0].lease_id == dead_waiter.lease_id

    # Verify full ProcessIdentity columns persisted in SQLite claims table.
    with admission_db.open_read(db_path) as conn:
        assert "claims" in admission_db.list_user_tables(conn)
        row = conn.execute(
            "SELECT owner_pid, owner_identity_kind, owner_identity_scope, owner_start_token "
            "FROM claims WHERE lease_id = ?",
            (holder.lease_id,),
        ).fetchone()
    assert row == (301, "posix-ps-start", "ps:host-scope", str(large_token))

    # UNKNOWN observation must never reap the holder.
    observe_states[301] = UNKNOWN
    reaped = store.reap(CLASS_MEMORY)
    assert reaped == [dead_waiter.path.name]
    assert store.token_absent(holder) is False


def test_symlink_root_works_while_symlink_or_dir_db_fails_closed(
    tmp_path: Path, world: FakeWorld
) -> None:
    """Symlinked slots_root works end-to-end; symlinked or directory admission.db fails closed."""
    real_root = tmp_path / "real-slots"
    real_root.mkdir()
    link_root = tmp_path / "link-slots"
    link_root.symlink_to(real_root, target_is_directory=True)
    spawn(world, 401)
    store = make_store(link_root, world)
    holder = store.acquire(
        CLASS_MEMORY, pid=401, memory=job_slots.MemoryClaim(1000.0, reservation_mb=200.0)
    )
    assert holder.is_holder
    assert len(store.observe(CLASS_MEMORY)[0]) == 1
    store.release(holder)
    assert store.token_absent(holder) is True

    # Directory at admission.db must raise on observe/submit/probe and fail closed on absence proofs.
    dir_root = tmp_path / "dir-slots"
    (dir_root / admission_db.DB_FILENAME).mkdir(parents=True)
    dir_store = make_store(dir_root, world)
    with pytest.raises(OSError):
        dir_store.observe(CLASS_MEMORY)
    with pytest.raises(OSError):
        dir_store.probe_writable()
    with pytest.raises(OSError):
        dir_store.submit(
            CLASS_MEMORY, pid=401, memory=job_slots.MemoryClaim(1000.0, reservation_mb=100.0)
        )
    assert dir_store.token_absent(holder) is False
    assert dir_store.execution_token_absent(CLASS_MEMORY, "a" * 32) is False

    # Symlinked admission.db must be refused consistently across writes and reads.
    sym_root = tmp_path / "sym-slots"
    sym_root.mkdir()
    (sym_root / admission_db.DB_FILENAME).symlink_to(real_root / admission_db.DB_FILENAME)
    sym_store = make_store(sym_root, world)
    with pytest.raises(OSError):
        sym_store.probe_writable()
    with pytest.raises(OSError):
        sym_store.submit(
            CLASS_MEMORY, pid=401, memory=job_slots.MemoryClaim(1000.0, reservation_mb=100.0)
        )
    with pytest.raises(OSError):
        sym_store.observe(CLASS_MEMORY)
    assert sym_store.token_absent(holder) is False
    assert sym_store.execution_token_absent(CLASS_MEMORY, "a" * 32) is False


def test_malformed_owner_identity_decodes_to_none_instead_of_reaping_live_process(
    root: Path, world: FakeWorld
) -> None:
    """Invalid persisted identity_kind/scope fails closed to None so live PIDs are not reaped."""
    spawn(world, 402)
    store = make_store(root, world)
    holder = store.submit(
        CLASS_MEMORY, pid=402, memory=job_slots.MemoryClaim(1000.0, reservation_mb=200.0)
    )
    assert store.refresh(holder).state == HOLDING
    db_path = root / admission_db.DB_FILENAME
    with admission_db.open_write(db_path) as conn:
        conn.execute(
            "UPDATE claims SET owner_identity_kind = 'unknown-kind', owner_identity_scope = 'bad' "
            "WHERE lease_id = ?",
            (holder.lease_id,),
        )
    holders, _ = store.observe(CLASS_MEMORY)
    assert len(holders) == 1 and holders[0].owner_identity is None
    assert store.reap(CLASS_MEMORY) == []
    assert store.token_absent(holder) is False
