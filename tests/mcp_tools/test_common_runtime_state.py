"""Session and Job runtime state lives in the Main Booley Directory (#2603, ADR 0082)."""

from __future__ import annotations

import os
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from booley.core import booley_dir_parts
from booley.core.directories import RemovedDirectoryError, run_roots
from booley.core.timefmt import rfc3339_from_epoch, utc_now_rfc3339
from booley.mcp import (
    _endpoint_dispatch,
    caller_checkout,
    endpoint_config,
    endpoint_process,
    endpoint_validation,
    handle_pruning,
    registry,
)
from booley.mcp import server as mcp_server
from booley.mcp.call_context import CallContext
from booley.runtime import detached_job, execution_records, handles, job_records, job_slots
from booley.runtime.handles import HandleStore, register_job
from booley.runtime.pid import capture_process_identity
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.session_paths import session_jobs_dir
from booley.runtime.worktrees import untracked_common_paths
from tests import mcp_runner_fake
from tests.booley_checkouts_support import enter_worktree, isolate_git, main_project, snapshot
from tests.harness.doctor_environment_support import patch_doctor_environment
from tests.harness.doctor_run_support import findings, run_doctor
from tests.mcp_tools.reviewer_support import install_agent
from tests.mcp_tools.test_mcp_dispatch import _run_id_from
from tests.sandbox_venue_fake import place
from tests.time_budget import hang_guard_s


@pytest.fixture
def worktree(tmp_path, monkeypatch) -> Iterator[tuple[Path, Path]]:
    """``(Main Booley Directory, worktree)`` with the CWD in the worktree."""
    # Empty means unset, and monkeypatch restores the original after the server sets it.
    monkeypatch.setenv("BOOLEY_LOGS_DIR", "")
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", "")
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", "")
    yield enter_worktree(tmp_path, monkeypatch)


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
    thread.join(timeout=hang_guard_s())

    assert set(HandleStore(main).load().entries) == {"run-1"}


def test_servers_of_different_checkouts_keep_separate_logs(worktree, tmp_path, monkeypatch):
    main, _tree = worktree
    _configure_server_logs()
    worktree_logs = Path(os.environ["BOOLEY_LOGS_DIR"])
    monkeypatch.setenv("BOOLEY_LOGS_DIR", "")
    monkeypatch.chdir(main.parent)
    _configure_server_logs()
    main_logs = Path(os.environ["BOOLEY_LOGS_DIR"])
    # Both servers share the host's name, yet neither sees the other's Jobs or sessions.
    assert worktree_logs.parent == main_logs.parent == main / "common" / "job_logs"
    assert worktree_logs != main_logs

    proj_b = tmp_path / "project-b"
    (proj_b / ".booley").mkdir(parents=True)
    monkeypatch.setenv("BOOLEY_LOGS_DIR", "")
    monkeypatch.chdir(proj_b)
    _configure_server_logs()
    assert Path(os.environ["BOOLEY_LOGS_DIR"]).parent == proj_b / ".booley" / "common" / "job_logs"


@pytest.mark.parametrize("sandbox_like", [False, True], ids=["host", "sandbox"])
def test_reviewer_writes_evidence_to_main_and_no_review_state(
    worktree, tmp_path, monkeypatch, sandbox_like
):
    from booley.specialists.reviewer import ReviewerSpecialist

    main, tree = worktree
    env_dir = main if sandbox_like else None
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
    argv = ["--scope", "rtl/dut.sv", "--category", "rtl", "--focus", "bugs"]
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")  # the Sandbox spec hand-off
    agent = install_agent(monkeypatch)
    agent.answer({"issues": [issue]})
    if env_dir is None:
        monkeypatch.delenv("BOOLEY_DIR", raising=False)
    else:
        monkeypatch.setenv("BOOLEY_DIR", str(env_dir))
    for _ in range(2):
        result = ReviewerSpecialist().execute_cli(argv)
        assert result.exit_code == 0, result.outcome.report_text
        assert "RESULT: REVIEWED WITH FINDINGS" in result.outcome.report_text
    evidence = sorted((main / "common" / "reviewer-evidence").glob("*.json"))
    assert len(evidence) == 2
    fid = result.outcome.detail["issue_list"][0]["finding_id"]
    verdict = {
        "finding_id": fid,
        "verdict": "fixed",
        "evidence": {"file": "rtl/dut.sv", "line": 1, "reason": "ok"},
    }
    agent.answer([{"verdicts": [verdict]}])
    assert ReviewerSpecialist().execute_cli(["--recheck", str(evidence[0])]).exit_code == 0
    assert len(sorted((main / "common" / "reviewer-evidence").glob("*.json"))) == 3
    assert not (main / "common" / "reviewer-state").exists()
    assert not (main / "reviewer-state").exists()
    assert not (tree / ".booley" / "common").exists()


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


