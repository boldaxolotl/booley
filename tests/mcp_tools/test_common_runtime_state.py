"""Session and Job runtime state lives in the Main Booley Directory (#2603, ADR 0082)."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from booley.mcp import handle_pruning
from booley.runtime import handles, job_records, job_slots
from booley.runtime.booley_dir import reset_cache
from booley.runtime.handles import HandleStore, register_job
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.session_paths import session_jobs_dir
from booley.runtime.timefmt import rfc3339_from_epoch
from tests import mcp_runner_fake
from tests.booley_checkouts_support import enter_worktree
from tests.harness.doctor_environment_support import patch_doctor_environment
from tests.harness.doctor_run_support import findings, run_doctor
from tests.mcp_tools.reviewer_support import install_agent
from tests.sandbox_venue_fake import place

try:
    from booley.mcp import server as mcp_server
except ImportError:
    pytest.skip("mcp package not installed", allow_module_level=True)

from tests.mcp_tools.test_mcp_dispatch import _run_id_from


@pytest.fixture
def worktree(tmp_path, monkeypatch) -> Iterator[tuple[Path, Path]]:
    """``(Main Booley Directory, worktree)`` with the CWD in the worktree."""
    # Empty means unset, and monkeypatch restores the original after the server sets it.
    monkeypatch.setenv("BOOLEY_LOGS_DIR", "")
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", "")
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", "")
    yield enter_worktree(tmp_path, monkeypatch)
    reset_cache()


def _configure_server_logs() -> None:
    # Private: only `_main` and `_run_http` call it, and both serve until the client leaves.
    mcp_server._maybe_configure_job_logs_dir()


def test_start_prune_keeps_main_handles_of_jobs_a_worktree_server_wrote(worktree, monkeypatch):
    main, _worktree = worktree
    _configure_server_logs()
    live = job_records.JobRecord("run-1", "sim", rfc3339_from_epoch(time.time()), 60)
    job_records.write_record(live, session_jobs_dir())
    register_job(main, "run-1", "sim")
    register_job(main, "gone-1", "sim")

    # Another server reading the Project's Main Booley Directory.
    monkeypatch.delenv("BOOLEY_LOGS_DIR")
    thread = handle_pruning.prune_at_start()
    assert thread is not None
    thread.join(timeout=30)

    assert set(HandleStore(main).load().entries) == {"run-1"}


def test_servers_of_different_checkouts_keep_separate_logs(worktree, monkeypatch):
    main, _tree = worktree
    _configure_server_logs()
    worktree_logs = Path(os.environ["BOOLEY_LOGS_DIR"])
    monkeypatch.setenv("BOOLEY_LOGS_DIR", "")
    monkeypatch.chdir(main.parent)
    reset_cache()
    _configure_server_logs()
    main_logs = Path(os.environ["BOOLEY_LOGS_DIR"])
    # Both servers share the host's name, yet neither sees the other's Jobs or sessions.
    assert worktree_logs.parent == main_logs.parent == main / "job_logs"
    assert worktree_logs != main_logs


@pytest.mark.parametrize("sandbox_like", [False, True], ids=["host", "sandbox"])
def test_reviewer_writes_evidence_to_main_and_no_review_state(worktree, monkeypatch, sandbox_like):
    from booley.specialists.reviewer import ReviewerSpecialist

    main, tree = worktree
    if sandbox_like:
        monkeypatch.setenv("BOOLEY_DIR", str(main))
        reset_cache()
    (tree / "rtl").mkdir()
    (tree / "rtl/dut.sv").write_bytes(b"module dut; endmodule\n")
    issue = {
        "severity": "MAJOR",
        "confidence": "HIGH",
        "category": "bugs",
        "file": "rtl/dut.sv",
        "line": 1,
        "summary": "Wrong reset value",
        "kind": "code_defect",
        "disposition": "current",
        "ticket_clause": "Reset clears output",
    }
    argv = ["--work-dir", str(tree), "--scope", "rtl/dut.sv", "--category", "rtl"]
    argv += ["--focus", "bugs"]
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.setenv("BOOLEY_PRIMARY_PROVIDER", "claude")  # the Sandbox spec hand-off
    install_agent(monkeypatch).answer({"issues": [issue]})
    for _ in range(2):
        result = ReviewerSpecialist().execute_cli(argv)
        assert result.exit_code == 0, result.outcome.report_text
        assert "RESULT: REVIEWED WITH FINDINGS" in result.outcome.report_text
    evidence = sorted((main / "reviewer-evidence").glob("*.json"))
    assert len(evidence) == 2
    assert not (main / "reviewer-state").exists()


def test_unbound_job_handle_registers_in_main(worktree, monkeypatch):
    main, tree = worktree
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tree.parent / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", "0")
    mcp_runner_fake.install(monkeypatch, (0, "DONE", "", False))
    app = mcp_runner_fake.application(monkeypatch, tree)

    payload = mcp_runner_fake.call(app, "reviewer", {})

    run_id = _run_id_from("\n".join(block.text for block in payload.content))
    assert set(HandleStore(main).load().entries) == {run_id}
    assert not HandleStore(tree / ".booley").path.exists()


def test_job_slot_store_is_in_main(worktree, monkeypatch):
    main, tree = worktree
    root = main / "runtime" / "jobs" / "slots"
    assert job_slots.slots_dir() == root
    # Private: the public claim path verifies an inherited execution against a live
    # supervisor's recorded process identity, which no test fake provides.
    verifier = job_slots._default_inherited_execution_verifier
    # Only the Main Booley Directory's root is canonical; verification itself is stubbed.
    monkeypatch.setattr(
        job_slots, "verify_inherited_execution_id", lambda *_a, booley_dir, **_kw: booley_dir
    )
    assert verifier("anything", root, 1) == main
    assert verifier("anything", tree / ".booley/runtime/jobs/slots", 1) is None


def test_doctor_warns_about_main_handle_map_from_a_worktree(worktree, monkeypatch):
    main, tree = worktree
    handle_map = HandleStore(main).path
    handle_map.parent.mkdir(parents=True, exist_ok=True)
    with handle_map.open("wb") as stream:
        stream.truncate(handles.MAP_WARN_BYTES + 1)
    patch_doctor_environment(monkeypatch, tree, tree / ".booley")

    found = findings(run_doctor(tree), "handles.map-size")

    assert found and str(handle_map) in found[0].message
