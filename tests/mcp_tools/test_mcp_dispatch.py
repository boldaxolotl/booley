"""Tests for MCP tool dispatch, Jobs and tool results."""

from __future__ import annotations

import asyncio
import errno
import functools
import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from booley.core.booley_dir import reset_cache
from booley.flows import progress_lifecycle
from booley.flows.sim.flow import SimulateFlow
from booley.mcp import catalog, catalog_worker, endpoint_process, job_lifecycle
from booley.mcp.application import McpApplication, McpToolPayload
from booley.mcp.base import McpTool
from booley.mcp.flow_adapter import flow_schema
from booley.mcp.job_lifecycle import JobPoll
from booley.mcp.registry import discover_mcp_tools
from booley.mcp.report_encoding import ReportEncoder
from booley.runtime.session_paths import session_jobs_dir
from tests import mcp_runner_fake
from tests.booley_checkouts_support import isolate_git, main_project, snapshot
from tests.flows.sim.test_verilator_build_reuse_record import flow_project
from tests.flows.test_progress_lifecycle import _write_progress
from tests.host_platform_fake import use_sys_platform
from tests.runtime.test_sandbox_layout import project_alias
from tests.sharing_error_support import flaky, hold_opens, no_retry_delay
from tests.time_budget import hang_guard_s, scaled

__all__ = ["flow_project", "project_alias"]

# Poll window the blocked fake job must not beat (the poll answers RUNNING / queued).
_SHORT_POLL_S = scaled(0.05)

# mcp_server.py lives at src/ root, outside the endpoints package
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

try:
    from booley.mcp import server as mcp_server
except ImportError:
    pytest.skip("mcp package not installed", allow_module_level=True)

from booley.mcp.call_context import CallContext, resolve_call_context
from booley.runtime import job_records as jobrec
from booley.runtime import job_slots


def _call_ctx() -> CallContext:
    """Call context of an argument-free tool call in the current environment."""
    return resolve_call_context({})


def _seed_report(tmp_path: Path, endpoint: str, report: dict) -> Path:
    """Write a flat + numbered endpoint report under a fresh flow-reports tree."""
    reports = tmp_path / "flow-reports"
    (reports / endpoint / "1").mkdir(parents=True, exist_ok=True)
    text = json.dumps(report)
    (reports / f"{endpoint}.json").write_text(text, encoding="utf-8")
    (reports / endpoint / "1" / "report.json").write_text(text, encoding="utf-8")
    return reports


def _utc_stamp(offset_s: float = 0.0) -> str:
    """A record/report-format UTC stamp offset from now (for freshness tests)."""
    from datetime import UTC, datetime, timedelta

    return (datetime.now(UTC) + timedelta(seconds=offset_s)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture()
def _report_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BOOLEY_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path))
    # Slot store is project-scoped in production; pin it to tmp for tests.
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "jobs" / "slots"))
    return tmp_path


# PID the fake Job child reports: above Linux PID_MAX_LIMIT, so no live process owns it.
_FAKE_CHILD_PID = 4_194_305
_STRUCTURED_LIMIT = 64 * 1024  # the structuredContent budget, in JSON bytes
_BIG = "x" * (70 * 1024)  # report text past that budget

# A project-defined endpoint: not memory-admitted, so a call runs it inline.
_INLINE_TOOL = {
    "name": "probe",
    "module": "probe",
    "description": "Inline endpoint",
    "default_timeout": 15,
    "schema": {
        "type": "object",
        "properties": {
            "target": {"type": "string"},
            "count": {"type": "integer"},
            "trace": {"type": "boolean"},
            "waves": {"type": "boolean"},
            "tag": {"type": "array", "items": {"type": "string"}},
            "tb_top": {"type": "string"},
            "work_dir": {"type": "string"},
        },
    },
}


@pytest.mark.parametrize("exit_code", [0, 1, 2])
def test_inline_call_forwards_arguments_and_exit_status(monkeypatch, tmp_path, exit_code):
    """Any nonzero exit is an MCP error (#734)."""
    calls = mcp_runner_fake.install(monkeypatch, (exit_code, "done", "", False))
    app = mcp_runner_fake.application(monkeypatch, tmp_path, definitions=[_INLINE_TOOL])
    arguments = {"target": "sim", "count": 42, "trace": True, "waves": False, "tb_top": "tb"}

    payload = mcp_runner_fake.call(app, "probe", {**arguments, "tag": ["a", "b"]})

    assert payload.is_error is (exit_code != 0)
    assert payload.content[0].text == f"EXIT_CODE: {exit_code}\n\n--- stdout ---\ndone"
    (call,) = calls
    assert " ".join(call.cmd[3:]) == "--target sim --count 42 --trace --tb-top tb --tag a --tag b"
    # Neither a Flow nor a Specialist: run directly, without the Job manager's hooks.
    assert set(call.kwargs) == {"timeout", "env"}
    assert call.kwargs["timeout"] == 15
    assert len(call.kwargs["env"]["BOOLEY_DISPLAY_INVOCATION_ID"]) == 32  # a fresh uuid4 hex


@pytest.mark.parametrize(
    ("work_dir", "refusal"),
    [
        pytest.param("{root}", None, id="session-workspace"),
        pytest.param("main/.booley/worktrees/s1", None, id="relative-linked-worktree"),
        pytest.param("{root}/missing", "does not exist", id="missing"),
        pytest.param("{root}/main/.booley", "not the root of a linked git worktree", id="plain"),
        pytest.param("{root}/main", "not the root of a linked git worktree", id="main-clone"),
    ],
)
def test_work_dir_must_be_the_workspace_or_a_linked_worktree_root(
    monkeypatch, tmp_path, work_dir, refusal
):
    """Report fetch refuses the same work_dir a run refuses (#1321)."""
    isolate_git(tmp_path, monkeypatch)
    snapshot(main_project(tmp_path))
    calls = mcp_runner_fake.install(monkeypatch)
    app = mcp_runner_fake.application(monkeypatch, tmp_path, definitions=[_INLINE_TOOL])
    arguments = {"work_dir": work_dir.format(root=tmp_path)}

    run = mcp_runner_fake.call(app, "probe", arguments)
    fetch = mcp_runner_fake.call(app, "booley_report", arguments)

    assert run.is_error is fetch.is_error is (refusal is not None)
    if refusal is None:
        assert len(calls) == 1
    else:
        assert refusal in run.content[0].text and refusal in fetch.content[0].text
        assert calls == []


def test_flow_timeout_error_is_refused_before_spawn(monkeypatch, tmp_path):
    """A budget the planner rejects is an MCP error result, not a protocol error (#734)."""
    calls = mcp_runner_fake.install(monkeypatch)
    tool = {**_INLINE_TOOL, "default_timeout": "soon"}  # the planner raises ValueError
    app = mcp_runner_fake.application(monkeypatch, tmp_path, definitions=[tool])

    payload = mcp_runner_fake.call(app, "probe", {})

    assert payload.is_error
    assert payload.content[0].text.startswith("ERROR: invalid Flow timeout:")
    assert calls == []


def test_inline_flow_publishes_a_running_job_record(monkeypatch, tmp_path):
    started, gate = asyncio.Event(), asyncio.Event()
    mcp_runner_fake.install(monkeypatch, pid=os.getpid(), started=started, gate=gate)
    flow = {**_INLINE_TOOL, "is_flow": True}
    app = mcp_runner_fake.application(monkeypatch, tmp_path, definitions=[flow])

    async def scenario():
        task = asyncio.create_task(app.call_tool("probe", {}))
        await asyncio.wait_for(started.wait(), hang_guard_s())
        active = jobrec.list_records(session_jobs_dir())
        gate.set()
        await task
        return active, jobrec.list_records(session_jobs_dir())

    active, remaining = asyncio.run(scenario())
    assert [(rec.endpoint, rec.status) for rec in active] == [("probe", jobrec.STATUS_RUNNING)]
    assert remaining == []


_SIM_CARD = "```text\nflow: sim\ntarget: lite\npassed: False\n```\n--- report ---\nRESULT: FAIL"
_SIM_REPORT = {"flow": "sim", "target": "lite", "passed": False, "report_text": "RESULT: FAIL"}


_SIM_FOUND = {"reports": [_SIM_REPORT], "passed": False}


@pytest.mark.parametrize(
    ("seeded", "arguments", "card", "structured"),
    [
        pytest.param(True, {"endpoint": "sim"}, _SIM_CARD, _SIM_FOUND, id="endpoint"),
        pytest.param(True, {"endpoint": "   "}, _SIM_CARD, _SIM_FOUND, id="blank-is-latest"),
        pytest.param(
            True,
            {"endpoint": "lint"},
            "```text\nflow: lint\n```",
            {"reports": [{"flow": "lint"}]},
            id="report-without-text",
        ),
        pytest.param(
            True,
            {"endpoint": "fpga"},
            "No completed run report found for endpoint 'fpga'. Reports on disk: lint, sim.",
            None,
            id="other-endpoint",
        ),
        pytest.param(
            False,
            {},
            "No completed run report found. No endpoint reports have been written in this run yet.",
            None,
            id="no-reports",
        ),
    ],
)
def test_report_tool_fetches_the_latest_report(
    monkeypatch, tmp_path, seeded, arguments, card, structured
):
    app = mcp_runner_fake.application(monkeypatch, tmp_path)
    if seeded:
        lint = _seed_report(tmp_path / "runtime", "lint", {"flow": "lint"})
        os.utime(lint / "lint" / "1" / "report.json", (0, 0))  # older than the sim report
        _seed_report(tmp_path / "runtime", "sim", _SIM_REPORT)

    payload = mcp_runner_fake.call(app, "booley_report", arguments)

    assert payload.content[0].text == card
    assert payload.structured_content == structured


