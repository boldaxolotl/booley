"""`booley resources` and its writer share one Job resource history per Project."""

from __future__ import annotations

import argparse
import json
import os

import pytest

from booley.core.timefmt import utc_now_rfc3339
from booley.flows import job_resources
from booley.harness import resources_cli
from booley.runtime import admission_db, job_slots, resource_history
from tests.booley_checkouts_support import LAYOUTS, RUNTIMES, linked_worktree

SAMPLE = {
    "key": {"target": "core", "phase": "sim", "flags": [], "test_run": ""},
    "solo": False,
    "container_peak_delta_mb": None,
    "peak_memory_mb": 10.0,
    "wall_s": 1.0,
    "finished_at": utc_now_rfc3339(),
}


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize("layout", LAYOUTS)
def test_history_is_written_and_read_in_main_from_a_worktree(
    tmp_path, monkeypatch, capsys, layout, runtime
):
    """Resource history is Common Booley State: a worktree neither forks nor hides it."""
    main, worktree = linked_worktree(tmp_path, monkeypatch, layout=layout, runtime=runtime)
    main_db = main / ".booley" / "common" / "runtime" / "jobs" / "slots" / "admission.db"
    worktree_db = worktree / ".booley" / "common" / "runtime" / "jobs" / "slots" / "admission.db"
    monkeypatch.chdir(worktree)
    monkeypatch.setattr(job_resources, "history_records", lambda *_args: [SAMPLE])
    gitignore = main / ".booley" / "common" / ".gitignore"

    assert resources_cli.run(argparse.Namespace(json=False), worktree) == 0
    assert "No Job resource history yet" in capsys.readouterr().out
    assert not main_db.exists() and not worktree_db.exists()
    assert not gitignore.exists()  # a read creates nothing in common/

    job_resources.record_command("sim", None, (), None, None)  # type: ignore[arg-type]

    assert main_db.is_file() and not worktree_db.exists()
    assert gitignore.read_bytes() == b"*\n"
    assert len(resource_history.load_records(main / ".booley")) == 1
    assert not resource_history.history_path(worktree / ".booley").exists()
    assert resources_cli.run(argparse.Namespace(json=False), main) == 0
    main_text = capsys.readouterr().out
    assert resources_cli.run(argparse.Namespace(json=False), worktree) == 0
    worktree_text = capsys.readouterr().out
    assert worktree_text == main_text and "core sim: 1 run" in worktree_text
    assert resources_cli.run(argparse.Namespace(json=True), main) == 0
    main_json = capsys.readouterr().out
    assert resources_cli.run(argparse.Namespace(json=True), worktree) == 0
    worktree_json = capsys.readouterr().out
    assert worktree_json == main_json
    assert [summary["runs"] for summary in json.loads(worktree_json)] == [1]
    assert not worktree_db.exists()


def test_resources_cli_reads_alongside_active_admission_wal_transaction(
    tmp_path, monkeypatch, capsys
) -> None:
    """AC5: `booley resources` reads cleanly alongside an active admission WAL write transaction."""
    main, _worktree = linked_worktree(
        tmp_path, monkeypatch, layout=LAYOUTS[0], runtime=RUNTIMES[0]
    )
    booley_dir = main / ".booley"
    db_path = admission_db.admission_db_path(booley_dir)
    resource_history.append_records(booley_dir, [SAMPLE])

    store = job_slots.SlotStore(job_slots.project_slots_dir(booley_dir))
    token = store.submit(
        job_slots.CLASS_MEMORY,
        pid=os.getpid(),
        memory=job_slots.MemoryClaim(1000.0, reservation_mb=200.0),
    )
    with admission_db.open_read(db_path) as conn:
        assert "claims" in admission_db.list_user_tables(conn)

    # Hold an active WAL write transaction on claims while `booley resources` reads resource_history.
    with admission_db.open_write(db_path) as conn:
        conn.execute(
            "UPDATE claims SET lease_generation = lease_generation + 1 WHERE lease_id = ?",
            (token.lease_id,),
        )
        assert resources_cli.run(argparse.Namespace(json=True), main) == 0
        payload = json.loads(capsys.readouterr().out)
        assert [summary["runs"] for summary in payload] == [1]
