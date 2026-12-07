"""Retention rules for supervised Sandbox Attachment execution records."""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import pytest
from tests.sharing_error_support import hold_opens, no_retry_delay, sharing_error

from booley.core.atomic_files import atomic_write_json
from booley.runtime.execution_records import (
    PROTOCOL_VERSION,
    ExecutionId,
    child_context_matches,
    execution_paths,
    gc_terminal_executions,
    read_attachment_heartbeat,
    read_json,
    request_cancellation,
    verify_inherited_execution_id,
    write_attachment_heartbeat,
)
from booley.runtime.pid import (
    DEAD,
    REUSED,
    RUNNING,
    UNKNOWN,
    ZOMBIE,
    ProcessIdentity,
    ProcessObservation,
    ProcessState,
)


def test_atomic_write_json_fsyncs_file_then_rename_then_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    real_fsync = os.fsync
    real_replace = Path.replace

    def observe_fsync(descriptor: int) -> None:
        events.append(
            "parent_fsync" if stat.S_ISDIR(os.fstat(descriptor).st_mode) else "file_fsync"
        )
        real_fsync(descriptor)

    def observe_replace(self: Path, target: Path) -> Path:
        events.append("replace")
        return real_replace(self, target)

    monkeypatch.setattr(os, "fsync", observe_fsync)
    monkeypatch.setattr(Path, "replace", observe_replace)

    path = tmp_path / "record.json"
    atomic_write_json(path, {"state": "terminal"})

    expected = ["file_fsync", "replace"]
    if os.name != "nt":
        expected.append("parent_fsync")
    assert events == expected
    assert json.loads(path.read_text()) == {"state": "terminal"}


def test_execution_id_owns_validation() -> None:
    assert str(ExecutionId("a" * 32)) == "a" * 32
    with pytest.raises(ValueError, match="32 lowercase hexadecimal"):
        ExecutionId("not-an-execution")


def _active_execution_record(supervisor: ProcessIdentity | None) -> dict:
    return {
        "schema_version": PROTOCOL_VERSION,
        "state": "running",
        "runtime_identity": supervisor.identity_scope if supervisor is not None else None,
        "supervisor": supervisor.to_payload() if supervisor is not None else None,
        "leader": None,
        "exit_code": None,
        "tree_terminal": False,
        "terminal_cause": None,
        "updated_at": "1970-01-01T00:00:00Z",
    }


_SUPERVISOR = ProcessIdentity(10, "fake", 1)
_INHERITED_ID = "d" * 32


def _publish(**changes: object) -> Callable[[Path], None]:
    """Publish a live supervised record, with *changes*, in the given Booley Directory."""

    def publish(booley_dir: Path) -> None:
        record = _active_execution_record(_SUPERVISOR) | changes
        atomic_write_json(execution_paths(_INHERITED_ID, booley_dir=booley_dir).record, record)

    return publish


def _publish_malformed(booley_dir: Path) -> None:
    paths = execution_paths(_INHERITED_ID, booley_dir=booley_dir)
    paths.root.mkdir(parents=True)
    paths.record.write_text("not-json", encoding="utf-8")


def _publish_elsewhere(booley_dir: Path) -> None:
    _publish()(booley_dir.parent / "foreign")


def _descends(pid: int, ancestor: int) -> bool:
    return (pid, ancestor) == (20, 10)


class _Inherited(NamedTuple):
    publish: Callable[[Path], None] | None
    accepted: bool = False
    owner_pid: int = 20
    state: ProcessState = RUNNING
    ancestor: Callable[[int, int], bool] = lambda _pid, _ancestor: True


_INHERITED_CASES = {
    "descendant": _Inherited(_publish(), accepted=True, ancestor=_descends),
    "supervisor-itself": _Inherited(
        _publish(), accepted=True, owner_pid=10, ancestor=lambda _pid, _ancestor: False
    ),
    "another-project": _Inherited(_publish_elsewhere, ancestor=_descends),
    "not-an-ancestor": _Inherited(_publish(), ancestor=lambda _pid, _ancestor: False),
    "missing": _Inherited(None),
    "malformed": _Inherited(_publish_malformed),
    "terminal": _Inherited(_publish(state="terminal", tree_terminal=True, exit_code=0)),
    "future-schema": _Inherited(_publish(schema_version=PROTOCOL_VERSION + 1)),
    "supervisor-dead": _Inherited(_publish(), state=DEAD),
    "supervisor-reused": _Inherited(_publish(), state=REUSED),
    "supervisor-zombie": _Inherited(_publish(), state=ZOMBIE),
    "supervisor-unknown": _Inherited(_publish(), state=UNKNOWN),
    "leader-without-supervisor": _Inherited(
        _publish(supervisor=None, runtime_identity=None, leader=_SUPERVISOR.to_payload())
    ),
}


