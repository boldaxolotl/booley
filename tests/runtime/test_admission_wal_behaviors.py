"""Ordinary SQLite WAL admission coexistence, error-handling, and waiter behaviors."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from booley.runtime import admission_db, job_slots, resource_history
from booley.runtime.job_observation import JobObserver


def _remove_db_files(db_path: Path) -> None:
    for path in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        path.unlink(missing_ok=True)


def test_open_read_refuses_symlinked_admission_db(tmp_path: Path) -> None:
    target = tmp_path / "real.db"
    with admission_db.open_write(target) as conn:
        admission_db.ensure_claims_schema(conn, target)
    link = tmp_path / "admission.db"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    with pytest.raises(OSError, match="symlinked"), admission_db.open_read(link):
        pass


def test_job_observer_degrades_gracefully_on_corrupt_admission_db(tmp_path: Path) -> None:
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    db_path = admission_db.admission_db_path(booley_dir)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"corrupt-admission-db")
    jobs_root = booley_dir / "common" / "runtime" / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)

    observer = JobObserver(booley_dir, slots_root=db_path.parent, proc_root=tmp_path / "proc")
    snapshot = observer.read([jobs_root])

    assert snapshot.jobs == ()
    assert snapshot.diagnostics == ()


def test_slot_store_operations_with_missing_or_history_only_db(tmp_path: Path) -> None:
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    slots_root = job_slots.slots_dir(booley_dir)
    assert slots_root is not None
    store = job_slots.SlotStore(slots_root)
    claim = job_slots.MemoryClaim(budget_mb=2048.0, reservation_mb=512.0)
    token = store.acquire(job_slots.CLASS_MEMORY, pid=os.getpid(), memory=claim)
    db_path = admission_db.slots_db_path(slots_root)
    _remove_db_files(db_path)

    assert store.execution_token_absent(job_slots.CLASS_MEMORY, "exec-missing") is True
    assert store.token_absent(token) is True
    assert store.begin_token_recovery(token) is False

    resource_history.append_records(
        booley_dir,
        [
            {
                "key": {"phase": "sim", "target": "t", "test_run": "", "flags": []},
                "finished_at": "2026-10-08T09:00:00Z",
                "wall_s": 1.0,
            }
        ],
    )
    assert db_path.exists()
    assert store.renew(token) is False
    assert token.lease_health.lost.is_set()
    assert store.shrink_reservation(token, 100.0) is False
    store.release(token)
    assert store.execution_token_absent(job_slots.CLASS_MEMORY, "exec-1") is True
    assert store.token_absent(token) is True
    assert store.begin_token_recovery(token) is False


def test_execution_token_absent_tracks_active_and_released_claims(tmp_path: Path) -> None:
    store = job_slots.SlotStore(tmp_path / "slots")
    claim = job_slots.MemoryClaim(budget_mb=2048.0, reservation_mb=256.0)
    exec_id = "a" * 32
    token = store.acquire(
        job_slots.CLASS_MEMORY, pid=os.getpid(), memory=claim, execution_id=exec_id
    )

    assert store.execution_token_absent(job_slots.CLASS_MEMORY, exec_id) is False
    store.release(token)
    assert store.execution_token_absent(job_slots.CLASS_MEMORY, exec_id) is True


def test_slot_store_operations_handle_corrupt_admission_db(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    slots_root = tmp_path / "slots"
    store = job_slots.SlotStore(slots_root)
    claim = job_slots.MemoryClaim(budget_mb=2048.0, reservation_mb=512.0)
    exec_id = "b" * 32
    token = store.acquire(
        job_slots.CLASS_MEMORY, pid=os.getpid(), memory=claim, execution_id=exec_id
    )
    db_path = admission_db.slots_db_path(slots_root)
    _remove_db_files(db_path)
    db_path.write_bytes(b"corrupt-sqlite-bytes")

    assert store.renew(token) is False
    assert token.lease_health.lost.is_set()
    assert store.shrink_reservation(token, 100.0) is False
    assert store.execution_token_absent(job_slots.CLASS_MEMORY, exec_id) is False
    assert store.token_absent(token) is False
    store.release(token)
    assert "Could not release Memory Reservation" in caplog.text


def test_submit_succeeding_already_shrunk_parent_allocates_new_sequence(tmp_path: Path) -> None:
    store = job_slots.SlotStore(tmp_path / "slots")
    parent_claim = job_slots.MemoryClaim(budget_mb=2048.0, reservation_mb=1024.0)
    parent = store.acquire(job_slots.CLASS_MEMORY, pid=os.getpid(), memory=parent_claim)
    stale_parent = replace(parent, memory=parent_claim)
    assert store.shrink_reservation(parent, 0.0) is True

    child_claim = job_slots.MemoryClaim(budget_mb=2048.0, reservation_mb=512.0)
    child = store.acquire(
        job_slots.CLASS_MEMORY, pid=os.getpid(), memory=child_claim, succeeds=stale_parent
    )

    assert child.seq > parent.seq
    store.release(child)
    store.release(parent)


def test_waiter_replan_exits_cleanly_when_waiter_is_withdrawn(tmp_path: Path) -> None:
    store = job_slots.SlotStore(tmp_path / "slots")
    blocker = store.acquire(
        job_slots.CLASS_MEMORY,
        pid=os.getpid(),
        memory=job_slots.MemoryClaim(budget_mb=1024.0, reservation_mb=900.0),
    )

    def replan_after_cancel(held: job_slots.MemoryClaim) -> job_slots.MemoryClaim:
        _, waiters = store.observe(job_slots.CLASS_MEMORY)
        for waiter in waiters:
            store.cancel_waiter_token(waiter)
        return replace(held, reservation_mb=400.0)

    with pytest.raises(job_slots.ClaimLostError):
        store.acquire(
            job_slots.CLASS_MEMORY,
            pid=os.getpid(),
            memory=job_slots.MemoryClaim(budget_mb=1024.0, reservation_mb=500.0),
            replan=replan_after_cancel,
            poll_interval=0.01,
        )
    store.release(blocker)
