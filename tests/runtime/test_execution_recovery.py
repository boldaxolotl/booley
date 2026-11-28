"""Tests for host-side recovery of abandoned runtime executions."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.execution_test_support import (
    run_with_recovery_between_read_and_write,
    start_supervisor_with_detached_descendant,
    wait_for,
    wait_for_value,
)
from tests.time_budget import hang_guard_s

from booley.core.atomic_files import atomic_write_json
from booley.runtime import execution_recovery
from booley.runtime.booley_dir import reset_cache
from booley.runtime.execution_records import (
    RUNTIME_EXECUTION_ENV,
    ExecutionId,
    ExecutionPaths,
    execution_paths,
    read_json,
    write_attachment_heartbeat,
)

# private (_matches_execution): the /proc scan hard-codes /proc, so no public entry point can be
# given an unreadable entry.
from booley.runtime.execution_recovery import _matches_execution, recover_execution
from booley.runtime.pid import (
    DEAD,
    RUNNING,
    UNKNOWN,
    ProcessIdentity,
    capture_process_identity,
    observe_process,
)
from booley.runtime.supervised_execution import SupervisedProcessSet

_PROCESS_TIMEOUT_SECONDS = hang_guard_s()


def _marked_execution_identities(execution_id: ExecutionId) -> set[ProcessIdentity]:
    marker = f"{RUNTIME_EXECUTION_ENV}={execution_id}".encode()
    identities: set[ProcessIdentity] = set()
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        identity = capture_process_identity(int(proc.name))
        if identity is None:
            continue
        try:
            matches = marker in (proc / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        if matches and observe_process(identity).state is RUNNING:
            identities.add(identity)
    return identities


def _ready_execution_members(
    paths: ExecutionPaths, descendant_pid_file: Path
) -> tuple[ProcessIdentity, ProcessIdentity] | None:
    record = read_json(paths.record)
    if record is None or record.get("state") != "running":
        return None
    leader = ProcessIdentity.from_payload(record.get("leader"))
    if leader is None or observe_process(leader).state is not RUNNING:
        return None
    try:
        descendant_pid = int(descendant_pid_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    descendant = capture_process_identity(descendant_pid)
    if descendant is None or observe_process(descendant).state is not RUNNING:
        return None
    return leader, descendant


def _recover_while_observing_terminal_order(
    execution_id: ExecutionId, paths: ExecutionPaths, descendant: ProcessIdentity
) -> tuple[bool, bool]:
    executor = ThreadPoolExecutor(max_workers=1)
    recovery = executor.submit(recover_execution, execution_id)
    deadline = time.monotonic() + _PROCESS_TIMEOUT_SECONDS
    terminal_while_running = False
    try:
        while not recovery.done() and time.monotonic() < deadline:
            record = read_json(paths.record)
            terminal_while_running = bool(
                record is not None
                and record.get("state") == "terminal"
                and observe_process(descendant).state in {RUNNING, UNKNOWN}
            )
            if terminal_while_running:
                break
            time.sleep(0.01)
        remaining = max(0.01, deadline - time.monotonic())
        return recovery.result(timeout=remaining), terminal_while_running
    finally:
        executor.shutdown(wait=recovery.done(), cancel_futures=True)


def _cleanup_identities(
    execution_id: ExecutionId, paths: ExecutionPaths, known_identities: tuple[ProcessIdentity, ...]
) -> None:
    identities = set(known_identities)
    record = read_json(paths.record)
    if record is not None:
        for field in ("supervisor", "leader"):
            identity = ProcessIdentity.from_payload(record.get(field))
            if identity is not None:
                identities.add(identity)
    identities.update(_marked_execution_identities(execution_id))
    for identity in identities:
        if observe_process(identity).state is RUNNING:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(identity.pid, signal.SIGKILL)
    wait_for(
        lambda: all(observe_process(i).state not in {RUNNING, UNKNOWN} for i in identities),
        failure="execution members did not stop before cleanup timeout",
    )


def _cleanup_execution(
    execution_id: ExecutionId, paths: ExecutionPaths, known_identities: tuple[ProcessIdentity, ...]
) -> None:
    reset_cache()
    try:
        recover_execution(execution_id)
    finally:
        try:
            _cleanup_identities(execution_id, paths, known_identities)
        finally:
            reset_cache()


@pytest.mark.skipif(sys.platform != "linux", reason="execution recovery scans Linux /proc")
def test_recovers_execution_after_supervisor_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    execution_id = ExecutionId(uuid.uuid4().hex)
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    paths = execution_paths(execution_id, booley_dir=booley_dir)
    descendant_pid_file = tmp_path / "descendant.pid"
    monkeypatch.delenv(RUNTIME_EXECUTION_ENV, raising=False)
    monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    reset_cache()
    write_attachment_heartbeat(paths, generation=1)
    # Kept on Popen: the test kills the supervisor and waits on it itself.
    supervisor = start_supervisor_with_detached_descendant(
        booley_dir, execution_id, descendant_pid_file
    )
    known_identities: tuple[ProcessIdentity, ...] = ()
    try:
        leader, descendant = wait_for_value(
            lambda: _ready_execution_members(paths, descendant_pid_file),
            failure="execution did not publish live leader and descendant identities",
            timeout_s=_PROCESS_TIMEOUT_SECONDS,
        )
        known_identities = (leader, descendant)
        supervisor.kill()
        assert supervisor.wait(timeout=_PROCESS_TIMEOUT_SECONDS) == -signal.SIGKILL

        reset_cache()
        recovered, terminal_while_running = _recover_while_observing_terminal_order(
            execution_id, paths, descendant
        )
        assert terminal_while_running is False
        assert recovered is True

        assert _marked_execution_identities(execution_id) == set()
        assert observe_process(leader).state not in {RUNNING, UNKNOWN}
        assert observe_process(descendant).state not in {RUNNING, UNKNOWN}
        terminal = read_json(paths.record)
        assert terminal is not None
        assert (terminal["state"], terminal["tree_terminal"]) == ("terminal", True)
        assert terminal["terminal_cause"] == "orphan_recovered"
    finally:
        try:
            supervisor.kill()  # does nothing once the test has reaped it
            supervisor.wait(timeout=_PROCESS_TIMEOUT_SECONDS)
        finally:
            _cleanup_execution(execution_id, paths, known_identities)


@pytest.mark.parametrize(
    ("context_id", "leftover_entry", "accepted"),
    [
        pytest.param(None, False, True, id="no-entry"),
        pytest.param(None, True, True, id="leftover-entry"),
        pytest.param("b" * 32, False, False, id="mismatched-context"),
    ],
)
def test_recovery_accepts_only_a_matching_lane_context(
    tmp_path: Path, context_id: str | None, leftover_entry: bool, accepted: bool
) -> None:
    """A lane needs no Project child entry; a Booley 0.3.0 one that does not bind is ignored."""
    booley_dir = tmp_path / ".booley"
    # Unique: recovery signals every host process carrying this ID (xdist workers too).
    execution_id = ExecutionId(uuid.uuid4().hex)
    paths = execution_paths(execution_id, booley_dir=booley_dir)
    atomic_write_json(
        paths.context,
        {
            "$schema": "booley.supervised-child-context/v2",
            "child_execution_id": context_id or str(execution_id),
            "parent_execution_id": "a" * 32,
            "simulation_record_id": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
            "manifest_sha256": "sha256:" + "1" * 64,
            "work_item_id": "item:0000:0123456789abcdef",
            "attempt_id": "550e8400-e29b-41d4-a716-446655440001",
            "attempt_ordinal": 1,
        },
    )
    atomic_write_json(paths.record, _waiting_record())
    if leftover_entry:
        entries = booley_dir / ".runtime" / "campaign-child-executions" / "entries"
        entries.mkdir(parents=True)
        (entries / f"{execution_id}.json").write_text("{}", encoding="utf-8")

    assert recover_execution(execution_id, booley_dir=booley_dir) is accepted

    record = read_json(paths.record)
    assert record is not None
    assert record["tree_terminal"] is accepted
    assert record["state"] == ("terminal" if accepted else "waiting")


@pytest.mark.skipif(sys.platform == "darwin", reason="the recovery scan needs /proc")
@pytest.mark.parametrize("tree_terminal", [True, False])
def test_recovery_keeps_a_terminal_record_written_before_supervisor_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tree_terminal: bool
) -> None:
    """The supervisor's real outcome survives its exit landing between recovery's two reads."""
    booley_dir = tmp_path / ".booley"
    execution_id = ExecutionId(uuid.uuid4().hex)
    paths = execution_paths(execution_id, booley_dir=booley_dir)
    supervisor = capture_process_identity(os.getpid())
    assert supervisor is not None
    running = _waiting_record() | {"state": "running", "supervisor": supervisor.to_payload()}
    paths.record.parent.mkdir(parents=True)
    atomic_write_json(paths.record, running)

    def supervisor_finishes_then_reads_dead(_identity: ProcessIdentity) -> SimpleNamespace:
        atomic_write_json(
            paths.record,
            running | {"state": "terminal", "exit_code": 0, "tree_terminal": tree_terminal},
        )
        return SimpleNamespace(state=DEAD)

    # Stays patched: it is the only hook between recovery's record read and its supervisor read.
    monkeypatch.setattr(execution_recovery, "observe_process", supervisor_finishes_then_reads_dead)

    assert recover_execution(execution_id, booley_dir=booley_dir) is tree_terminal

    record = read_json(paths.record)
    assert record is not None
    assert (record["state"], record["exit_code"]) == ("terminal", 0)
    assert record["terminal_cause"] is None


def test_import_does_not_require_sigkill() -> None:
    """Non-POSIX hosts may not expose SIGKILL through Python's signal module."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import signal, sys; "
                "sys.path.insert(0, 'src'); "
                "hasattr(signal, 'SIGKILL') and delattr(signal, 'SIGKILL'); "
                "import booley.runtime.execution_recovery"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("pid", "stat"),
    [
        pytest.param(2, "2 (kworker/0:0) S 0 0 0 0 0 2097152\n", id="kernel-thread"),
        pytest.param(321, "321 (host-agent) S 1 1 1 0 0 0\n", id="unreadable-process"),
        pytest.param(654, "malformed\n", id="malformed-stat"),
    ],
)
def test_unreadable_proc_entry_cannot_match_execution(tmp_path: Path, pid: int, stat: str) -> None:
    proc = tmp_path / str(pid)
    proc.mkdir()
    (proc / "environ").mkdir()  # reading it fails, as for another user's process
    (proc / "stat").write_text(stat, encoding="utf-8")

    assert _matches_execution(proc, b"BOOLEY_RUNTIME_EXECUTION_ID=") is False