@pytest.mark.parametrize("case", _INHERITED_CASES.values(), ids=_INHERITED_CASES)
def test_verified_inherited_execution(tmp_path: Path, case: _Inherited) -> None:
    booley_dir = tmp_path / "current"
    if case.publish is not None:
        case.publish(booley_dir)

    verified = verify_inherited_execution_id(
        _INHERITED_ID,
        booley_dir=booley_dir,
        owner_pid=case.owner_pid,
        observe_identity=lambda _identity: ProcessObservation(case.state),
        ancestor_check=case.ancestor,
    )

    assert verified == (ExecutionId(_INHERITED_ID) if case.accepted else None)


def test_verified_inherited_execution_rejects_invalid_id(tmp_path: Path) -> None:
    assert (
        verify_inherited_execution_id("not-an-execution", booley_dir=tmp_path, owner_pid=20)
        is None
    )


def _old_terminal(booley_dir: Path, execution_id: str, state: str = "terminal") -> None:
    paths = execution_paths(execution_id, booley_dir=booley_dir)
    paths.root.mkdir(parents=True)
    record = {"schema_version": 1, "state": state, "tree_terminal": state == "terminal"}
    paths.record.write_text(json.dumps(record), encoding="utf-8")
    os.utime(paths.record, (1, 1))


def test_gc_keeps_slot_referenced_and_nonterminal_execution_records(tmp_path: Path) -> None:
    from booley.runtime import admission_db, job_slots

    unreferenced = "a" * 32
    referenced = "b" * 32
    running = "c" * 32
    _old_terminal(tmp_path, unreferenced)
    _old_terminal(tmp_path, referenced)
    _old_terminal(tmp_path, running, state="running")
    slots_root = tmp_path / "runtime" / "jobs" / "slots"
    store = job_slots.SlotStore(slots_root)
    store.submit(
        job_slots.CLASS_MEMORY,
        pid=os.getpid(),
        execution_id=referenced,
        memory=job_slots.MemoryClaim(1000.0, reservation_mb=100.0),
    )
    assert admission_db.admission_db_path(tmp_path).is_file()
    assert list(slots_root.rglob("*.json")) == []

    removed = gc_terminal_executions(tmp_path, now=1_000_000, retention_seconds=10)

    assert removed == [unreferenced]
    assert not execution_paths(unreferenced, booley_dir=tmp_path).root.exists()
    assert execution_paths(referenced, booley_dir=tmp_path).root.exists()
    assert execution_paths(running, booley_dir=tmp_path).root.exists()


def test_gc_collects_record_lock_and_staged_leftovers(tmp_path: Path) -> None:
    execution_id = "a" * 32
    _old_terminal(tmp_path, execution_id)
    paths = execution_paths(execution_id, booley_dir=tmp_path)
    (paths.root / "record.lock").write_bytes(b"")
    (paths.root / "release-tokens").write_bytes(b"\n" + b"b" * 32 + b"\n")
    (paths.root / ".context.json.x.booley-staged").write_bytes(b"{")

    removed = gc_terminal_executions(tmp_path, now=1_000_000, retention_seconds=10)

    assert removed == [execution_id]
    assert not paths.root.exists()


def test_update_execution_record_never_recreates_a_collected_execution(tmp_path: Path) -> None:
    from booley.runtime.execution_records import update_execution_record

    paths = execution_paths("a" * 32, booley_dir=tmp_path)
    seen: list[object] = []

    update_execution_record(paths, lambda current: seen.append(current) or {"state": "running"})

    assert seen == [None]
    assert not paths.root.exists()


def test_gc_keeps_records_pinned_by_unreadable_slot_entry(tmp_path: Path) -> None:
    # A corrupt or unreadable admission.db may pin any record, so GC fails closed (#1905).
    from booley.runtime import admission_db

    pinned = "a" * 32
    _old_terminal(tmp_path, pinned)
    db_path = admission_db.admission_db_path(tmp_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"corrupt-admission-db")

    assert gc_terminal_executions(tmp_path, now=1_000_000, retention_seconds=10) == []
    assert execution_paths(pinned, booley_dir=tmp_path).root.exists()


def test_gc_treats_resource_history_only_db_without_claims_as_empty(tmp_path: Path) -> None:
    from booley.runtime import admission_db, resource_history

    unreferenced = "a" * 32
    _old_terminal(tmp_path, unreferenced)
    resource_history.append_records(
        tmp_path,
        [
            {
                "key": {"target": "core", "phase": "sim", "flags": [], "test_run": ""},
                "peak_memory_mb": 64.0,
                "wall_s": 1.0,
                "finished_at": "2026-10-08T10:00:00Z",
            }
        ],
    )
    db_path = admission_db.admission_db_path(tmp_path)
    assert gc_terminal_executions(tmp_path, now=1_000_000, retention_seconds=10) == [unreferenced]
    with admission_db.open_read(db_path) as conn:
        assert "claims" not in admission_db.list_user_tables(conn)


