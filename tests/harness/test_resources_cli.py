"""`booley resources` and its writer share one Job resource history per Project."""

from __future__ import annotations

import argparse
import json

import pytest

from booley.core.timefmt import utc_now_rfc3339
from booley.flows import job_resources
from booley.harness import resources_cli
from booley.runtime import resource_history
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
    main_db = main / ".booley" / "runtime" / "jobs" / "slots" / "admission.db"
    worktree_db = worktree / ".booley" / "runtime" / "jobs" / "slots" / "admission.db"
    monkeypatch.chdir(worktree)
    monkeypatch.setattr(job_resources, "history_records", lambda *_args: [SAMPLE])

    assert resources_cli.run(argparse.Namespace(json=False), worktree) == 0
    assert "No Job resource history yet" in capsys.readouterr().out
    assert not main_db.exists() and not worktree_db.exists()

    job_resources.record_command("sim", None, (), None, None)  # type: ignore[arg-type]

    assert main_db.is_file() and not worktree_db.exists()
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