def test_report_tool_is_hidden_outside_the_allowlist(monkeypatch):
    monkeypatch.delenv("BOOLEY_MCP_DEVELOPER_AGENT", raising=False)
    monkeypatch.setenv("BOOLEY_MCP_TOOLS", "sim")
    assert catalog.report_visible(catalog.Exposure.from_mapping(os.environ)) is False


@pytest.mark.parametrize(
    ("tool", "arguments", "exit_code", "fresh"),
    [
        pytest.param("sim", {"target": "x"}, 0, True, id="fresh-report-attaches"),
        pytest.param("sim", {"target": "x"}, 0, False, id="stale-report-stays-text-only"),
        pytest.param("reviewer", {}, 1, True, id="specialist-exit-1"),
        pytest.param("reviewer", {}, 2, False, id="specialist-exit-2"),
    ],
)
def test_job_result_attaches_only_its_own_report(
    monkeypatch, tmp_path, tool, arguments, exit_code, fresh
):
    """A report predating the Job must not vouch for it; a nonzero exit is an MCP error (#734)."""

    async def child(cmd, *, env, **_kwargs):
        stamp = {"run_id": env["BOOLEY_RUN_ID"]} if fresh else {"timestamp": _utc_stamp(-3600)}
        _seed_report(tmp_path / "runtime", tool, {"flow": tool, "passed": True, **stamp})
        return (exit_code, "CHILD OUT", "", False)

    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    mcp_runner_fake.install(monkeypatch, child, pid=_FAKE_CHILD_PID)
    app = mcp_runner_fake.application(monkeypatch, tmp_path)

    payload = mcp_runner_fake.call(app, tool, arguments)

    assert payload.is_error is (exit_code != 0)
    assert payload.content[0].text.startswith(f"EXIT_CODE: {exit_code}")
    assert "CHILD OUT" in payload.content[0].text
    structured = payload.structured_content
    assert (structured is not None and structured["passed"]) is fresh


def test_requeued_job_result_shows_only_the_final_attempts_output():
    # A Job requeued after an OOM kill prints a marker line between the killed
    # attempt's output and the final attempt's; the agent reads from the marker on.
    marker = "[requeue] requeued after out-of-memory; the output above is from the killed attempt"

    result = ReportEncoder().text_result(
        0, f"attempt 1 verdict\n{marker}\nattempt 2 verdict\n", ""
    )

    assert result == f"EXIT_CODE: 0\n\n--- stdout ---\n{marker}\nattempt 2 verdict\n"


_COVERAGE_HEADLINE = (
    "sim_custom: simulation PASS · coverage collection COMPLETE · "
    "evaluation FAIL (branch: observed 1/2 points; displayed 50%; minimum 80%) "
    "(Simulation Record record-123)"
)


@pytest.mark.parametrize(
    ("stdout", "report_text"),
    [
        pytest.param("RESULT: PASS", "RESULT: PASS\n", id="trailing-newline"),
        pytest.param(f"running...\n{_COVERAGE_HEADLINE}\n", _COVERAGE_HEADLINE, id="#747"),
    ],
)
def test_report_text_is_shown_exactly_once(stdout, report_text):
    result = ReportEncoder().text_result(1, stdout, "", {"report_text": report_text})

    assert result.count(report_text.strip()) == 1
    assert "report_text:" not in result


def test_stderr_cap_override_keeps_the_tail(monkeypatch):
    monkeypatch.setenv("BOOLEY_MCP_MAX_STDERR_BYTES", "100")

    result = ReportEncoder().text_result(1, "", "y" * 200 + "z" * 100)

    assert result == "EXIT_CODE: 1\n\n--- stderr ---\n" + "z" * 100


def test_stderr_cap_override_bounds_the_captured_child_output(monkeypatch, _report_env):
    monkeypatch.setenv("BOOLEY_MCP_MAX_STDERR_BYTES", "25")  # capture cap: 4 x 25 bytes
    command = [sys.executable, "-c", "import sys; sys.stderr.write('y' * 900 + 'z' * 100)"]
    jobs = job_lifecycle.JobLifecycle()

    run = jobs.run_synchronous("lint", command, hang_guard_s(), context=_call_ctx())
    exit_code, _stdout, stderr, _timed_out = asyncio.run(run)

    assert (exit_code, stderr) == (0, "z" * 100)


_VERDICT = {"flow": "sim", "target": "default", "passed": False, "exit_code": 1}
_LOG = {"log": "a/run.log"}


@pytest.mark.parametrize(
    ("fields", "rescued"),
    [
        pytest.param({}, {}, id="no-artifacts"),
        pytest.param({"artifacts": _LOG}, {"artifacts": _LOG}, id="top-level"),
        pytest.param({"detail": {"artifacts": _LOG}}, {"artifacts": _LOG}, id="detail"),
        pytest.param(
            {
                "detail": {
                    "targets": ["lite"],
                    "per_clock": {"clk": {"mhz": 250.0}},
                    "lite": {"artifacts": _LOG},
                }
            },
            {"artifacts": {"lite": _LOG}},
            id="per-target-detail",
        ),
        pytest.param(
            {"implementation": {"artifacts": _LOG, "results": "malformed aggregate"}},
            {"artifacts": _LOG, "implementation": {"artifacts": _LOG}},
            id="implementation",
        ),
        pytest.param({"detail": "not-a-dict", "artifacts": ["log"]}, {}, id="malformed"),
    ],
)
def test_oversized_report_keeps_the_verdict_and_artifact_pointers(fields, rescued):
    """Truncation hits the big, noisy runs: the pointers are the agent's way to the log."""
    payload = ReportEncoder().structured_report({**_VERDICT, **fields, "report_text": _BIG})

    assert payload == {"reports": [], "truncated": True, **_VERDICT, **rescued}


def test_oversized_aggregate_keeps_qor_and_drops_diagnostics():
    board = {
        "schema_version": 1,
        "identity": {"flow": "fpga", "target": "board"},
        "status": {"grade": "fail", "passed": False, "diagnostic_excerpt": "large log"},
        "metrics": {"lut_count": 123, "wns_ns": -0.2},
        "recipe": {"fingerprint": "abc", "snapshot": {"large": "value"}},
        "comparison": {"baseline": {"metrics": {"lut_count": 100}, "recipe": {"snapshot": {}}}},
        "artifacts": {"log": "reports/fpga/1/targets/board/run.log"},
    }
    implementation = {"schema_version": 1, "targets": ["board"], "results": {"board": board}}
    report = {"flow": "fpga", "exit_code": 1, "detail": {"implementation": implementation}}

    payload = ReportEncoder().structured_report({**report, "report_text": _BIG})

    result = payload["implementation"]["results"]["board"]
    assert result["metrics"] == {"lut_count": 123, "wns_ns": -0.2}
    assert "diagnostic_excerpt" not in result["status"]
    assert "snapshot" not in result["recipe"]
    assert "recipe" not in result["comparison"]["baseline"]
    assert payload["artifacts"] == {"board": {"log": "reports/fpga/1/targets/board/run.log"}}


def test_implementation_budget_truncates_targets_deterministically():
    results = {
        f"target_{index:03d}": {
            "identity": {"flow": "synth", "target": f"target_{index:03d}"},
            "status": {"grade": "pass", "passed": True},
            "metrics": {"area_kge": float(index)},
            "conditions": {"diagnostic": "y" * 2_000},
            "artifacts": {"report": f"reports/synth/1/targets/{index}.json"},
        }
        for index in range(100)
    }
    implementation = {"schema_version": 1, "targets": list(results), "results": results}

    payload = ReportEncoder().structured_report({"detail": {"implementation": implementation}})

    kept = payload["implementation"]["results"]
    assert len(json.dumps(payload).encode("utf-8")) <= _STRUCTURED_LIMIT
    assert kept["target_000"]["metrics"] == {"area_kge": 0.0}
    assert payload["implementation"]["omitted_targets"][-1] == "target_099"


def test_single_oversized_target_retains_scalar_qor():
    per_clock = {f"clock_{index}": {"wns_ns": -0.1, "detail": "x" * 2_000} for index in range(100)}
    asic = {
        "identity": {"flow": "synth", "target": "asic"},
        "status": {"grade": "pass", "passed": True},
        "metrics": {"area_kge": 12.5, "wns_ns": 0.2},
        "comparison": {"baseline": {"metrics": {"area_kge": 10.0, "per_clock": per_clock}}},
        "artifacts": {"report": "reports/synth/1/targets/asic.json"},
    }
    implementation = {"schema_version": 1, "targets": ["asic"], "results": {"asic": asic}}

    payload = ReportEncoder().structured_report({"detail": {"implementation": implementation}})

    assert len(json.dumps(payload).encode("utf-8")) <= _STRUCTURED_LIMIT
    result = payload["implementation"]["results"]["asic"]
    assert result["metrics"] == {"area_kge": 12.5, "wns_ns": 0.2}
    assert result["comparison"]["baseline"]["metrics"] == {"area_kge": 10.0}
    assert payload["artifacts"]["asic"]["report"].endswith("asic.json")