def test_gc_fails_closed_on_symlinked_admission_db(tmp_path: Path) -> None:
    from booley.runtime import admission_db

    pinned = "a" * 32
    _old_terminal(tmp_path, pinned)
    db_path = admission_db.admission_db_path(tmp_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.symlink_to(tmp_path / "missing-target.db")

    assert gc_terminal_executions(tmp_path, now=1_000_000, retention_seconds=10) == []
    assert execution_paths(pinned, booley_dir=tmp_path).root.exists()


# --- Windows sharing errors on protocol reads (#2187) -------------------------------

_EXEC_ID = "d" * 32


def _protocol_paths(tmp_path: Path):
    paths = execution_paths(_EXEC_ID, booley_dir=tmp_path)
    paths.root.mkdir(parents=True)
    return paths


def _child_context(tmp_path: Path):
    """A valid child context sidecar."""
    paths = _protocol_paths(tmp_path)
    context = {
        "$schema": "booley.supervised-child-context/v2",
        "child_execution_id": _EXEC_ID,
        "parent_execution_id": "sim-20260925T153819Z-1",
        "simulation_record_id": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
        "manifest_sha256": "sha256:" + "1" * 64,
        "work_item_id": "item:0000:0123456789abcdef",
        "attempt_id": "550e8400-e29b-41d4-a716-446655440001",
        "attempt_ordinal": 1,
    }
    paths.context.write_bytes(json.dumps(context).encode())
    return paths


def _leftover_child_entry(booley_dir: Path, execution_id: str) -> Path:
    """The Project-local child entry Booley 0.3.0 left behind; nothing reads it any more."""
    entries = booley_dir / ".runtime" / "campaign-child-executions" / "entries"
    entries.mkdir(parents=True, exist_ok=True)
    entry = entries / f"{execution_id}.json"
    entry.write_text(
        json.dumps({"runtime_context_sha256": "sha256:" + "0" * 64}), encoding="utf-8"
    )
    return entry


def test_context_check_ignores_a_leftover_project_child_entry(tmp_path: Path) -> None:
    paths = _child_context(tmp_path)
    _leftover_child_entry(tmp_path, _EXEC_ID)
    assert child_context_matches(paths, _EXEC_ID) is True  # the entry does not bind the digest
    paths.context.unlink()
    assert child_context_matches(paths, _EXEC_ID) is True  # no sidecar: nothing to refuse


def test_terminal_gc_ignores_a_leftover_unretired_child_entry(tmp_path: Path) -> None:
    stale = "a" * 32
    _old_terminal(tmp_path, stale)
    _leftover_child_entry(tmp_path, stale)

    assert gc_terminal_executions(tmp_path, now=1_000_000, retention_seconds=10) == [stale]


def _heartbeat(tmp_path: Path):
    paths = _protocol_paths(tmp_path)
    write_attachment_heartbeat(paths, generation=7)
    return paths


def _record(tmp_path: Path):
    paths = _protocol_paths(tmp_path)
    paths.record.write_text(json.dumps({"state": "running"}), encoding="utf-8")
    return paths


@pytest.mark.parametrize(
    ("publish", "name", "read", "expected"),
    [
        pytest.param(
            _record,
            "record",
            lambda paths: read_json(paths.record),
            {"state": "running"},
            id="record",
        ),
        pytest.param(
            _child_context,
            "context",
            lambda paths: child_context_matches(paths, _EXEC_ID),
            True,
            id="context",
        ),
        pytest.param(_heartbeat, "heartbeat", read_attachment_heartbeat, 7, id="heartbeat"),
    ],
)
@pytest.mark.parametrize("held_opens", [1, 5], ids=["transient", "lasting"])
def test_protocol_read_retries_a_sharing_error_within_its_budget(
    tmp_path: Path, monkeypatch, publish, name: str, read, expected: object, held_opens: int
) -> None:
    paths = publish(tmp_path)
    held = getattr(paths, name)
    attempts = hold_opens(monkeypatch, {held: held_opens})

    if held_opens == 1:
        assert read(paths) == expected
        return
    with pytest.raises(PermissionError):
        read(paths)
    assert attempts[held] > 1


@pytest.mark.parametrize(
    ("error", "failures", "published"),
    [
        pytest.param(sharing_error(), 1, 8, id="sharing-error-retried"),
        pytest.param(sharing_error(), 99, 7, id="lasting-sharing-error"),
        pytest.param(PermissionError("[WinError 5] Access is denied"), 99, 7, id="access-denied"),
    ],
)
def test_heartbeat_write_survives_a_refused_rename(
    tmp_path: Path, monkeypatch, error: PermissionError, failures: int, published: int
) -> None:
    paths = _heartbeat(tmp_path)
    no_retry_delay(monkeypatch)
    real_replace = Path.replace
    remaining = [failures]

    def replace_with_holds(self, target):
        if "attachment-heartbeat" in str(target) and remaining[0] > 0:
            remaining[0] -= 1
            raise error
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", replace_with_holds)
    write_attachment_heartbeat(paths, generation=8)  # a refused rename does not fail the run
    assert read_attachment_heartbeat(paths) == published
    assert [p.name for p in paths.root.iterdir()] == ["attachment-heartbeat"]


@pytest.mark.parametrize("corrupt", [False, True], ids=["missing", "corrupt"])
def test_missing_or_corrupt_protocol_files_read_as_absent(tmp_path: Path, corrupt: bool) -> None:
    paths = _protocol_paths(tmp_path)
    if corrupt:
        paths.record.write_bytes(b"\xff{not json")
        paths.heartbeat.write_bytes(b"abc")
    assert read_json(paths.record) is None
    assert read_attachment_heartbeat(paths) is None


def test_posix_unreadable_protocol_file_reads_as_absent(tmp_path: Path, monkeypatch) -> None:
    paths = _record(tmp_path)
    no_retry_delay(monkeypatch)
    real_open = Path.open

    def denied(path, *args, **kwargs):
        if path == paths.record:
            raise PermissionError(13, "Permission denied")  # POSIX EACCES: no winerror
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", denied)
    # Pin POSIX: on Windows a bare EACCES is a transient C-runtime sharing error.
    monkeypatch.setattr(sys, "platform", "linux")
    assert read_json(paths.record) is None


def test_gc_keeps_record_whose_read_outlasts_sharing_budget(tmp_path: Path, monkeypatch) -> None:
    _old_terminal(tmp_path, _EXEC_ID)
    paths = execution_paths(_EXEC_ID, booley_dir=tmp_path)
    hold_opens(monkeypatch, {paths.record: 99})
    gc_terminal_executions(tmp_path)
    assert paths.record.exists()


def test_cancellation_request_is_rewritten_when_the_cancel_read_stays_held(
    tmp_path: Path, monkeypatch
) -> None:
    paths = _protocol_paths(tmp_path)
    atomic_write_json(paths.cancel, {"force": False, "reason": "old", "signum": 2})
    hold_opens(monkeypatch, {paths.cancel: 2})  # the whole retry budget
    request_cancellation(paths, reason="again")  # a held read must not abort the loop
    assert json.loads(paths.cancel.read_bytes())["reason"] == "again"


def test_execution_paths_and_runtime_callers_ignore_warm_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    from tests.booley_checkouts_support import LAYOUTS, linked_worktree
    from tests.subprocess_budget import run_bounded_child

    from booley.agent_workspace import isolation
    from booley.core.booley_dir import reset_cache, resolve_booley_dir
    from booley.runtime.worktrees import worktree_state_dir

    request.addfinalizer(reset_cache)
    main, worktree = linked_worktree(tmp_path, monkeypatch, layout=LAYOUTS[0], runtime="host")
    other = tmp_path / "other"
    (other / ".booley").mkdir(parents=True)
    (other / ".booley" / "booley.toml").write_bytes(b'[project]\nname = "other"\n')
    (worktree / ".booley" / "booley.toml").write_bytes(b'[project]\nname = "worktree"\n')

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    resolve_booley_dir(other)
    monkeypatch.chdir(worktree)

    paths = execution_paths("a" * 32)
    assert (
        paths.root.resolve()
        == (main / ".booley" / ".runtime" / "executions" / ("a" * 32)).resolve()
    )
    assert not (main / ".booley" / ".runtime").exists()
    assert worktree_state_dir(worktree).resolve() == (main / ".booley").resolve()
    sub = worktree / "sub"
    sub.mkdir()
    other_booley = (other / ".booley").resolve()
    worktree_runtime = (worktree / ".booley" / ".runtime").resolve()
    for target in (worktree, sub):
        roots = {p.resolve() for p in isolation.owned_copy_roots(target)}
        assert not any(p.is_relative_to(other_booley) for p in roots)
        assert worktree_runtime in roots

    script = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "from booley.core.booley_dir import resolve_booley_dir\n"
        "from booley.runtime.shared_infra import load_rtl_config\n"
        "os.environ.pop('BOOLEY_DIR', None)\n"
        "resolve_booley_dir(Path(sys.argv[1]))\n"
        "os.chdir(sys.argv[2])\n"
        "assert load_rtl_config()['project']['name'] == 'worktree'\n"
    )
    result = run_bounded_child([sys.executable, "-c", script, str(other), str(worktree)])
    assert result.returncode == 0, result.stderr