def test_job_slot_store_is_in_main(worktree, tmp_path, monkeypatch):
    main, tree = worktree
    unrelated = tmp_path / "unrelated" / ".booley"
    unrelated.mkdir(parents=True)

    root = main / "common" / "runtime" / "jobs" / "slots"
    assert job_slots.slots_dir() == root
    assert (main / "common" / ".gitignore").read_bytes() == b"*\n"
    # Private: the public claim path verifies an inherited execution against a live
    # supervisor's recorded process identity, which no test fake provides.
    verifier = job_slots._default_inherited_execution_verifier
    # Only the Main Booley Directory's root is canonical; verification itself is stubbed.
    monkeypatch.setattr(
        job_slots, "verify_inherited_execution_id", lambda *_a, booley_dir, **_kw: booley_dir
    )
    assert verifier("anything", root, 1) == main
    assert verifier("anything", tree / ".booley/common/runtime/jobs/slots", 1) is None

    term_id = "0" * 32
    cancel_id = "1" * 32
    from booley.core.atomic_files import atomic_write_json

    atomic_write_json(
        execution_records.execution_paths(term_id, booley_dir=main).record,
        {"state": "terminal", "tree_terminal": True},
    )
    atomic_write_json(
        execution_records.execution_paths(term_id, booley_dir=unrelated).record,
        {"state": "terminal", "tree_terminal": False},
    )
    execution_records.execution_paths(cancel_id, booley_dir=main).root.mkdir(parents=True)
    recovery = job_slots.SlotRecovery()
    assert recovery.execution_is_terminal(term_id) is True
    assert recovery.recover_execution(term_id) is True
    recovery.cancel_execution(cancel_id)
    assert execution_records.execution_paths(cancel_id, booley_dir=main).cancel.exists()
    assert not execution_records.execution_paths(cancel_id, booley_dir=unrelated).cancel.exists()
    assert not (tree / ".booley" / "common").exists()


def _assert_project_b_isolated(
    proj_b: Path, main_a: Path, uninit_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_dir = proj_b / ".booley"
    assert registry.selected_directory() == b_dir
    (b_dir / "config" / "tools").mkdir()
    (b_dir / "config" / "mcp_tools").rename(b_dir / "_mcp_tools")
    # Private: exercises per-request boundary re-check on a long-lived server.
    with pytest.raises(RuntimeError, match="retired"):
        mcp_server._validate_project_boundary(True)
    (b_dir / "config" / "tools").rmdir()
    (b_dir / "_mcp_tools").rename(b_dir / "config" / "mcp_tools")

    assert endpoint_config.get_endpoint_config() == ({}, {"sim": {"enabled": False}})
    monkeypatch.setenv("BOOLEY_DIR", str(b_dir))
    assert endpoint_config.get_endpoint_config(uninit_root) == ({}, {"sim": {"enabled": False}})
    assert [item.file for item in endpoint_validation.validate_custom_endpoints(uninit_root)] == [
        "broken.py"
    ]
    monkeypatch.delenv("BOOLEY_DIR", raising=False)

    # Without a session root, a Job runtime root falls back to the checkout's build/.
    assert endpoint_process.effective_runtime_root({}) == booley_dir_parts.BUILD.under(b_dir)
    assert not booley_dir_parts.BUILD.under(b_dir).exists()
    with monkeypatch.context() as scoped:
        scoped.delenv("BOOLEY_RUNTIME_DIR", raising=False)
        scoped.delenv("BOOLEY_LOGS_DIR", raising=False)
        child = endpoint_process.endpoint_subprocess_env(CallContext(proj_b, None, None, None, {}))
    assert child["BOOLEY_RUNTIME_DIR"] == str(booley_dir_parts.BUILD.under(b_dir))
    assert (b_dir / "build" / ".gitignore").read_bytes() == b"*\n"
    assert not (b_dir / ".runtime").exists()
    with run_roots(b_dir / "common" / ".runtime"), pytest.raises(RemovedDirectoryError):
        _endpoint_dispatch.resolve_transcript_dir("advisor", {"advisor": 0})
    b_transcript = _endpoint_dispatch.resolve_transcript_dir("advisor", {"advisor": 0})
    assert b_transcript == b_dir / "common" / ".runtime" / "transcripts" / "advisor" / "1"
    assert b_transcript.is_dir()
    assert (b_dir / "common" / ".gitignore").read_bytes() == b"*\n"
    assert not (main_a / ".booley" / "common" / ".runtime" / "transcripts" / "advisor").exists()

    register_job(b_dir, "sim-20200101T000000Z-1", "sim")
    thread = handle_pruning.prune_at_start()
    assert thread is not None
    thread.join(timeout=hang_guard_s())
    assert HandleStore(b_dir).load().entries == {}

    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", "0")
    mcp_runner_fake.install(monkeypatch, (0, "DONE", "", False))
    payload = mcp_runner_fake.call(
        mcp_runner_fake.application(monkeypatch, proj_b), "reviewer", {}
    )
    run_id = _run_id_from("\n".join(block.text for block in payload.content))
    assert set(HandleStore(b_dir).load().entries) == {run_id}
    assert not HandleStore(main_a / ".booley").path.exists()


def test_long_lived_mcp_server_isolates_projects_and_worktree_routing(tmp_path, monkeypatch):
    isolate_git(tmp_path, monkeypatch)
    for var in ("BOOLEY_LOGS_DIR", "BOOLEY_RUNTIME_DIR", "BOOLEY_SLOTS_DIR"):
        monkeypatch.setenv(var, "")
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("BOOLEY_MCP_NESTED", raising=False)
    main_a = main_project(tmp_path / "proj-a")
    wt_a = snapshot(main_a)
    (wt_a / ".booley" / "config" / "booley.toml").write_text(
        "[flows.lint]\nenabled = false\n", encoding="utf-8", newline="\n"
    )
    assert caller_checkout.routable_checkout(wt_a, server_cwd=main_a) == wt_a
    assert endpoint_config.get_endpoint_config(wt_a) == ({}, {"lint": {"enabled": False}})
    monkeypatch.chdir(wt_a)
    main_common = main_a / ".booley" / "common"
    assert job_slots.slots_dir() == main_common / "runtime" / "jobs" / "slots"

    counts = {"reviewer": 0}
    tdir = _endpoint_dispatch.resolve_transcript_dir("reviewer", counts)
    assert tdir == main_common / ".runtime" / "transcripts" / "reviewer" / "1"
    assert not (wt_a / ".booley" / "common").exists()
    assert untracked_common_paths(wt_a, wt_a / ".booley") == []

    removed = tmp_path / "removed-runtime"
    with run_roots(removed), pytest.raises(RemovedDirectoryError):
        monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(removed))
        _endpoint_dispatch.resolve_transcript_dir("reviewer", counts)
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", "")

    proj_b = tmp_path / "proj-b"
    b_dir = proj_b / ".booley"
    (b_dir / "config" / "mcp_tools").mkdir(parents=True)
    (b_dir / "config" / "booley.toml").write_text(
        "[flows.sim]\nenabled = false\n", encoding="utf-8", newline="\n"
    )
    (b_dir / "config" / "mcp_tools" / "broken.py").write_text(
        "def bad(:\n", encoding="utf-8", newline="\n"
    )
    uninit_root = tmp_path / "uninit-root"
    uninit_root.mkdir()
    monkeypatch.chdir(proj_b)
    _assert_project_b_isolated(proj_b, main_a, uninit_root, monkeypatch)