def test_direct_target_drops_per_clock_before_minimizing():
    per_clock = {f"clock-{index}": {"detail": "x" * 2_000} for index in range(100)}
    implementation = {
        "schema_version": 1,
        "identity": {"flow": "synth", "target": "asic"},
        "status": {"grade": "pass", "passed": True},
        "metrics": {"area_kge": 12.5, "per_clock": per_clock},
        "conditions": {"diagnostic": "x" * (70 * 1_024)},
        "comparison": {"baseline": {"metrics": {"per_clock": per_clock}}},
    }

    payload = ReportEncoder().structured_report({"implementation": implementation})

    compact = payload["implementation"]
    assert compact["metrics"] == {"area_kge": 12.5}
    assert compact["omitted_fields"] == [
        "metrics.per_clock",
        "comparison.baseline.metrics.per_clock",
    ]
    assert len(json.dumps(payload).encode("utf-8")) <= _STRUCTURED_LIMIT


def test_minimum_target_projection_bounds_every_nested_shape():
    long_key = "k" * 250
    long_value = "v" * 2_000
    metrics = {f"metric-{index}": index for index in range(70)}
    implementation = {
        "schema_version": 1,
        "identity": {
            long_key: long_value,
            "none": None,
            "flag": True,
            "count": 3,
            "ratio": 1.5,
            "nested": {"not": "a scalar"},
        },
        "status": "malformed",
        "recipe": {},
        "cache": {},
        "metrics": {**metrics, "ignored": [], "per_clock": {"clk": {"wns_ns": 0.1}}},
        "provenance": {"log": "x" * (70 * 1_024)},  # over budget after compaction
        "artifacts": {"report": {"path": long_value, "size": 10}, "scalar": "artifact.json"},
        "comparison": {
            "requested_ref": "main",
            "basis_valid": False,
            "basis_errors": [long_value] * 12,
            "deltas": {"area": {"current": 12.5, "baseline": 10.0}},
            "baseline": {
                "status": {"grade": "pass"},
                "cache": {"cached": True},
                "artifacts": {"log": {"path": "baseline.log"}},
                "metrics": {"area_kge": 10.0},
            },
        },
    }

    payload = ReportEncoder().structured_report({"implementation": implementation})

    minimum = payload["implementation"]
    assert minimum["identity"]["k" * 200] == "v" * 1_000
    assert "nested" not in minimum["identity"]
    assert len(minimum["metrics"]) == 64
    assert minimum["status"] == {}
    assert "provenance" not in minimum and "conditions" not in minimum
    assert minimum["artifacts"]["scalar"] == "artifact.json"
    comparison = minimum["comparison"]
    assert len(comparison["basis_errors"]) == 10
    assert comparison["deltas"] == {"area": {"current": 12.5, "baseline": 10.0}}
    assert comparison["baseline"]["artifacts"] == {"log": {"path": "baseline.log"}}
    assert comparison["baseline"]["metrics"] == {"area_kge": 10.0}
    assert minimum["omitted_fields"] == ["metrics.per_clock"]


def _oversized_warning_summary(total_warnings: int = 40) -> dict[str, object]:
    """Return warning evidence large enough to exercise payload reduction."""
    return {
        "total_warnings": total_warnings,
        "unique_warnings": 3,
        "by_tool": {"yosys": total_warnings},
        "by_category": {"combinational_loop": 16, "multi_driver": 24},
        "by_disposition": {"structural": total_warnings},
        "representatives": [
            {"tool": "yosys", "message": "x" * 4_000, "count": 1} for _ in range(30)
        ],
    }


def test_warning_reduction_keeps_counts_conditions_and_log_pointer():
    warning_summary = _oversized_warning_summary()
    implementation = {
        "schema_version": 1,
        "identity": {"flow": "synth", "target": "asic"},
        "status": {"grade": "fail", "passed": False},
        "metrics": {"area_kge": 12.5},
        "conditions": {
            "has_critical": True,
            "comb_loops": 16,
            "multi_driven": 24,
            "warning_summary": warning_summary,
        },
        "comparison": {
            "baseline": {
                "conditions": {
                    "has_critical": False,
                    "warning_summary": {**warning_summary, "total_warnings": 2},
                }
            }
        },
        "artifacts": {"log": "reports/synth/1/targets/asic/run.log"},
    }

    payload = ReportEncoder().structured_report(
        {"flow": "synth", "implementation": implementation}
    )

    result = payload["implementation"]
    assert result["conditions"]["comb_loops"] == 16
    assert result["conditions"]["multi_driven"] == 24
    assert result["conditions"]["warning_summary"]["total_warnings"] == 40
    assert "representatives" not in result["conditions"]["warning_summary"]
    baseline = result["comparison"]["baseline"]
    assert baseline["conditions"]["warning_summary"]["total_warnings"] == 2
    assert result["artifacts"]["log"].endswith("run.log")
    assert len(json.dumps(payload).encode("utf-8")) <= _STRUCTURED_LIMIT


def test_artifact_omission_metadata_is_itself_bounded():
    artifacts = {f"artifact-{index:04d}-{'x' * 100}": {"log": "run.log"} for index in range(2_000)}

    payload = ReportEncoder().structured_report({"artifacts": artifacts, "report_text": _BIG})

    assert len(json.dumps(payload).encode("utf-8")) <= _STRUCTURED_LIMIT
    omitted = payload["omitted_artifact_entries"]
    assert omitted["count"] > 0
    assert len(omitted["sample"]) <= 10


def test_final_budget_guard_keeps_only_the_verdict():
    # A field the fallback always copies (flow) stays over budget after every reduction.
    report = {"flow": "f" * (70 * 1_024), "passed": False, "artifacts": {"log": "run.log"}}

    payload = ReportEncoder().structured_report(report)

    assert payload == {"reports": [], "truncated": True, "passed": False}


class _FakeLifetime:
    """Minimal stand-in tracking the busy counter the JobManager holds."""

    def __init__(self) -> None:
        self.inflight = 0

    def mark_mcp_endpoint_start(self) -> None:
        self.inflight += 1

    def mark_mcp_endpoint_end(self) -> None:
        self.inflight -= 1


def _text(result) -> str:
    """First text block of an MCP tool call's payload or of a dispatch result."""
    if isinstance(result, McpToolPayload):
        return result.content[0].text
    if isinstance(result, mcp_server.McpDispatchResult):
        result = result.value
    return (result[0] if isinstance(result, tuple) else result)[0].text


def _run_id_from(text: str) -> str:
    """Extract the run_id a detach/attach handoff message carries.

    ``_JobManager.active_run_id`` is gone (ADR 0028: no in-server admission
    slot), so tests recover the id the way an agent does — from the message.
    """
    match = re.search(r"run_id=([A-Za-z0-9_-]+)", text)
    assert match is not None, f"no run_id in message: {text!r}"
    return match.group(1)


@pytest.fixture()
def app(monkeypatch, tmp_path) -> McpApplication:
    """The MCP application over a Job slot store; a memory-admitted call detaches at once."""
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "runtime" / "jobs" / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", "0")
    return mcp_runner_fake.application(monkeypatch, tmp_path)


def _write_job(run_id: str, *, started_s: float = -10.0, **fields) -> None:
    """Persist a ``sim`` Job record the application reads from disk, as after a restart."""
    defaults = {"endpoint": "sim", "timeout_s": 600, "status": jobrec.STATUS_RUNNING}
    record = jobrec.JobRecord(run_id=run_id, started_at=_utc_stamp(started_s), **defaults)
    for name, value in fields.items():
        setattr(record, name, value)
    jobrec.write_record(record, root=session_jobs_dir())


def _poll(app: McpApplication, run_id: str, wait_seconds: int = 0):
    return app.call_tool("booley_poll", {"run_id": run_id, "wait_seconds": wait_seconds})


@pytest.mark.parametrize(
    ("poll_default", "wait", "answer"),
    [
        pytest.param(0, {"wait_seconds": hang_guard_s()}, "EXIT_CODE: 0", id="argument-waits"),
        pytest.param(hang_guard_s(), {"wait_seconds": 0}, "RUNNING", id="zero-answers-at-once"),
        pytest.param(hang_guard_s(), {}, "EXIT_CODE: 0", id="server-default-waits"),
    ],
)
def test_detached_job_is_polled_to_its_result(
    app, monkeypatch, tmp_path, poll_default, wait, answer
):
    """A memory-admitted call hands back its run_id; a poll waits as long as it is asked to."""
    monkeypatch.setenv("BOOLEY_MCP_JOB_POLL_WAIT_SECONDS", str(poll_default))
    release = asyncio.Event()

    async def child(_cmd, **_kwargs):
        await release.wait()
        # A legacy report: only its timestamp, inside the Job's lifetime, ties it to this run.
        report = {"flow": "synth", "passed": True, "timestamp": _utc_stamp()}
        _seed_report(tmp_path / "runtime", "synth", report)
        return (0, "SYNTH DONE", "", False)

    mcp_runner_fake.install(monkeypatch, child, pid=_FAKE_CHILD_PID)

    async def scenario():
        handoff = _text(await app.call_tool("synth", {"target": "lite"}))
        run_id = _run_id_from(handoff)
        asyncio.get_running_loop().call_later(scaled(0.2), release.set)
        polled = await app.call_tool("booley_poll", {"run_id": run_id, **wait})
        release.set()
        await _poll(app, run_id, hang_guard_s())  # the Job finishes before the loop closes
        return handoff, polled

    handoff, polled = asyncio.run(scenario())
    assert handoff.startswith("RUNNING: 'synth' is taking longer than the inline wait")
    assert _text(polled).startswith(answer)
    if answer != "RUNNING":
        assert "SYNTH DONE" in _text(polled)
        assert polled.structured_content is not None  # only a report of this run attaches
        assert polled.structured_content["passed"] is True