def test_unregister_keeps_the_terminal_record_recovery_writes_between_its_read_and_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    execution_id = ExecutionId(uuid.uuid4().hex)
    paths = execution_paths(execution_id, booley_dir=tmp_path)
    atomic_write_json(paths.record, _waiting_record())
    process = _FakePopen(os.getpid())
    processes = SupervisedProcessSet(execution_id, tmp_path, lambda: False)
    processes.register(process)  # type: ignore[arg-type]
    assert read_json(paths.record)["state"] == "running"  # type: ignore[index]

    replaced = run_with_recovery_between_read_and_write(
        monkeypatch,
        execution_id,
        tmp_path,
        lambda: processes.unregister(process),  # type: ignore[arg-type]
    )

    assert "terminal" not in replaced
    final = read_json(paths.record)
    assert final is not None
    assert final["state"] == "terminal"
    assert final["terminal_cause"] == "orphan_recovered"
    assert final["tree_terminal"] is True


class _FakePopen:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None


def _waiting_record() -> dict[str, object]:
    return {
        "schema_version": 1,
        "state": "waiting",
        "runtime_identity": None,
        "supervisor": None,
        "leader": None,
        "exit_code": None,
        "tree_terminal": False,
        "terminal_cause": None,
        "updated_at": "2026-01-01T00:00:00Z",
    }
