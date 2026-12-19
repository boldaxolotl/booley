"""Cases from ``test_execution_records.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from tests.runtime.test_execution_records import _old_terminal

from booley.core.atomic_files import atomic_write_json
from booley.runtime.execution_records import execution_paths, gc_terminal_executions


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


def test_gc_fails_closed_on_symlinked_admission_db(tmp_path: Path) -> None:
    from booley.runtime import admission_db

    pinned = "a" * 32
    _old_terminal(tmp_path, pinned)
    db_path = admission_db.admission_db_path(tmp_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.symlink_to(tmp_path / "missing-target.db")

    assert gc_terminal_executions(tmp_path, now=1_000_000, retention_seconds=10) == []
    assert execution_paths(pinned, booley_dir=tmp_path).root.exists()