@pytest.mark.parametrize(
    ("tool", "first_args", "again_args", "attached", "inline_wait_large", "concurrent_first"),
    [
        pytest.param("sim", {"target": "a"}, {"target": "a"}, True, False, False, id="same"),
        pytest.param(
            "sim", {"target": "a"}, {"target": "b"}, False, False, False, id="other-target"
        ),
        # Each specialist call gets a fresh numbered --transcript-dir.
        pytest.param("reviewer", {}, {}, True, False, False, id="specialist"),
        pytest.param(
            "reviewer", {}, {"scope": "b.v"}, False, False, False, id="specialist-other-scope"
        ),
        pytest.param(
            "sim",
            {"target": "a", "wait_seconds": 0},
            {"target": "a", "wait_seconds": 0},
            True,
            True,
            False,
            id="same-wait-zero",
        ),
        pytest.param(
            "sim",
            {"target": "a"},
            {"target": "a", "wait_seconds": 0},
            True,
            True,
            True,
            id="same-omitted-then-wait-zero",
        ),
        pytest.param(
            "reviewer",
            {"wait_seconds": 0},
            {"wait_seconds": 0},
            True,
            True,
            False,
            id="specialist-wait-zero",
        ),
    ],
)
def test_resubmit_joins_only_an_identical_live_job(
    app,
    monkeypatch,
    tmp_path,
    tool,
    first_args,
    again_args,
    attached,
    inline_wait_large,
    concurrent_first,
):
    """The server never refuses a memory-admitted call; it joins only an identical live Job."""
    if inline_wait_large:
        monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    started, release = asyncio.Event(), asyncio.Event()
    calls = mcp_runner_fake.install(monkeypatch, started=started, gate=release)

    async def scenario():
        if concurrent_first:
            first_task = asyncio.create_task(app.call_tool(tool, first_args))
            await asyncio.wait_for(started.wait(), hang_guard_s())
            again_payload = await asyncio.wait_for(app.call_tool(tool, again_args), hang_guard_s())
            release.set()
            first_payload = await asyncio.wait_for(first_task, hang_guard_s())
            return first_payload, again_payload
        first_payload = await asyncio.wait_for(app.call_tool(tool, first_args), hang_guard_s())
        again_payload = await asyncio.wait_for(app.call_tool(tool, again_args), hang_guard_s())
        release.set()
        for payload in (first_payload, again_payload):
            await _poll(app, _run_id_from(_text(payload)), hang_guard_s())
        return first_payload, again_payload

    first_payload, again_payload = asyncio.run(scenario())
    first, again = _text(first_payload), _text(again_payload)
    assert not first_payload.is_error and not again_payload.is_error
    assert again_payload.structured_content is None
    assert ("attached to it instead of starting a duplicate" in again) is attached
    assert len(calls) == (1 if attached else 2)
    report_leaf = "mcp-tool-reports" if tool == "reviewer" else "flow-reports"
    expected_root = f"report_root: {tmp_path / 'runtime' / report_leaf}"
    expected_work_dir = f"work_dir: {Path.cwd()}"
    if concurrent_first:
        assert "EXIT_CODE: 0" in first
        again_lines = again.splitlines()
        assert expected_work_dir in again_lines and expected_root in again_lines
        assert "Target: a" in again_lines
        return
    assert first_payload.structured_content is None
    assert (_run_id_from(again) == _run_id_from(first)) is attached
    for text, args in ((first, first_args), (again, again_args)):
        lines = text.splitlines()
        assert expected_work_dir in lines and expected_root in lines
        if "target" in args:
            assert f"Target: {args['target']}" in lines
        else:
            assert "Target:" not in text


@pytest.mark.parametrize("status", [jobrec.STATUS_RUNNING, jobrec.STATUS_DONE])
def test_dead_or_finished_identical_job_is_run_again(app, monkeypatch, status):
    """A dead or finished identical Job is never joined or replayed: the call runs anew."""
    calls = mcp_runner_fake.install(monkeypatch, (0, "FRESH RUN", "", False))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    mcp_runner_fake.call(app, "sim", {"target": "a"})
    (record,) = jobrec.list_records(session_jobs_dir())
    record.status, record.pid = status, _FAKE_CHILD_PID  # left running by a dead child, or done
    jobrec.write_record(record, root=session_jobs_dir())

    payload = mcp_runner_fake.call(app, "sim", {"target": "a"})

    assert _text(payload).startswith("EXIT_CODE: 0")
    assert len(calls) == 2


_LATE = {"started_s": -7200.0, "timeout_s": 60}  # the watchdog budget ended long ago


@pytest.mark.parametrize(
    ("record", "report_s", "answer", "report_shown"),
    [
        pytest.param(None, None, "Unknown run_id 'sim-1'", False, id="unknown"),
        pytest.param({"status": "done", "exit_code": 0}, -5, "EXIT_CODE: 0", True, id="done"),
        pytest.param(
            {"status": "cancelled", "exit_code": 130},
            None,
            "EXIT_CODE: 130",
            False,
            id="cancelled",
        ),
        pytest.param({"pid": _FAKE_CHILD_PID}, None, "EXIT_CODE: 2", False, id="dead-pid"),
        # The child outlived its server and wrote this run's report before it exited.
        pytest.param({"pid": _FAKE_CHILD_PID}, -5, "EXIT_CODE: 0", True, id="orphan-reported"),
        # The run died before writing; the previous run's report must not dress it up.
        pytest.param(
            {"status": "failed", "exit_code": 1}, -3600, "EXIT_CODE: 1", False, id="older-report"
        ),
        # A report long past the Job's deadline belongs to a later run.
        pytest.param(
            {"pid": _FAKE_CHILD_PID, **_LATE}, -5, "EXIT_CODE: 2", False, id="later-report"
        ),
        # A live PID past the deadline is a reused PID, not this Job.
        pytest.param({"pid": os.getpid(), **_LATE}, None, "EXIT_CODE: 2", False, id="reused-pid"),
    ],
)
def test_poll_after_a_restart_resolves_the_job_from_disk(
    app, tmp_path, record, report_s, answer, report_shown
):
    if record is not None:
        _write_job("sim-1", **record)
    if report_s is not None:
        report = {"flow": "sim", "exit_code": 0, "timestamp": _utc_stamp(report_s)}
        _seed_report(tmp_path / "runtime", "sim", {**report, "report_text": "RESULT: PASS"})

    payload = mcp_runner_fake.call(app, "booley_poll", {"run_id": "sim-1", "wait_seconds": 0})

    assert _text(payload).startswith(answer)
    assert payload.is_error is (answer != "EXIT_CODE: 0")
    assert ("RESULT: PASS" in _text(payload)) is report_shown


# A run-alone claim: fits an empty store, so a submitted entry is promoted on refresh.
_RUN_ALONE = job_slots.MemoryClaim(budget_mb=1024.0, run_alone=True)


@pytest.mark.parametrize(
    ("run_id", "answer"),
    [
        pytest.param(" ", "Provide the 'run_id' of a queued job.", id="blank"),
        pytest.param("nope-1", "Unknown run_id 'nope-1'.", id="unknown"),
        pytest.param("sim-done", "Job sim-done already finished — nothing to cancel.", id="done"),
    ],
)
def test_cancel_without_a_live_job_says_why(app, run_id, answer):
    _write_job("sim-done", status=jobrec.STATUS_DONE, exit_code=0, pid=_FAKE_CHILD_PID)

    payload = mcp_runner_fake.call(app, "booley_cancel", {"run_id": run_id})

    assert _text(payload).startswith(answer)


@pytest.mark.parametrize(
    ("slot", "answer"),
    [
        pytest.param(None, "CANCELLED: running job sim-live received SIGTERM", id="no-slot"),
        pytest.param("holder", "CANCELLED: running job sim-live received SIGTERM", id="holder"),
        pytest.param("waiter", "CANCELLED: queued job sim-live was withdrawn", id="waiter"),
    ],
)
def test_cancel_stops_a_live_child_of_an_earlier_server(app, monkeypatch, slot, answer):
    # The test owns the child, so a SIGTERMed child stays an unreaped zombie that a
    # liveness probe still sees: shorten the cleanup grace instead of waiting 5 s.
    # No environment variable or tool argument sets that grace.
    monkeypatch.setattr(endpoint_process, "CANCEL_GRACE_SECONDS", 0.01)
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        start_new_session=sys.platform != "win32",
    )
    try:
        _write_job("sim-live", pid=child.pid)
        if slot is not None:
            store = job_slots.SlotStore(job_slots.slots_dir())
            token = store.submit(job_slots.CLASS_MEMORY, pid=child.pid, argv=[], memory=_RUN_ALONE)
            if slot == "holder":
                assert store.refresh(token).state == job_slots.HOLDING
        text = _text(mcp_runner_fake.call(app, "booley_cancel", {"run_id": "sim-live"}))
        returncode = child.wait(timeout=hang_guard_s())
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=hang_guard_s())
    assert text.startswith(answer)
    # POSIX exposes the terminating signal; Windows taskkill uses its own nonzero status.
    assert returncode == -signal.SIGTERM if sys.platform != "win32" else returncode != 0
    record = jobrec.read_record("sim-live", root=session_jobs_dir())
    assert record is not None and (record.status, record.exit_code) == ("cancelled", 130)