def test_detached_job_release_token_uses_common_booley_dir(worktree, tmp_path, monkeypatch):
    from booley.core.atomic_files import atomic_write_json

    main, tree = worktree
    unrelated = tmp_path / "unrelated" / ".booley"
    unrelated.mkdir(parents=True)

    supervisor = capture_process_identity(os.getpid())
    assert supervisor is not None
    exec_id = "a" * 32
    paths = execution_records.execution_paths(exec_id, booley_dir=main)
    atomic_write_json(
        paths.record,
        {
            "schema_version": execution_records.PROTOCOL_VERSION,
            "state": "running",
            "supervisor": supervisor.to_payload(),
            "leader": None,
            "runtime_identity": supervisor.identity_scope,
            "exit_code": None,
            "terminal_cause": None,
            "tree_terminal": False,
            "updated_at": utc_now_rfc3339(),
        },
    )
    monkeypatch.setenv(execution_records.RUNTIME_EXECUTION_ENV, exec_id)

    jobs_root = tmp_path / "jobs"
    jobs_root.mkdir()
    run_id = "detached-1"
    job_records.write_record(
        job_records.JobRecord(run_id, "sim", utc_now_rfc3339(), 30), root=jobs_root
    )
    detached_job.spawn(
        [sys.executable, "-c", "pass"], tmp_path / "worker.log", jobs_root=jobs_root, run_id=run_id
    )
    deadline = time.monotonic() + hang_guard_s()
    while time.monotonic() < deadline:
        rec = job_records.read_record(run_id, jobs_root)
        if rec is not None and rec.status == job_records.STATUS_FAILED:
            break
        time.sleep(0.02)
    for t in threading.enumerate():
        if t.name == "detached-job-reaper":
            t.join(timeout=hang_guard_s())

    assert execution_records.read_release_tokens(paths)
    assert not execution_records.execution_paths(
        exec_id, booley_dir=tree / ".booley"
    ).root.exists()
    assert not execution_records.execution_paths(exec_id, booley_dir=unrelated).root.exists()


def test_doctor_warns_about_main_handle_map_from_a_worktree(worktree, monkeypatch):
    main, tree = worktree
    handle_map = HandleStore(main).path
    handle_map.parent.mkdir(parents=True, exist_ok=True)
    with handle_map.open("wb") as stream:
        stream.truncate(handles.MAP_WARN_BYTES + 1)
    patch_doctor_environment(monkeypatch, tree, tree / ".booley")

    found = findings(run_doctor(tree), "handles.map-size")

    assert found and str(handle_map) in found[0].message