@pytest.mark.parametrize(
    ("slot", "phase"),
    [
        pytest.param(None, "RUNNING", id="no-slot"),
        pytest.param("holder", "RUNNING", id="holder"),
        pytest.param(
            "waiter",
            "QUEUED (position 1): needs 400 MiB; 300 MiB free of the 1,000 MiB Memory Budget; "
            "largest holders: run-2 (synth, a) 500 MiB, run-1 (synth, a) 200 MiB",
            id="waiter",
        ),
    ],
)
def test_poll_of_a_live_job_names_its_phase(app, slot, phase):
    """A Job waiting for admission reads QUEUED with its position and need; others RUNNING."""
    _write_job("sim-live", pid=os.getpid())
    store = job_slots.SlotStore(job_slots.slots_dir())
    if slot == "holder":
        token = store.submit(job_slots.CLASS_MEMORY, pid=os.getpid(), argv=[], memory=_RUN_ALONE)
        assert store.refresh(token).state == job_slots.HOLDING
    elif slot == "waiter":
        for run_id, mib in (("run-1", 200.0), ("run-2", 500.0)):
            holder = store.submit(
                job_slots.CLASS_MEMORY,
                pid=os.getppid(),  # another live process: this one is the queued Job
                memory=job_slots.MemoryClaim(budget_mb=1000.0, reservation_mb=mib),
                job=job_slots.JobLabel(run_id, "synth", "a"),
            )
            assert store.refresh(holder).state == job_slots.HOLDING
        claim = job_slots.MemoryClaim(budget_mb=1000.0, reservation_mb=400.0)
        store.submit(job_slots.CLASS_MEMORY, pid=os.getpid(), memory=claim)

    payload = mcp_runner_fake.call(app, "booley_poll", {"run_id": "sim-live", "wait_seconds": 0})

    assert _text(payload).startswith(f"{phase}: job sim-live is still in progress.")


def test_poll_and_cancel_are_offered_under_a_tool_allowlist(monkeypatch):
    """Any server that hands back a run_id lets the caller poll and cancel that Job."""
    monkeypatch.delenv("BOOLEY_MCP_DEVELOPER_AGENT", raising=False)
    monkeypatch.delenv("BOOLEY_NESTED_AGENT", raising=False)
    monkeypatch.setenv("BOOLEY_MCP_TOOLS", "sim")  # explicit allowlist
    exposure = catalog.Exposure.from_mapping(os.environ)
    names = {tool["name"] for tool in catalog.visible_definitions(exposure, [])}
    assert {"booley_poll", "booley_cancel"} <= names


def test_every_builtin_endpoint_is_memory_admitted(tmp_path):
    """The audit: each built-in endpoint memory admission can queue runs as a Job."""
    definitions, errors = catalog.discover_builtin_definitions(
        discover_mcp_tools(), catalog.Exposure()
    )
    assert not errors
    admitted = {d["name"] for d in definitions if d["memory_admitted"]}
    assert admitted == {"sim", "lint", "synth", "fpga", "mutation", "reviewer", "coverage_analyst"}
    offered = {d["name"]: d for d in catalog.visible_definitions(catalog.Exposure(), [])}
    for name in admitted:
        assert name in offered["booley_poll"]["description"]
    for definition in (
        *[d for d in definitions if d["memory_admitted"]],
        _custom_flow_definition(tmp_path),
    ):
        schema = definition["schema"]
        assert "wait_seconds" in schema["properties"]
        prop = schema["properties"]["wait_seconds"]
        assert (prop["type"], prop["minimum"], prop["maximum"]) == ("number", 0, 270)
        assert "wait_seconds" not in schema.get("required", [])

    class _DirectTool(McpTool):
        name = "direct_probe"
        description = "Direct tool"

        def _add_args(self, parser) -> None:
            pass

        def _run(self):
            raise NotImplementedError

    assert "wait_seconds" not in flow_schema(_DirectTool())["properties"]


@pytest.mark.parametrize(
    ("kind", "base_args", "report_leaf", "expected_target"),
    [
        pytest.param("sim", {"target": "a"}, "flow-reports", "Target: a", id="sim"),
        pytest.param("reviewer", {}, "mcp-tool-reports", None, id="reviewer"),
        pytest.param(
            "custom_flow", {"target": "a"}, "flow-reports", "Target: a", id="custom_flow"
        ),
    ],
)
def test_memory_admitted_wait_seconds_controls_inline_wait_and_strips_argv(
    monkeypatch, tmp_path, kind, base_args, report_leaf, expected_target
):
    """wait_seconds controls inline wait on memory_admitted endpoints and never leaks to argv."""
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "runtime" / "jobs" / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    definitions = [_custom_flow_definition(tmp_path)] if kind == "custom_flow" else None
    name = definitions[0]["name"] if definitions is not None else kind
    app = mcp_runner_fake.application(monkeypatch, tmp_path, definitions=definitions)
    gate = asyncio.Event()
    calls = mcp_runner_fake.install(monkeypatch, (0, "DONE", "", False), gate=gate)

    async def detach_zero():
        payload = await asyncio.wait_for(
            app.call_tool(name, {**base_args, "wait_seconds": 0}), hang_guard_s()
        )
        assert not payload.is_error
        run_id = _run_id_from(_text(payload))
        gate.set()
        await _poll(app, run_id, hang_guard_s())
        return payload

    handoff = asyncio.run(detach_zero())
    text = _text(handoff)
    lines = text.splitlines()
    assert handoff.structured_content is None
    assert (
        f"work_dir: {Path.cwd()}" in lines
        and f"report_root: {tmp_path / 'runtime' / report_leaf}" in lines
    )
    assert (expected_target in lines) if expected_target else ("Target:" not in text)
    assert not any(arg.startswith("--wait-seconds") for arg in calls[0].cmd)

    if kind != "sim":
        return

    async def run_inline(args: dict[str, object]):
        started, release = asyncio.Event(), asyncio.Event()
        mcp_runner_fake.install(
            monkeypatch, (0, "INLINE DONE", "", False), started=started, gate=release
        )
        task = asyncio.create_task(app.call_tool("sim", args))
        await asyncio.wait_for(started.wait(), hang_guard_s())
        release.set()
        return await asyncio.wait_for(task, hang_guard_s())

    assert "EXIT_CODE: 0" in _text(asyncio.run(run_inline({"target": "a"})))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", "0")
    override_args = {"target": "a", "wait_seconds": min(float(hang_guard_s()), 270.0)}
    assert "EXIT_CODE: 0" in _text(asyncio.run(run_inline(override_args)))

    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    short_gate = asyncio.Event()
    mcp_runner_fake.install(monkeypatch, (0, "LATE", "", False), gate=short_gate)

    async def detach_short():
        payload = await asyncio.wait_for(
            app.call_tool("sim", {"target": "a", "wait_seconds": _SHORT_POLL_S}), hang_guard_s()
        )
        short_gate.set()
        await _poll(app, _run_id_from(_text(payload)), hang_guard_s())
        return payload

    assert _text(asyncio.run(detach_short())).startswith("RUNNING:")


def test_wait_seconds_validation_and_clamping(app, monkeypatch):
    """Schema rejects out-of-range/non-numeric wait_seconds; clamping helper bounds direct calls."""
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    calls = mcp_runner_fake.install(monkeypatch, (0, "OK", "", False))

    for bad in (-1, 271, True, "5"):
        res = mcp_runner_fake.call(app, "sim", {"target": "a", "wait_seconds": bad})
        assert res.is_error
    assert calls == []

    ok = mcp_runner_fake.call(app, "sim", {"target": "a", "wait_seconds": 270})
    assert not ok.is_error and "EXIT_CODE: 0" in _text(ok)

    nan_ok = mcp_runner_fake.call(app, "sim", {"target": "a", "wait_seconds": float("nan")})
    assert not nan_ok.is_error and "EXIT_CODE: 0" in _text(nan_ok)

    # private: Draft202012Validator rejects <0/>270 before dispatch reaches the helper.
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", "42")
    assert mcp_server._requested_inline_wait_seconds({"wait_seconds": -5}) == 0.0
    assert mcp_server._requested_inline_wait_seconds({"wait_seconds": 300}) == 270.0
    assert mcp_server._requested_inline_wait_seconds({"wait_seconds": 12.5}) == 12.5
    for fallback in (True, float("nan"), None):
        assert mcp_server._requested_inline_wait_seconds({"wait_seconds": fallback}) == 42.0


def _write_direct_custom_flow(tmp_path: Path) -> Path:
    module = tmp_path / "direct_custom_flow.py"
    helper = tmp_path / "project_helper.py"
    helper.write_text("VALUE = 42\n", encoding="utf-8")
    module.write_text(
        "from pathlib import Path\n"
        "from booley.flows.base import BooleyFlow\n"
        "from booley.runtime.endpoint_execution import EndpointOutcome\n"
        "import project_helper\n"
        "class ProjectFlow(BooleyFlow):\n"
        "    name = 'project_probe'\n"
        "    description = 'Project probe'\n"
        "    def _add_args(self, parser):\n"
        "        pass\n"
        "    def _run(self):\n"
        "        assert project_helper.VALUE == 42\n"
        "        Path('direct-ran').write_text(__file__, encoding='utf-8')\n"
        "        return EndpointOutcome()\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(ProjectFlow()._run().exit_code)\n",
        encoding="utf-8",
    )
    return module


def _custom_flow_definition(tmp_path: Path) -> dict:
    """The definition the catalog's schema worker builds for a Project Custom Flow."""
    paths = {"project_probe": _write_direct_custom_flow(tmp_path)}
    definitions, errors = catalog_worker.run_schema_worker(paths)
    assert errors == []
    (definition,) = definitions
    return definition


@pytest.mark.parametrize(
    ("kind", "queue_reason", "not_started"),
    [
        pytest.param("lint", None, "the run has not started", id="lint"),
        pytest.param(
            "custom_flow",
            "requeued after out-of-memory",
            "the retry has not started",
            id="custom_flow",
        ),
    ],
)
def test_queued_call_hands_back_run_id_and_poll_follows_the_job(
    monkeypatch, tmp_path, kind, queue_reason, not_started
):
    """A Job memory admission can queue hands back a run_id at once (ADR 0087, ADR 0027)."""
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "runtime" / "jobs" / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(_SHORT_POLL_S))
    definitions = None if kind == "lint" else [_custom_flow_definition(tmp_path)]
    name = "lint" if definitions is None else definitions[0]["name"]
    app = mcp_runner_fake.application(monkeypatch, tmp_path, definitions=definitions)
    release = asyncio.Event()
    answer = (0, "CHILD DONE", "", False)
    calls = mcp_runner_fake.install(monkeypatch, answer, pid=os.getpid(), gate=release)
    store = job_slots.SlotStore(job_slots.slots_dir())
    waiter = store.submit(
        job_slots.CLASS_MEMORY,
        pid=os.getpid(),
        argv=[],
        memory=_RUN_ALONE,
        queue_reason=queue_reason,
    )
    queued = "QUEUED (position 1): waits to run alone"

    async def scenario():
        # Inline dispatch would block on the gate, so bound the call.
        call = app.call_tool(name, {"target": "a"})
        handoff = _text(await asyncio.wait_for(call, hang_guard_s()))
        run_id = _run_id_from(handoff)
        first = _text(await _poll(app, run_id))
        assert store.refresh(waiter).state == job_slots.HOLDING
        second = _text(await _poll(app, run_id))
        release.set()
        return run_id, handoff, first, second, _text(await _poll(app, run_id, hang_guard_s()))

    run_id, handoff, first, second, done = asyncio.run(scenario())

    assert handoff.startswith(queued)
    assert f"is queued and has not started yet (run_id={run_id})" in handoff
    assert not_started in handoff
    assert "call 'booley_poll' with no run_id" in handoff
    assert "Keep polling until you have its EXIT_CODE" in handoff
    assert "running in the background" not in handoff and "slot" not in handoff
    expected_work_dir = f"work_dir: {Path.cwd()}"
    expected_root = f"report_root: {tmp_path / 'runtime' / 'flow-reports'}"
    for text in (handoff, first, second):
        lines = text.splitlines()
        assert expected_work_dir in lines
        assert "Target: a" in lines
        assert expected_root in lines
    assert first.startswith(queued)
    # A requeued holder keeps its reason: "RUNNING (requeued ...): job ...".
    assert second.startswith("RUNNING") and f": job {run_id} " in second
    assert "EXIT_CODE: 0" in done and "CHILD DONE" in done
    (call,) = calls
    # The child needs both: report identity and its slot holder deadline.
    assert call.kwargs["env"]["BOOLEY_RUN_ID"] == run_id
    assert call.kwargs["env"]["BOOLEY_SLOT_TIMEOUT_S"] == str(call.kwargs["timeout"])


_FINISHED = {"status": "done", "exit_code": 0}


@pytest.mark.parametrize(
    ("nested", "pid", "prior", "report_s", "status", "exit_code"),
    [
        pytest.param(False, _FAKE_CHILD_PID, {}, None, "failed", 2, id="dead"),
        pytest.param(False, os.getpid(), {}, None, "running", None, id="live"),
        pytest.param(True, _FAKE_CHILD_PID, {}, None, "running", None, id="nested"),
        # A report with only a timestamp: the run finished before its server recorded it.
        pytest.param(False, _FAKE_CHILD_PID, {}, -5, "done", 0, id="legacy-report"),
        pytest.param(False, _FAKE_CHILD_PID, _FINISHED, None, "done", 0, id="terminal"),
    ],
)
def test_startup_reconcile_fails_only_dead_jobs_of_the_outer_server(
    app, monkeypatch, tmp_path, nested, pid, prior, report_s, status, exit_code
):
    """On server start, ghost 'running' records become terminal (ADR 0027)."""
    if nested:
        monkeypatch.setenv("BOOLEY_MCP_NESTED", "1")
    else:
        monkeypatch.delenv("BOOLEY_MCP_NESTED", raising=False)
    _write_job("sim-x", pid=pid, started_s=-30, **prior)
    if report_s is not None:
        report = {"flow": "sim", "exit_code": 0, "timestamp": _utc_stamp(report_s)}
        _seed_report(tmp_path / "runtime", "sim", report)

    job_lifecycle.JobLifecycle().reconcile_orphaned()

    record = jobrec.read_record("sim-x", root=session_jobs_dir())
    assert record is not None and (record.status, record.exit_code) == (status, exit_code)


def _write_report_files(reports: Path, files: dict[str, dict]) -> None:
    """Write each report file; a numeric ``timestamp`` is an offset from now."""
    for relative, document in files.items():
        path = reports / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if "timestamp" in document:
            stamped = {**document, "timestamp": _utc_stamp(document["timestamp"])}
        else:
            stamped = document
        path.write_text(json.dumps(stamped), encoding="utf-8")


_OTHER = {"flow": "sim", "run_id": "sim-other", "passed": False}
_OURS = {"flow": "sim", "run_id": "sim-i", "passed": True}
_CHECKPOINT = {
    "flow": "sim",
    "run_id": "sim-i",
    "phase": "current",
    "complete": False,
    "targets": ["a", "b"],
    "completed_targets": ["a"],
    "pending_targets": ["b"],
}
_PARTIAL = {"partial": True, "completed_targets": ["a"]}


@pytest.mark.parametrize(
    ("record", "files", "shown"),
    [
        # Identity beats the time window: this report has no timestamp at all.
        pytest.param(_FINISHED, {"sim.json": _OURS}, _OURS, id="identity"),
        # A concurrent run overwrote the flat copy; ours is in its numbered directory.
        pytest.param(
            _FINISHED, {"sim.json": _OTHER, "sim/2/report.json": _OURS}, _OURS, id="numbered"
        ),
        pytest.param(_FINISHED, {"sim.json": _OTHER}, None, id="other-run-only"),
        pytest.param(
            _FINISHED,
            {"sim.json": _OTHER, "sim/2/progress.json": _CHECKPOINT},
            _PARTIAL,
            id="killed-matrix",
        ),
        pytest.param(
            _FINISHED,
            {
                "sim.json": {"flow": "sim", "passed": True, "timestamp": -3600},
                "sim/2/progress.json": _CHECKPOINT,
            },
            _PARTIAL,
            id="stale-legacy-report",
        ),
        # Queued past its budget: the window anchors at the run start, not the submit.
        pytest.param(
            {**_FINISHED, "started_s": -4000, "run_started_s": -300},
            {"sim.json": {"flow": "sim", "passed": True, "timestamp": -10}},
            {"passed": True},
            id="legacy-window",
        ),
        pytest.param(
            {"pid": os.getpid()},
            {"sim/2/progress.json": _CHECKPOINT},
            _PARTIAL,
            id="running-checkpoint",
        ),
    ],
)
def test_poll_shows_only_this_runs_report_or_checkpoint(app, tmp_path, record, files, shown):
    """Reports are matched to a Job by run_id, with a time window for legacy writers."""
    fields = dict(record)
    if "run_started_s" in fields:
        fields["run_started_at"] = _utc_stamp(fields.pop("run_started_s"))
    if "pid" in fields:
        fields["work_dir"] = str(tmp_path / "wt")
    _write_job("sim-i", **fields)
    _write_report_files(tmp_path / "runtime" / "flow-reports", files)

    payload = mcp_runner_fake.call(app, "booley_poll", {"run_id": "sim-i", "wait_seconds": 0})

    if shown is None:
        assert payload.structured_content is None
        return
    assert shown.items() <= payload.structured_content["reports"][0].items()
    if "pid" in record:
        text = _text(payload)
        lines = text.splitlines()
        assert "completed targets ['a']; pending targets ['b']" in text
        assert "EXIT_CODE:" not in text
        assert f"work_dir: {tmp_path / 'wt'}" in lines
        assert f"report_root: {tmp_path / 'runtime' / 'flow-reports'}" in lines
        assert set(payload.structured_content) == {"reports"}


def test_handoff_context_uses_explicit_report_root_and_linked_worktree(monkeypatch, tmp_path):
    """Handoff context respects explicit report roots, Flow args, and linked worktrees with no Git."""
    isolate_git(tmp_path, monkeypatch)
    wt = snapshot(main_project(tmp_path))
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "runtime" / "jobs" / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    app = mcp_runner_fake.application(monkeypatch, tmp_path)

    # No git binary on PATH during submit/poll: proves zero Git subprocess calls.
    monkeypatch.setenv("PATH", "")
    gate = asyncio.Event()
    mcp_runner_fake.install(monkeypatch, (0, "WT DONE", "", False), gate=gate)
    explicit_dir = tmp_path / "custom-reports"
    rec_root = tmp_path / "rec-root"

    async def scenario():
        handoff = await asyncio.wait_for(
            app.call_tool("sim", {"work_dir": str(wt), "target": "a,b", "wait_seconds": 0}),
            hang_guard_s(),
        )
        sim_id = _run_id_from(_text(handoff))
        _write_report_files(
            tmp_path / "runtime" / "flow-reports",
            {"sim/2/progress.json": {**_CHECKPOINT, "run_id": sim_id}},
        )
        polled_payload = await _poll(app, sim_id, 0)

        sim_rec = jobrec.read_record(sim_id, root=session_jobs_dir())
        assert sim_rec is not None
        sim_rec.argv = [
            *sim_rec.argv,
            "--report-dir",
            str(tmp_path / "ignored"),
            "--report-dir",
            str(explicit_dir),
        ]
        jobrec.write_record(sim_rec, root=session_jobs_dir())
        rep_text = _text(await _poll(app, sim_id, 0))

        lint_id = _run_id_from(
            _text(
                await asyncio.wait_for(
                    app.call_tool(
                        "lint",
                        {
                            "work_dir": str(wt),
                            "scope": "booley.specialists.foo",
                            "wait_seconds": 0,
                        },
                    ),
                    hang_guard_s(),
                )
            )
        )
        lint_rec = jobrec.read_record(lint_id, root=session_jobs_dir())
        assert lint_rec is not None
        lint_rec.report_root = str(rec_root)
        jobrec.write_record(lint_rec, root=session_jobs_dir())
        lint_text = _text(await _poll(app, lint_id, 0))

        gate.set()
        await _poll(app, sim_id, hang_guard_s())
        await _poll(app, lint_id, hang_guard_s())
        return _text(handoff), polled_payload, rep_text, lint_text

    handoff_text, polled_payload, rep_text, lint_text = asyncio.run(scenario())
    expected_root = f"report_root: {tmp_path / 'runtime' / 'flow-reports'}"
    for text in (handoff_text, _text(polled_payload)):
        lines = text.splitlines()
        assert f"work_dir: {wt}" in lines and "Target: a,b" in lines and expected_root in lines
    assert set(polled_payload.structured_content) == {"reports"}
    assert f"report_root: {explicit_dir}" in rep_text.splitlines()
    assert f"report_root: {rec_root / 'flow-reports'}" in lint_text.splitlines()


def test_unpersisted_queued_job_keeps_queued_phase_and_context(monkeypatch, tmp_path):
    """Unpersisted queued Jobs keep QUEUED phase, work_dir, Target, and runtime report_root."""
    slots_root, unpersisted_rt = tmp_path / "slots", tmp_path / "unpersisted-rt"
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(slots_root))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    app = mcp_runner_fake.application(monkeypatch, tmp_path)
    monkeypatch.delenv("BOOLEY_LOGS_DIR", raising=False)
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(unpersisted_rt))
    started, gate = asyncio.Event(), asyncio.Event()
    mcp_runner_fake.install(
        monkeypatch, (0, "DONE", "", False), pid=os.getpid(), started=started, gate=gate
    )
    store = job_slots.SlotStore(slots_root)
    waiter = store.submit(job_slots.CLASS_MEMORY, pid=os.getpid(), argv=[], memory=_RUN_ALONE)

    async def scenario():
        handoff = _text(
            await asyncio.wait_for(
                app.call_tool("sim", {"target": "a", "wait_seconds": 0}), hang_guard_s()
            )
        )
        run_id = _run_id_from(handoff)
        await asyncio.wait_for(started.wait(), hang_guard_s())
        polled = _text(await _poll(app, run_id, 0))
        assert store.refresh(waiter).state == job_slots.HOLDING
        gate.set()
        await _poll(app, run_id, hang_guard_s())
        return handoff, polled

    handoff_text, polled_text = asyncio.run(scenario())
    expected_root = f"report_root: {unpersisted_rt / 'flow-reports'}"
    assert polled_text.startswith("QUEUED (position 1):")
    for text in (handoff_text, polled_text):
        lines = text.splitlines()
        assert (
            f"work_dir: {Path.cwd()}" in lines and "Target: a" in lines and expected_root in lines
        )


def test_memory_admitted_mcp_tool_uses_mcp_tool_reports(monkeypatch, tmp_path):
    """A memory-admitted direct McpTool reports mcp-tool-reports, not flow-reports."""
    mem_tool = {
        "name": "mem_tool",
        "module": "mem_tool",
        "description": "memory-admitted McpTool",
        "schema": {
            "type": "object",
            "properties": {"wait_seconds": {"type": "number", "minimum": 0, "maximum": 270}},
            "additionalProperties": False,
        },
        "default_timeout": 60,
        "is_specialist": False,
        "is_flow": False,
        "is_builtin_flow": False,
        "memory_admitted": True,
    }
    tool_app = mcp_runner_fake.application(monkeypatch, tmp_path, definitions=[mem_tool])
    gate = asyncio.Event()
    mcp_runner_fake.install(monkeypatch, (0, "TOOL DONE", "", False), gate=gate)

    async def scenario():
        handoff = _text(
            await asyncio.wait_for(
                tool_app.call_tool("mem_tool", {"wait_seconds": 0}), hang_guard_s()
            )
        )
        rid = _run_id_from(handoff)
        polled = _text(await _poll(tool_app, rid, 0))
        gate.set()
        await _poll(tool_app, rid, hang_guard_s())
        return handoff, polled

    tool_root = f"report_root: {tmp_path / 'runtime' / 'mcp-tool-reports'}"
    for text in asyncio.run(scenario()):
        assert tool_root in text.splitlines()


def test_poll_of_an_adopted_job_returns_when_it_finishes_mid_wait(app, monkeypatch):
    # The 5 s disk tick has no setting; the poll's wait_seconds is the only bound.
    monkeypatch.setattr(job_lifecycle, "DISK_POLL_TICK_SECONDS", 0.01)
    _write_job("sim-d", pid=os.getpid())

    async def scenario():
        finish = functools.partial(_write_job, "sim-d", pid=os.getpid(), **_FINISHED)
        # The first disk read runs before the poll yields, so this write lands after it.
        asyncio.get_running_loop().call_later(scaled(0.2), finish)
        return await _poll(app, "sim-d", hang_guard_s())

    assert _text(asyncio.run(scenario())).startswith("EXIT_CODE: 0")


def test_late_interactive_logging_and_job_completion_keep_the_selected_root(tmp_path, monkeypatch):
    """Server import precedes Interactive setup; asynchronous writes retain its root."""
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))

    async def child(_cmd, **_kwargs):
        # Another scoped invocation must not redirect this server's completion record.
        monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / "other-runtime"))
        return 0, "done", "", False

    mcp_runner_fake.install(monkeypatch, child, pid=_FAKE_CHILD_PID)
    app = mcp_runner_fake.application(monkeypatch, tmp_path)
    # Track the variable even when empty: setup writes it directly.
    monkeypatch.setenv("BOOLEY_LOGS_DIR", "")
    monkeypatch.delenv("BOOLEY_RUNTIME_DIR")
    (tmp_path / ".booley").mkdir()
    assert session_jobs_dir() is None
    # private: only `main()` runs this setup, and it then serves until the client leaves.
    mcp_server._maybe_configure_job_logs_dir()
    logs, root = os.environ["BOOLEY_LOGS_DIR"], session_jobs_dir()
    assert root is not None

    mcp_runner_fake.call(app, "sim", {"target": "a"})

    (record,) = jobrec.list_records(root)
    assert record.status == jobrec.STATUS_DONE
    assert not (tmp_path / "other-runtime" / "jobs").exists()
    restarted = mcp_runner_fake.application(monkeypatch, tmp_path)
    monkeypatch.delenv("BOOLEY_RUNTIME_DIR")
    monkeypatch.setenv("BOOLEY_LOGS_DIR", logs)
    polled = mcp_runner_fake.call(restarted, "booley_poll", {"run_id": record.run_id})
    assert "EXIT_CODE: 0" in _text(polled)
    # private: every application call passes its caller; only the caller-less path
    # (used by the unused `server._attach_to_job`) reaches this branch.
    jobs = mcp_server._JobManager(_FakeLifetime())
    callerless = asyncio.run(mcp_server._dispatch_poll({"run_id": record.run_id}, jobs))
    assert "EXIT_CODE: 0" in _text(callerless)


def test_endpoint_child_relocates_initial_import_and_direct_run_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The endpoint interpreter is protected before a Custom Flow is imported."""
    for name in (
        "PYTHONPYCACHEPREFIX",
        "PYTHONDONTWRITEBYTECODE",
        "PYTEST_ADDOPTS",
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_TESTRUNUID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    definition = _custom_flow_definition(tmp_path)
    source_root = Path(mcp_server.__file__).resolve().parents[2]

    async def child(cmd, *, env, **_kwargs):
        # Run the recorded command for real, on this interpreter.
        done = subprocess.run(
            [sys.executable, *cmd[1:]],
            env={**env, "PYTHONPATH": str(source_root)},
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=hang_guard_s(),
            check=False,
        )
        return done.returncode, done.stdout, done.stderr, False

    mcp_runner_fake.install(monkeypatch, child, pid=_FAKE_CHILD_PID)
    app = mcp_runner_fake.application(monkeypatch, tmp_path, definitions=[definition])

    payload = mcp_runner_fake.call(app, definition["name"], {"target": "a"})

    assert _text(payload).startswith("EXIT_CODE: 0"), _text(payload)
    direct_ran = Path((tmp_path / "direct-ran").read_text(encoding="utf-8"))
    assert direct_ran.resolve() == (tmp_path / "direct_custom_flow.py").resolve()
    bytecode = tmp_path / "runtime" / "python-artifacts" / "bytecode"
    assert any(bytecode.rglob("project_helper*.pyc"))
    assert not (tmp_path / "__pycache__").exists()


@pytest.mark.parametrize("project", [True, False], ids=["project", "no-project"])
def test_endpoint_environment_without_project_uses_runtime_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: bool
) -> None:
    calls = mcp_runner_fake.install(monkeypatch)
    app = mcp_runner_fake.application(monkeypatch, tmp_path, definitions=[_INLINE_TOOL])
    for name in ("BOOLEY_RUNTIME_DIR", "BOOLEY_LOGS_DIR"):
        monkeypatch.delenv(name)
    if project:
        monkeypatch.setenv("BOOLEY_DIR", str(tmp_path))
    reset_cache()

    mcp_runner_fake.call(app, "probe", {})

    environment = calls[0].kwargs["env"]
    runtime = Path(environment["BOOLEY_RUNTIME_DIR"])
    prefix = Path(environment["PYTHONPYCACHEPREFIX"])
    assert prefix.parts[-2:] == ("python-artifacts", "bytecode")
    if project:
        assert runtime.resolve() == (tmp_path / ".runtime").resolve()
        assert prefix.resolve().is_relative_to(runtime.resolve())


def test_mcp_simulation_dispatch_reaches_alias_normalization(
    flow_project, project_alias, monkeypatch
):
    alias, data = project_alias
    monkeypatch.chdir(flow_project)
    results = []

    async def child(cmd, **_kwargs):
        result = SimulateFlow().execute_cli(cmd[cmd.index("--work-dir") :])
        results.append(result)
        return result.exit_code, "", "", False

    mcp_runner_fake.install(monkeypatch, child)
    arguments = {
        "work_dir": str(flow_project),
        "report_dir": str(alias / "reports"),
        "target": "sim",
        "test": ["first"],
    }
    definition = {"module": "sim", "module_path": "booley.flows.sim"}
    # private: `report_dir` is not a tool argument, so the tool's schema rejects it.
    asyncio.run(
        mcp_server._dispatch_booley_mcp_tool("sim", arguments, definition, {}, MagicMock())
    )

    assert len(results) == 1
    assert results[0].exit_code == 0, results[0].outcome.report_text
    assert (data / "reports/sim/1/targets/sim/record/manifest.json").is_file()


def _deny_reads(monkeypatch: pytest.MonkeyPatch, files: list[Path]) -> None:
    """Fail opens of *files* with a POSIX permission error, which no retry can clear."""
    real_open = Path.open

    def deny(path, *args, **kwargs):
        if path in files:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_open(path, *args, **kwargs)

    use_sys_platform(monkeypatch, windows=False)
    monkeypatch.setattr(Path, "open", deny)


@pytest.mark.parametrize(
    ("hold", "is_error", "answer"),
    [
        pytest.param(1, False, _SIM_CARD, id="transient"),
        pytest.param(100, True, "unreadable", id="lasting"),
        pytest.param(None, False, "No completed run report found for endpoint 'sim'", id="posix"),
    ],
)
def test_report_tool_retries_a_held_report_and_reports_a_lasting_hold(
    app, monkeypatch, tmp_path, hold, is_error, answer
):
    reports = _seed_report(tmp_path / "runtime", "sim", _SIM_REPORT)
    files = [reports / "sim.json", reports / "sim" / "1" / "report.json"]
    if hold is None:
        _deny_reads(monkeypatch, files)
    else:
        held = files[:1] if hold == 1 else files
        attempts = hold_opens(monkeypatch, dict.fromkeys(held, hold))

    payload = mcp_runner_fake.call(app, "booley_report", {"endpoint": "sim"})

    assert payload.is_error is is_error
    assert answer in _text(payload)
    if hold == 1:
        assert attempts[files[0]] == 2


def test_held_report_of_another_run_does_not_hide_this_run(app, monkeypatch, tmp_path):
    reports = tmp_path / "runtime" / "flow-reports"
    _write_report_files(reports, {"sim/1/report.json": _OURS, "sim/2/report.json": _OTHER})
    mine, held = reports / "sim" / "1" / "report.json", reports / "sim" / "2" / "report.json"
    os.utime(held, (mine.stat().st_atime + 10, mine.stat().st_mtime + 10))  # scanned first
    hold_opens(monkeypatch, {held: 100})
    _write_job("sim-i", **_FINISHED)
    _write_job("sim-absent", **_FINISHED)

    found = mcp_runner_fake.call(app, "booley_poll", {"run_id": "sim-i"})
    absent = mcp_runner_fake.call(app, "booley_poll", {"run_id": "sim-absent"})

    assert found.structured_content["passed"] is True
    assert absent.is_error
    assert _text(absent).startswith(f"Job report {held} unreadable:")


def test_running_handoff_notes_unreadable_progress(app, monkeypatch, tmp_path):
    _write_progress(tmp_path / "runtime" / "flow-reports" / "sim" / "1" / "progress.json")
    no_retry_delay(monkeypatch)
    # The POSIX no-follow open takes a directory descriptor and a bare name, so no hold on a
    # path reaches it: refuse the open where progress reads call it.
    opener, _calls = flaky(progress_lifecycle.open_regular_nofollow, 1000)
    monkeypatch.setattr(progress_lifecycle, "open_regular_nofollow", opener)
    release = asyncio.Event()
    mcp_runner_fake.install(monkeypatch, gate=release)

    async def scenario():
        handoff = await app.call_tool("sim", {"target": "a"})
        release.set()
        await _poll(app, _run_id_from(_text(handoff)), hang_guard_s())
        return handoff

    handoff = asyncio.run(scenario())

    assert not handoff.is_error
    run_id = _run_id_from(_text(handoff))
    assert f"Progress unavailable: Job progress for {run_id} unreadable" in _text(handoff)


def test_inline_result_keeps_verdict_and_notes_unreadable_report(monkeypatch, tmp_path):
    mcp_runner_fake.install(monkeypatch, (0, "done", "", False))
    app = mcp_runner_fake.application(monkeypatch, tmp_path, definitions=[_INLINE_TOOL])
    reports = _seed_report(tmp_path / "runtime", "probe", {"flow": "probe"})
    files = [reports / "probe.json", reports / "probe" / "1" / "report.json"]
    hold_opens(monkeypatch, dict.fromkeys(files, 100))

    text = _text(mcp_runner_fake.call(app, "probe", {}))

    assert "EXIT_CODE: 0" in text and "done" in text
    assert "Report unavailable:" in text


def test_attached_untracked_poll_with_held_progress_is_an_error_result(monkeypatch):
    # An untracked attach needs a live child of an earlier server whose process argv
    # matches the Job's command, which no test child can have: stub the Job manager.
    submission = SimpleNamespace(poll=JobPoll("run-1", "running", False), attached=True)
    jobs = SimpleNamespace(submit_and_wait=AsyncMock(return_value=submission))

    def unreadable(_run_id):
        raise jobrec.JobRecordError("Job progress for run-1 unreadable: held")

    # private: the poll card reads progress through this one function.
    monkeypatch.setattr(mcp_server, "_running_progress", unreadable)
    # private: no public call reaches an untracked attach (see above).
    result = asyncio.run(
        mcp_server._dispatch_async_job("sim", [], 60, jobs, context=_call_ctx())  # type: ignore[arg-type]
    )
    assert isinstance(result, mcp_server.McpDispatchResult) and result.is_error
    assert "run-1" in result.value[0].text


@pytest.mark.parametrize("logged", [True, False], ids=["log", "no-log"])
def test_server_supervisor_writes_job_log(tmp_path, logged):
    """The production wrapper forwards ``log_path`` so every MCP Job tees its output."""
    log = tmp_path / "run-1" / "job.log" if logged else None
    cmd = [sys.executable, "-c", "print('to-agent')"]
    # private: the shared endpoint-child fake replaces this wrapper, so only a direct
    # call shows that it forwards ``log_path``.
    exit_code, stdout, _stderr, timed_out = asyncio.run(
        mcp_server._run_subprocess(cmd, timeout=hang_guard_s(), log_path=log)
    )
    assert (exit_code, stdout.splitlines(), timed_out) == (0, ["to-agent"], False)
    if log is None:
        assert list(tmp_path.iterdir()) == []
    else:
        assert log.read_text(encoding="utf-8").splitlines() == ["to-agent"]


@pytest.mark.parametrize(
    ("config", "named"),
    [
        pytest.param(
            b"[jobs]\nmax_heavy = 2\n",
            ["max_heavy (line 2: memory admission replaced it)"],
            id="jobs-key",
        ),
        pytest.param(
            b'[project]\nname = "unit"\n\n[goals]\nquiet_after = 60\n',
            ["[goals] section (line 4)", "delete the [goals] tables (lines 4-5)"],
            id="goals",
        ),
    ],
)
def test_flow_tool_call_refuses_retired_config(app, monkeypatch, tmp_path, config, named):
    """A Flow call refuses while booley.toml holds retired settings; each line is named."""
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    (booley_dir / "booley.toml").write_bytes(config)
    monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    reset_cache()
    calls = mcp_runner_fake.install(monkeypatch)

    payload = mcp_runner_fake.call(app, "sim", {"target": "a"})

    assert payload.is_error
    assert all(part in _text(payload) for part in [*named, "booley-heal"])
    assert calls == []
