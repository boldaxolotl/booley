"""Tests for MCP tool dispatch, Jobs and tool results."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from booley.mcp import catalog, endpoint_process, job_lifecycle, job_results
from booley.mcp.report_encoding import ReportEncoder
from booley.runtime.session_paths import session_jobs_dir
from tests import mcp_runner_fake
from tests.booley_checkouts_support import isolate_git, main_project, snapshot
from tests.flows.sim.test_verilator_build_reuse_record import flow_project
from tests.runtime.test_sandbox_layout import project_alias
from tests.time_budget import hang_guard_s, scaled

__all__ = ["flow_project", "project_alias"]

# Poll window the blocked fake job must not beat (the poll answers RUNNING / queued).
_SHORT_POLL_S = scaled(0.05)
# Queue-credit budget; queued ticks must outlast it at any time scale.
_QUEUE_BUDGET_S = scaled(0.03)
_QUEUE_TICK_S = 0.01

# mcp_server.py lives at src/ root, outside the endpoints package
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

try:
    from booley.mcp import server as mcp_server
    from booley.mcp.server import (
        _dispatch_async_job,
        _dispatch_cancel,
        _dispatch_poll,
        _dispatch_report,
        _job_phase,
        _JobManager,
        _latest_report,
    )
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


def _blocks(result) -> list:
    """Text blocks of a dispatch result, including explicit error results."""
    if isinstance(result, mcp_server.McpDispatchResult):
        result = result.value
    return result[0] if isinstance(result, tuple) else result


def _structured(result) -> dict | None:
    """structuredContent dict of a dispatch result, or None when text-only."""
    if isinstance(result, mcp_server.McpDispatchResult):
        result = result.value
    return result[1] if isinstance(result, tuple) else None


def _text(result) -> str:
    return _blocks(result)[0].text


def _run_id_from(text: str) -> str:
    """Extract the run_id a detach/attach handoff message carries.

    ``_JobManager.active_run_id`` is gone (ADR 0028: no in-server admission
    slot), so tests recover the id the way an agent does — from the message.
    """
    match = re.search(r"run_id=([A-Za-z0-9_-]+)", text)
    assert match is not None, f"no run_id in message: {text!r}"
    return match.group(1)


class TestAsyncJobDispatch:
    """The submit/poll job model for heavy endpoints (ADR 0027)."""

    def test_submit_finishing_inline_returns_full_result(self, _report_env, monkeypatch):
        # A run that completes within the inline window behaves exactly like the
        # old synchronous path: full EXIT_CODE + stdout, no run_id handoff.
        mcp_runner_fake.install(monkeypatch, (0, "SIM OK", "", False), pid=4242)
        monkeypatch.setattr(mcp_server, "_job_inline_wait_seconds", hang_guard_s)

        async def scenario():
            jobs = _JobManager(_FakeLifetime())
            out = await _dispatch_async_job("sim", ["c"], 60, jobs, context=_call_ctx())
            return _text(out)

        import asyncio

        text = asyncio.run(scenario())
        assert "EXIT_CODE: 0" in text
        assert "SIM OK" in text
        assert "RUNNING" not in text

    def test_slow_submit_detaches_then_poll_resolves(self, _report_env, monkeypatch):
        import asyncio

        release = asyncio.Event()

        _seed_report(_report_env, "sim", {"flow": "sim", "report_text": "RESULT: PASS"})
        answer = (0, "DONE", "", False)
        mcp_runner_fake.install(monkeypatch, answer, pid=4242, gate=release)
        monkeypatch.setattr(mcp_server, "_job_inline_wait_seconds", lambda: 0.0)
        monkeypatch.setattr(mcp_server, "_job_poll_wait_seconds", lambda: _SHORT_POLL_S)

        async def scenario():
            life = _FakeLifetime()
            jobs = _JobManager(life)
            submit_out = await _dispatch_async_job("sim", ["c"], 60, jobs, context=_call_ctx())
            # Detached: RUNNING handoff, server held busy for the background run.
            assert "RUNNING" in _text(submit_out)
            run_id = _run_id_from(_text(submit_out))
            assert life.inflight == 1

            poll_running = await _dispatch_poll({"run_id": run_id}, jobs)
            assert "RUNNING" in _text(poll_running)

            release.set()
            poll_done = await _dispatch_poll({"run_id": run_id}, jobs)
            assert life.inflight == 0
            return _text(poll_done)

        text = asyncio.run(scenario())
        assert "EXIT_CODE: 0" in text
        assert "DONE" in text

    def test_asic_synthesize_slow_submit_detaches_then_poll_resolves(
        self, _report_env, monkeypatch
    ):
        # Issue 2 (booley_asic_synthesize_issues): a big synth run outlasts the
        # MCP client budget. It must detach (RUNNING + run_id) and resolve via
        # booley_poll, redeeming this run's freshness-stamped report — not just
        # simulate. Guards the report/timestamp seam for asic_synthesize.
        import asyncio

        release = asyncio.Event()

        # A synth report stamped inside the job's lifetime window, so the poll's
        # freshness gate vouches for it (report_ts >= started_at).
        _seed_report(
            _report_env,
            "synth",
            {
                "flow": "synth",
                "exit_code": 0,
                "timestamp": _utc_stamp(5),
                "report_text": "RESULT: PASS",
            },
        )
        answer = (0, "SYNTH DONE", "", False)
        mcp_runner_fake.install(monkeypatch, answer, pid=4242, gate=release)
        monkeypatch.setattr(mcp_server, "_job_inline_wait_seconds", lambda: 0.0)
        monkeypatch.setattr(mcp_server, "_job_poll_wait_seconds", lambda: _SHORT_POLL_S)

        async def scenario():
            life = _FakeLifetime()
            jobs = _JobManager(life)
            submit_out = await _dispatch_async_job(
                "synth", ["--target", "lite"], 60, jobs, context=_call_ctx()
            )
            assert "RUNNING" in _text(submit_out)
            run_id = _run_id_from(_text(submit_out))
            assert life.inflight == 1

            release.set()
            poll_done = await _dispatch_poll({"run_id": run_id}, jobs)
            assert life.inflight == 0
            return _text(poll_done)

        text = asyncio.run(scenario())
        assert "EXIT_CODE: 0" in text
        assert "SYNTH DONE" in text
        assert "RESULT: PASS" in text  # this run's freshness-gated report

    def test_second_heavy_endpoint_spawns_and_detaches(self, _report_env, monkeypatch):
        # ADR 0028: admission moved into the spawned child (on-disk slot
        # store), so the server no longer refuses a second heavy submit — it
        # spawns it too and the child queues for its class slot. The agent
        # gets a real run_id handoff, never BLOCKED.
        import asyncio

        release = asyncio.Event()

        mcp_runner_fake.install(monkeypatch, (0, "DONE", "", False), pid=4242, gate=release)
        monkeypatch.setattr(mcp_server, "_job_inline_wait_seconds", lambda: 0.0)

        async def scenario():
            jobs = _JobManager(_FakeLifetime())
            first = await _dispatch_async_job("sim", ["c"], 60, jobs, context=_call_ctx())
            assert "RUNNING" in _text(first)
            second = await _dispatch_async_job("fpga", ["c"], 60, jobs, context=_call_ctx())
            release.set()
            # Drain both jobs so the manager releases its lifetime holds.
            await jobs.wait(_run_id_from(_text(first)), hang_guard_s())
            await jobs.wait(_run_id_from(_text(second)), hang_guard_s())
            return _text(first), _text(second)

        first_text, second_text = asyncio.run(scenario())
        assert "BLOCKED" not in second_text
        assert "RUNNING" in second_text
        # A genuinely new job, not an attach onto the first one.
        assert _run_id_from(second_text) != _run_id_from(first_text)

    def test_duplicate_submit_attaches_to_inflight_run(self, _report_env, monkeypatch):
        # Idempotent attach: an identical re-submit (agent lost the handle to
        # its first call) joins the in-flight job via its durable record
        # (_find_attachable_job) instead of spawning a duplicate.
        # derive_status is pinned to the recorded status because a real
        # PID/argv identity match needs a live child we don't spawn here.
        import asyncio

        release = asyncio.Event()

        mcp_runner_fake.install(monkeypatch, (0, "DONE", "", False), pid=4242, gate=release)
        monkeypatch.setattr(mcp_server, "_job_inline_wait_seconds", lambda: 0.0)
        monkeypatch.setattr(
            mcp_server.jobrec, "derive_status", lambda rec, alive, **kw: rec.status
        )

        async def scenario():
            jobs = _JobManager(_FakeLifetime())
            first = await _dispatch_async_job("sim", ["c"], 60, jobs, context=_call_ctx())
            assert "RUNNING" in _text(first)
            run_id = _run_id_from(_text(first))

            dup = await _dispatch_async_job("sim", ["c"], 60, jobs, context=_call_ctx())
            text = _text(dup)
            assert "BLOCKED" not in text
            assert "attached" in text
            assert run_id in text  # same job, no fresh run_id

            release.set()
            await jobs.wait(run_id, hang_guard_s())
            return text

        asyncio.run(scenario())

    def test_duplicate_submit_different_argv_spawns_new_job(self, _report_env, monkeypatch):
        # Attach is for *identical* calls only: same endpoint with different argv
        # is a genuinely new run — ADR 0028 spawns it too and lets the child
        # queue for its class slot instead of refusing with BLOCKED.
        import asyncio

        release = asyncio.Event()

        mcp_runner_fake.install(monkeypatch, (0, "DONE", "", False), pid=4242, gate=release)
        monkeypatch.setattr(mcp_server, "_job_inline_wait_seconds", lambda: 0.0)

        async def scenario():
            jobs = _JobManager(_FakeLifetime())
            first = await _dispatch_async_job("sim", ["c"], 60, jobs, context=_call_ctx())
            second = await _dispatch_async_job("sim", ["--other"], 60, jobs, context=_call_ctx())
            release.set()
            await jobs.wait(_run_id_from(_text(first)), hang_guard_s())
            await jobs.wait(_run_id_from(_text(second)), hang_guard_s())
            return _text(first), _text(second)

        first_text, second_text = asyncio.run(scenario())
        assert "BLOCKED" not in second_text
        assert "RUNNING" in second_text
        assert _run_id_from(second_text) != _run_id_from(first_text)

    def test_poll_wait_seconds_long_poll_returns_result(self, _report_env, monkeypatch):
        # Long-poll (ADR 0027 amendment 2026-07-06): a poll carrying
        # wait_seconds blocks for the running job and returns the final result
        # when it finishes inside the window — one call instead of a poll-loop.
        import asyncio

        release = asyncio.Event()

        mcp_runner_fake.install(monkeypatch, (0, "DONE", "", False), pid=4242, gate=release)
        monkeypatch.setattr(mcp_server, "_job_inline_wait_seconds", lambda: 0.0)
        # Server default wait pinned to 0 so any blocking observed below is
        # attributable to the wait_seconds argument alone.
        monkeypatch.setattr(mcp_server, "_job_poll_wait_seconds", lambda: 0.0)

        async def scenario():
            jobs = _JobManager(_FakeLifetime())
            submit_out = await _dispatch_async_job("sim", ["c"], 60, jobs, context=_call_ctx())
            run_id = _run_id_from(_text(submit_out))
            # Job finishes shortly after the long-poll starts waiting.
            asyncio.get_running_loop().call_later(0.05, release.set)
            out = await _dispatch_poll({"run_id": run_id, "wait_seconds": hang_guard_s()}, jobs)
            return _text(out)

        text = asyncio.run(scenario())
        assert "EXIT_CODE: 0" in text
        assert "DONE" in text
        assert "RUNNING" not in text

    def test_poll_wait_seconds_zero_returns_running_immediately(self, _report_env, monkeypatch):
        # wait_seconds=0 overrides the server default wait and answers with the
        # current status at once — the job releases only 0.2s later, so a leaked
        # default wait (pinned to 5s here) would return the result instead.
        import asyncio

        release = asyncio.Event()

        mcp_runner_fake.install(monkeypatch, (0, "DONE", "", False), pid=4242, gate=release)
        monkeypatch.setattr(mcp_server, "_job_inline_wait_seconds", lambda: 0.0)
        monkeypatch.setattr(mcp_server, "_job_poll_wait_seconds", hang_guard_s)

        async def scenario():
            jobs = _JobManager(_FakeLifetime())
            submit_out = await _dispatch_async_job("sim", ["c"], 60, jobs, context=_call_ctx())
            run_id = _run_id_from(_text(submit_out))
            asyncio.get_running_loop().call_later(scaled(0.2), release.set)
            out = await _dispatch_poll({"run_id": run_id, "wait_seconds": 0}, jobs)
            text = _text(out)
            # Let the job drain so the JobManager releases its lifetime hold.
            release.set()
            await jobs.wait(run_id, hang_guard_s())
            return text

        text = asyncio.run(scenario())
        assert "RUNNING" in text
        assert "EXIT_CODE" not in text

    def test_requested_poll_wait_seconds_clamps_and_falls_back(self, monkeypatch):
        # Explicit values clamp to [0, 270]; absent/garbage falls back to the
        # server default (env knob), and bool is rejected as a caller bug.
        monkeypatch.setattr(mcp_server, "_job_poll_wait_seconds", lambda: 7.0)
        resolve = mcp_server._requested_poll_wait_seconds
        assert resolve({"wait_seconds": 999}) == 270.0
        assert resolve({"wait_seconds": -3}) == 0.0
        assert resolve({"wait_seconds": 25}) == 25.0
        assert resolve({}) == 7.0
        assert resolve({"wait_seconds": "10"}) == 7.0
        assert resolve({"wait_seconds": True}) == 7.0

    def test_poll_endpoint_schema_advertises_wait_seconds(self, monkeypatch):
        # An agent discovers long-poll through the schema; keep it advertised.
        monkeypatch.setenv("BOOLEY_MCP_DEVELOPER_AGENT", "1")
        endpoint_def = catalog._poll_mcp_tool_def()
        assert endpoint_def is not None
        description = endpoint_def["description"]
        assert "Claude and Codex:" in description
        assert "omit 'wait_seconds'" in description
        assert "same running cell" in description
        assert "do not start another booley_poll call" in description
        assert "wait_seconds=240" not in description
        assert "yield_time_ms" not in description
        props = endpoint_def["schema"]["properties"]
        assert props["wait_seconds"]["type"] == "integer"
        assert props["wait_seconds"]["minimum"] == 0
        assert props["wait_seconds"]["maximum"] == 270
        default_wait_seconds = catalog._DEFAULT_JOB_POLL_WAIT_SECONDS
        assert f"{default_wait_seconds:g}s" in props["wait_seconds"]["description"]
        assert "wait_seconds" not in endpoint_def["schema"]["required"]

    def test_poll_without_run_id_has_nothing_to_wait_for(self, _report_env):
        import asyncio

        jobs = _JobManager(_FakeLifetime())
        out = asyncio.run(_dispatch_poll({}, jobs))
        assert "NOTHING TO WAIT FOR" in _text(out)

    def test_poll_unknown_run_id(self, _report_env):
        import asyncio

        jobs = _JobManager(_FakeLifetime())
        out = asyncio.run(_dispatch_poll({"run_id": "nope-1"}, jobs))
        assert "Unknown run_id" in _text(out)
        assert out.is_error is True

    def test_poll_reconnect_terminal_from_disk(self, _report_env):
        # A fresh server (new JobManager, empty in-memory registry) still
        # resolves a finished job from its durable on-disk record.
        import asyncio

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-x-1",
                endpoint="sim",
                started_at="t",
                timeout_s=60,
                pid=4242,
                status=jobrec.STATUS_DONE,
                exit_code=0,
            ),
            root=session_jobs_dir(),
        )
        _seed_report(_report_env, "sim", {"flow": "sim", "report_text": "RESULT: PASS"})
        jobs = _JobManager(_FakeLifetime())
        out = asyncio.run(_dispatch_poll({"run_id": "simulate-x-1"}, jobs))
        text = _text(out)
        assert "EXIT_CODE: 0" in text
        assert "RESULT: PASS" in text

    def test_poll_reconnect_cancelled_job_is_error(self, _report_env):
        import asyncio

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-x-cancelled",
                endpoint="sim",
                started_at="t",
                timeout_s=60,
                status=jobrec.STATUS_CANCELLED,
                exit_code=130,
            ),
            root=session_jobs_dir(),
        )
        jobs = _JobManager(_FakeLifetime())

        result = asyncio.run(_dispatch_poll({"run_id": "simulate-x-cancelled"}, jobs))

        assert isinstance(result, mcp_server.McpDispatchResult)
        assert result.is_error is True
        assert "EXIT_CODE: 130" in _text(result)
        assert "CANCELLED" in _text(result)

    def test_poll_reconnect_running_dead_pid_is_failed(self, _report_env):
        # A record left 'running' after a restart, whose PID is gone, resolves
        # as failed rather than a ghost that polls forever.
        import asyncio

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-x-2",
                endpoint="sim",
                started_at="t",
                timeout_s=60,
                pid=2_000_000_000,
                status=jobrec.STATUS_RUNNING,
            ),
            root=session_jobs_dir(),
        )
        jobs = _JobManager(_FakeLifetime())
        out = asyncio.run(_dispatch_poll({"run_id": "simulate-x-2"}, jobs))
        assert "EXIT_CODE: 2" in _text(out)

    def test_poll_orphan_with_fresh_report_adopts_outcome(self, _report_env):
        # Server SIGKILLed mid-run, child survived, finished, wrote its report,
        # then exited: the record never went terminal. The fresh report proves
        # the run completed — its exit code wins over a blanket EXIT_CODE: 2.
        import asyncio

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-x-5",
                endpoint="sim",
                started_at=_utc_stamp(-30),
                timeout_s=600,
                pid=2_000_000_000,
                status=jobrec.STATUS_RUNNING,
            ),
            root=session_jobs_dir(),
        )
        _seed_report(
            _report_env,
            "sim",
            {
                "flow": "sim",
                "exit_code": 0,
                "timestamp": _utc_stamp(-5),
                "report_text": "RESULT: PASS",
            },
        )
        jobs = _JobManager(_FakeLifetime())
        text = _text(asyncio.run(_dispatch_poll({"run_id": "simulate-x-5"}, jobs)))
        assert "EXIT_CODE: 0" in text
        assert "RESULT: PASS" in text

    def test_poll_drops_report_predating_the_job(self, _report_env):
        # A run that died before writing anything must not be dressed up with
        # the previous run's report of the same endpoint.
        import asyncio

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-x-6",
                endpoint="sim",
                started_at=_utc_stamp(-50),
                timeout_s=600,
                pid=4242,
                status=jobrec.STATUS_FAILED,
                exit_code=1,
            ),
            root=session_jobs_dir(),
        )
        _seed_report(
            _report_env,
            "sim",
            {
                "flow": "sim",
                "exit_code": 0,
                "timestamp": _utc_stamp(-3600),
                "report_text": "RESULT: PASS",
            },
        )
        jobs = _JobManager(_FakeLifetime())
        text = _text(asyncio.run(_dispatch_poll({"run_id": "simulate-x-6"}, jobs)))
        assert "EXIT_CODE: 1" in text
        assert "RESULT: PASS" not in text

    def test_poll_report_after_job_deadline_cannot_vouch(self, _report_env):
        # A report written long past the job's watchdog window belongs to a
        # LATER run of the same endpoint — it must not rescue this (dead) job to
        # its exit code, nor be attached as this job's result.
        import asyncio

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-x-8",
                endpoint="sim",
                started_at=_utc_stamp(-7200),
                timeout_s=60,
                pid=2_000_000_000,
                status=jobrec.STATUS_RUNNING,
            ),
            root=session_jobs_dir(),
        )
        _seed_report(
            _report_env,
            "sim",
            {
                "flow": "sim",
                "exit_code": 0,
                "timestamp": _utc_stamp(-5),
                "report_text": "RESULT: PASS",
            },
        )
        jobs = _JobManager(_FakeLifetime())
        text = _text(asyncio.run(_dispatch_poll({"run_id": "simulate-x-8"}, jobs)))
        assert "EXIT_CODE: 2" in text
        assert "RESULT: PASS" not in text

    def test_poll_live_pid_past_deadline_resolves_failed(self, _report_env):
        # PID-reuse ghost: the recorded PID is alive (it's ours!) but the job's
        # watchdog budget is long gone — the poll must go terminal, not RUNNING.
        import asyncio
        import os

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-x-7",
                endpoint="sim",
                started_at=_utc_stamp(-7200),
                timeout_s=60,
                pid=os.getpid(),
                status=jobrec.STATUS_RUNNING,
            ),
            root=session_jobs_dir(),
        )
        jobs = _JobManager(_FakeLifetime())
        text = _text(asyncio.run(_dispatch_poll({"run_id": "simulate-x-7"}, jobs)))
        assert "RUNNING" not in text
        assert "EXIT_CODE: 2" in text

    def test_poll_endpoint_always_visible(self, monkeypatch):
        # Unlike booley_report, poll must be reachable in Ticket-Mode too.
        monkeypatch.delenv("BOOLEY_MCP_DEVELOPER_AGENT", raising=False)
        monkeypatch.delenv("BOOLEY_NESTED_AGENT", raising=False)
        monkeypatch.setenv("BOOLEY_MCP_TOOLS", "sim")  # explicit allowlist
        assert catalog.utilities_visible(catalog.Exposure.from_mapping(os.environ)) is True


class TestAttachSurvivesRestart:
    """A restarted server re-attaches duplicate submits from disk records.

    The in-server admission slot is gone (ADR 0028): what must survive a
    restart is idempotent attach — an identical re-submit joining the still
    live detached child via its durable record (``_find_attachable_job``)
    instead of double-spawning a multi-minute EDA run.
    """

    def test_duplicate_submit_attaches_to_surviving_job(self, _report_env, monkeypatch):
        # The lost-handle retry across a server restart: identical argv joins
        # the surviving job (resolved from its durable record) instead of
        # spawning a duplicate. derive_status is pinned RUNNING because a
        # real /proc argv-identity match needs a live child we don't spawn.
        import asyncio
        import os

        monkeypatch.setattr(
            mcp_server.jobrec, "derive_status", lambda rec, alive, **kw: jobrec.STATUS_RUNNING
        )
        # The adopted-job path now honors the inline wait as a disk long-poll
        # (pinned RUNNING would otherwise block the full 240s default here).
        monkeypatch.setattr(mcp_server, "_job_inline_wait_seconds", lambda: 0.0)
        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-y-5",
                endpoint="sim",
                started_at=_utc_stamp(-10),
                timeout_s=600,
                pid=os.getpid(),
                status=jobrec.STATUS_RUNNING,
                argv=["c"],
            ),
            root=session_jobs_dir(),
        )
        assert mcp_server._find_attachable_job("sim", ["c"]) == "simulate-y-5"
        # Fresh manager = restarted server: no in-memory task for the job.
        jobs = _JobManager(_FakeLifetime())
        out = asyncio.run(_dispatch_async_job("sim", ["c"], 60, jobs, context=_call_ctx()))
        text = _text(out)
        assert "BLOCKED" not in text
        assert "RUNNING" in text
        assert "simulate-y-5" in text  # attached to the survivor, no new run_id

    def test_dead_pid_record_is_not_attachable(self, _report_env):
        # A ghost record (dead PID) must not capture the new submit even
        # though its raw status still says running.
        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-y-2",
                endpoint="sim",
                started_at=_utc_stamp(-10),
                timeout_s=600,
                pid=2_000_000_000,
                status=jobrec.STATUS_RUNNING,
                argv=["c"],
            ),
            root=session_jobs_dir(),
        )
        assert mcp_server._find_attachable_job("sim", ["c"]) is None

    def test_expired_deadline_record_is_not_attachable(self, _report_env):
        # PID-reuse ghost: live PID (ours) but the job's watchdog budget is
        # long gone — derive_status filters it out of the attach scan.
        import os

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-y-3",
                endpoint="sim",
                started_at=_utc_stamp(-7200),
                timeout_s=60,
                pid=os.getpid(),
                status=jobrec.STATUS_RUNNING,
                argv=["c"],
            ),
            root=session_jobs_dir(),
        )
        assert mcp_server._find_attachable_job("sim", ["c"]) is None

    def test_terminal_record_spawns_fresh_run(self, _report_env, monkeypatch):
        # A *finished* identical job is never replayed (the workspace may
        # have changed since) — the submit runs fresh instead of attaching.
        import asyncio
        import os

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-y-4",
                endpoint="sim",
                started_at=_utc_stamp(-10),
                timeout_s=600,
                pid=os.getpid(),
                status=jobrec.STATUS_DONE,
                exit_code=0,
                argv=["c"],
            ),
            root=session_jobs_dir(),
        )
        assert mcp_server._find_attachable_job("sim", ["c"]) is None

        mcp_runner_fake.install(monkeypatch, (0, "FRESH RUN", "", False), pid=4242)
        monkeypatch.setattr(mcp_server, "_job_inline_wait_seconds", hang_guard_s)
        jobs = _JobManager(_FakeLifetime())
        text = _text(asyncio.run(_dispatch_async_job("sim", ["c"], 60, jobs, context=_call_ctx())))
        assert "FRESH RUN" in text  # a new run really executed
        assert "simulate-y-4" not in text  # not attached to the finished job


# A run-alone claim: fits an empty store, so a submitted entry is promoted on refresh.
_RUN_ALONE = job_slots.MemoryClaim(budget_mb=1024.0, run_alone=True)


class TestCancel:
    """The synthetic booley_cancel endpoint stops queued and running jobs."""

    @pytest.fixture(autouse=True)
    def _short_process_grace(self, monkeypatch):
        # These tests own the child process, so a SIGTERM'ed child remains a
        # zombie until the assertion below calls wait().  A PID liveness probe
        # correctly continues to see that unreaped PID and would spend the full
        # five-second production cleanup grace in every case.  Keep the force-
        # kill branch covered without adding a deterministic 15 seconds to the
        # unit suite.
        monkeypatch.setattr(endpoint_process, "CANCEL_GRACE_SECONDS", 0.01)

    @staticmethod
    def _cancel(arguments):
        import asyncio

        jobs = _JobManager(_FakeLifetime())
        return asyncio.run(_dispatch_cancel(arguments, jobs))

    def test_missing_run_id(self, _report_env):
        out = self._cancel({})
        assert "Provide the 'run_id'" in _text(out)

    def test_unknown_run_id(self, _report_env):
        out = self._cancel({"run_id": "nope-1"})
        assert "Unknown run_id" in _text(out)

    def test_terminal_job_nothing_to_cancel(self, _report_env):
        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-c-1",
                endpoint="sim",
                started_at=_utc_stamp(-10),
                timeout_s=600,
                pid=4242,
                status=jobrec.STATUS_DONE,
                exit_code=0,
            ),
            root=session_jobs_dir(),
        )
        out = self._cancel({"run_id": "simulate-c-1"})
        assert "already finished" in _text(out)

    def test_running_job_without_slot_entry_is_cancelled(self, _report_env):
        import subprocess

        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"],
            start_new_session=sys.platform != "win32",
        )
        try:
            jobrec.write_record(
                jobrec.JobRecord(
                    run_id="simulate-c-2",
                    endpoint="sim",
                    started_at=_utc_stamp(-10),
                    timeout_s=600,
                    pid=child.pid,
                    status=jobrec.STATUS_RUNNING,
                ),
                root=session_jobs_dir(),
            )
            out = self._cancel({"run_id": "simulate-c-2"})
            assert "CANCELLED: running job" in _text(out)
            child.wait(timeout=hang_guard_s())
            got = jobrec.read_record("simulate-c-2", root=session_jobs_dir())
            assert got is not None and got.status == jobrec.STATUS_CANCELLED
            assert got.exit_code == 130
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=hang_guard_s())

    def test_slot_holder_is_cancelled(self, _report_env):
        import subprocess

        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"],
            start_new_session=sys.platform != "win32",
        )
        try:
            jobrec.write_record(
                jobrec.JobRecord(
                    run_id="simulate-c-4",
                    endpoint="sim",
                    started_at=_utc_stamp(-10),
                    timeout_s=600,
                    pid=child.pid,
                    status=jobrec.STATUS_RUNNING,
                ),
                root=session_jobs_dir(),
            )
            root = job_slots.slots_dir()
            assert root is not None
            store = job_slots.SlotStore(root)
            token = store.submit(job_slots.CLASS_MEMORY, pid=child.pid, argv=[], memory=_RUN_ALONE)
            assert store.refresh(token).state == job_slots.HOLDING
            out = self._cancel({"run_id": "simulate-c-4"})
            assert "CANCELLED: running job" in _text(out)
            child.wait(timeout=hang_guard_s())
            got = jobrec.read_record("simulate-c-4", root=session_jobs_dir())
            assert got is not None and got.status == jobrec.STATUS_CANCELLED
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=hang_guard_s())

    def test_queued_job_is_cancelled(self, _report_env):
        # A real queued child: a live sleeping process holding a waiter entry
        # in the slot store. Cancel SIGTERMs it and marks it cancelled.
        import signal as _signal
        import subprocess
        import sys

        # Cross-platform idle child: ``sleep`` is not a Windows command.
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"],
            start_new_session=sys.platform != "win32",
        )
        try:
            jobrec.write_record(
                jobrec.JobRecord(
                    run_id="simulate-c-3",
                    endpoint="sim",
                    started_at=_utc_stamp(-10),
                    timeout_s=600,
                    pid=child.pid,
                    status=jobrec.STATUS_RUNNING,
                ),
                root=session_jobs_dir(),
            )
            root = job_slots.slots_dir()
            assert root is not None
            # Waiter entry, never refreshed → stays queued at position 0.
            # argv=[] skips the /proc identity check for the fake claim.
            job_slots.SlotStore(root).submit(
                job_slots.CLASS_MEMORY, pid=child.pid, argv=[], memory=_RUN_ALONE
            )
            out = self._cancel({"run_id": "simulate-c-3"})
            text = _text(out)
            assert "CANCELLED" in text
            assert "withdrawn" in text
            # The queued child really stopped. POSIX exposes the terminating
            # signal; Windows taskkill uses its own non-zero exit status.
            returncode = child.wait(timeout=hang_guard_s())
            if sys.platform == "win32":
                assert returncode != 0
            else:
                assert returncode == -_signal.SIGTERM
            got = jobrec.read_record("simulate-c-3", root=session_jobs_dir())
            assert got is not None
            assert got.status == jobrec.STATUS_CANCELLED
            assert got.exit_code == 130
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=hang_guard_s())

    def test_in_process_running_job_cancels_supervisor_and_persists_outcome(
        self, _report_env, monkeypatch
    ):
        import asyncio

        async def scenario():
            started = asyncio.Event()
            mcp_runner_fake.install(monkeypatch, pid=4242, started=started, gate=asyncio.Event())
            monkeypatch.setattr(
                jobrec, "derive_status", lambda _rec, _alive, **_kwargs: jobrec.STATUS_RUNNING
            )
            jobs = _JobManager(_FakeLifetime())
            run_id = jobs.submit("sim", ["fake-endpoint"], 600, context=_call_ctx())
            await started.wait()
            out = await _dispatch_cancel({"run_id": run_id}, jobs)
            return run_id, out, jobs

        run_id, out, jobs = asyncio.run(scenario())
        assert "CANCELLED: running job" in _text(out)
        record = jobrec.read_record(run_id, root=session_jobs_dir())
        assert record is not None and record.status == jobrec.STATUS_CANCELLED
        assert "CANCELLED" in jobs.result_text(run_id)
        assert not list(_report_env.glob("*.jsonl"))

    def test_server_shutdown_cancellation_is_not_mislabeled_as_user_cancel(
        self, _report_env, monkeypatch
    ):
        import asyncio

        async def scenario():
            started = asyncio.Event()
            mcp_runner_fake.install(monkeypatch, pid=4242, started=started, gate=asyncio.Event())
            jobs = _JobManager(_FakeLifetime())
            run_id = jobs.submit("sim", ["fake-endpoint"], 600, context=_call_ctx())
            await started.wait()
            task = jobs._tasks[run_id]
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            return run_id

        import contextlib

        run_id = asyncio.run(scenario())
        record = jobrec.read_record(run_id, root=session_jobs_dir())
        assert record is not None and record.status == jobrec.STATUS_RUNNING
        assert not list(_report_env.glob("*.jsonl"))

    def test_adopted_cancel_persists_only_after_process_stops(self, _report_env, monkeypatch):
        import asyncio
        import os

        rec = jobrec.JobRecord(
            run_id="sim-adopted-atomic",
            endpoint="sim",
            started_at=_utc_stamp(-10),
            timeout_s=600,
            pid=os.getpid(),
        )
        jobrec.write_record(rec, root=session_jobs_dir())
        jobs = _JobManager(_FakeLifetime())

        async def stop(_pid, _grace=None):
            current = jobrec.read_record(rec.run_id, root=session_jobs_dir())
            assert current is not None and current.status == jobrec.STATUS_RUNNING

        monkeypatch.setattr(mcp_server, "_cancel_adopted_process_group", stop)
        monkeypatch.setattr(jobs, "_adopt_report_outcome", lambda _rec: False)

        phase = asyncio.run(jobs.cancel(rec.run_id))

        assert phase == "running"
        final = jobrec.read_record(rec.run_id, root=session_jobs_dir())
        assert final is not None and final.status == jobrec.STATUS_CANCELLED

    def test_adopted_cancel_preserves_completion_that_wins_race(self, _report_env, monkeypatch):
        import asyncio
        import os

        rec = jobrec.JobRecord(
            run_id="sim-adopted-finished",
            endpoint="sim",
            started_at=_utc_stamp(-10),
            timeout_s=600,
            pid=os.getpid(),
        )
        jobrec.write_record(rec, root=session_jobs_dir())
        jobs = _JobManager(_FakeLifetime())
        checks = 0

        def adopt(current):
            nonlocal checks
            checks += 1
            if checks == 1:
                return False
            jobs._record_terminal(current, 0, timed_out=False)
            return True

        async def stop(_pid, _grace=None):
            return None

        monkeypatch.setattr(jobs, "_adopt_report_outcome", adopt)
        monkeypatch.setattr(mcp_server, "_cancel_adopted_process_group", stop)

        phase = asyncio.run(jobs.cancel(rec.run_id))

        assert phase == "finished"
        final = jobrec.read_record(rec.run_id, root=session_jobs_dir())
        assert final is not None and final.status == jobrec.STATUS_DONE

    def test_cancel_endpoint_visible_wherever_poll_is(self, monkeypatch):
        # Like poll, cancel must be reachable in Ticket-Mode too: any server
        # that hands back a queued run_id must let the caller withdraw it.
        monkeypatch.delenv("BOOLEY_MCP_DEVELOPER_AGENT", raising=False)
        monkeypatch.delenv("BOOLEY_NESTED_AGENT", raising=False)
        monkeypatch.setenv("BOOLEY_MCP_TOOLS", "sim")  # explicit allowlist
        endpoint_def = catalog._cancel_mcp_tool_def()
        assert endpoint_def is not None
        assert endpoint_def["name"] == "booley_cancel"
        assert endpoint_def["schema"]["required"] == ["run_id"]


class TestJobPhase:
    """Phase narration: a slot-store waiter reads QUEUED, everything else RUNNING."""

    def test_waiter_entry_reads_queued_with_position(self, _report_env):
        import os

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-p-1",
                endpoint="sim",
                started_at=_utc_stamp(-5),
                timeout_s=600,
                pid=os.getpid(),
                status=jobrec.STATUS_RUNNING,
            ),
            root=session_jobs_dir(),
        )
        root = job_slots.slots_dir()
        assert root is not None
        job_slots.SlotStore(root).submit(
            job_slots.CLASS_MEMORY, pid=os.getpid(), argv=[], memory=_RUN_ALONE
        )
        assert _job_phase("simulate-p-1") == (
            "QUEUED (position 1): waits to run alone (memory estimate unknown or above the Memory Budget)"
        )

    def test_memory_waiter_phase_reports_need_free_memory_and_holders(self, _report_env):
        import os

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-p-4",
                endpoint="sim",
                started_at=_utc_stamp(-5),
                timeout_s=600,
                pid=os.getpid(),
                status=jobrec.STATUS_RUNNING,
            ),
            root=session_jobs_dir(),
        )
        root = job_slots.slots_dir()
        assert root is not None
        store = job_slots.SlotStore(root)
        for run_id, mib in (("run-1", 200.0), ("run-2", 500.0)):
            holder = store.submit(
                job_slots.CLASS_MEMORY,
                pid=os.getppid(),  # another live process: this one is the queued Job
                memory=job_slots.MemoryClaim(budget_mb=1000.0, reservation_mb=mib),
                job=job_slots.JobLabel(run_id, "synth", "a"),
            )
            assert store.refresh(holder).state == job_slots.HOLDING
        store.submit(
            job_slots.CLASS_MEMORY,
            pid=os.getpid(),
            memory=job_slots.MemoryClaim(budget_mb=1000.0, reservation_mb=400.0),
        )

        assert _job_phase("simulate-p-4") == (
            "QUEUED (position 1): needs 400 MiB; 300 MiB free of the 1,000 MiB Memory Budget; "
            "largest holders: run-2 (synth, a) 500 MiB, run-1 (synth, a) 200 MiB"
        )

    def test_no_slot_entry_reads_running(self, _report_env):
        import os

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-p-2",
                endpoint="sim",
                started_at=_utc_stamp(-5),
                timeout_s=600,
                pid=os.getpid(),
                status=jobrec.STATUS_RUNNING,
            ),
            root=session_jobs_dir(),
        )
        assert _job_phase("simulate-p-2") == "RUNNING"

    def test_holder_entry_reads_running(self, _report_env):
        import os

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-p-3",
                endpoint="sim",
                started_at=_utc_stamp(-5),
                timeout_s=600,
                pid=os.getpid(),
                status=jobrec.STATUS_RUNNING,
            ),
            root=session_jobs_dir(),
        )
        root = job_slots.slots_dir()
        assert root is not None
        store = job_slots.SlotStore(root)
        token = store.submit(job_slots.CLASS_MEMORY, pid=os.getpid(), argv=[], memory=_RUN_ALONE)
        assert store.refresh(token).state == job_slots.HOLDING
        assert _job_phase("simulate-p-3") == "RUNNING"

    def test_requeued_waiter_reads_queued_with_its_reason(self, _report_env):
        import os

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-p-4",
                endpoint="sim",
                started_at=_utc_stamp(-5),
                timeout_s=600,
                pid=os.getpid(),
                status=jobrec.STATUS_RUNNING,
            ),
            root=session_jobs_dir(),
        )
        root = job_slots.slots_dir()
        assert root is not None
        store = job_slots.SlotStore(root)
        holder = store.submit(
            job_slots.CLASS_MEMORY,
            pid=os.getppid(),  # another live process: this one is the queued Job
            memory=job_slots.MemoryClaim(budget_mb=1000.0, reservation_mb=200.0),
            job=job_slots.JobLabel("run-1", "synth", "a"),
        )
        assert store.refresh(holder).state == job_slots.HOLDING
        token = store.submit(
            job_slots.CLASS_MEMORY,
            pid=os.getpid(),
            memory=job_slots.MemoryClaim(budget_mb=1000.0, run_alone=True),
            queue_reason="requeued after out-of-memory",
        )
        # The queue detail and the requeue reason read together.
        assert _job_phase("simulate-p-4") == (
            "QUEUED (position 1): waits to run alone (requeued after out-of-memory); "
            "largest holders: run-1 (synth, a) 200 MiB"
        )
        # Contrast: the same waiter without a reason reads without it.
        store.release(token)
        store.submit(
            job_slots.CLASS_MEMORY,
            pid=os.getpid(),
            memory=job_slots.MemoryClaim(budget_mb=1000.0, run_alone=True),
        )
        assert "requeued" not in _job_phase("simulate-p-4")


def _catalog_definition(kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """The definition the catalog itself builds for a lint or a Project Custom Flow."""
    from booley.mcp import catalog_worker

    if kind == "lint":
        definition, error = catalog._import_and_extract("flow", import_prefix="booley.flows.lint")
    else:
        monkeypatch.syspath_prepend(str(tmp_path))
        definition, error = catalog_worker._import_and_extract_file(
            _write_direct_custom_flow(tmp_path)
        )
    assert error is None and definition is not None
    return definition


@pytest.mark.parametrize("kind", ["lint", "custom_flow"])
class TestMemoryAdmittedEndpointsRunAsJobs:
    """A Job memory admission can queue hands back a run_id (ADR 0087, ADR 0027)."""

    @staticmethod
    def _stand_in_child(monkeypatch, pid: int, release: asyncio.Event | None):
        mcp_runner_fake.install(monkeypatch, (0, "CHILD DONE", "", False), pid=pid, gate=release)
        monkeypatch.setattr(mcp_server, "_job_inline_wait_seconds", lambda: _SHORT_POLL_S)

    def test_queued_call_hands_back_run_id_and_poll_follows_the_job(
        self, kind, _report_env, monkeypatch
    ):
        definition = _catalog_definition(kind, _report_env, monkeypatch)
        name = definition["name"]
        release = asyncio.Event()
        self._stand_in_child(monkeypatch, os.getpid(), release)
        root = job_slots.slots_dir()
        assert root is not None
        store = job_slots.SlotStore(root)
        waiter = store.submit(job_slots.CLASS_MEMORY, pid=os.getpid(), argv=[], memory=_RUN_ALONE)
        queued = "QUEUED (position 1): waits to run alone"

        async def scenario():
            jobs = _JobManager(_FakeLifetime())
            handoff = _text(
                await _bounded(
                    mcp_server._dispatch_booley_mcp_tool(name, {}, definition, {}, jobs)
                )
            )
            assert handoff.startswith(queued)
            run_id = _run_id_from(handoff)
            poll = {"run_id": run_id, "wait_seconds": 0}
            assert _text(await _dispatch_poll(poll, jobs)).startswith(queued)
            assert store.refresh(waiter).state == job_slots.HOLDING
            assert _text(await _dispatch_poll(poll, jobs)).startswith("RUNNING: job ")
            release.set()
            done = {"run_id": run_id, "wait_seconds": hang_guard_s()}
            return _text(await _bounded(_dispatch_poll(done, jobs)))

        text = asyncio.run(scenario())
        assert "EXIT_CODE: 0" in text and "CHILD DONE" in text

    def test_call_finishing_within_the_inline_wait_returns_its_result(
        self, kind, _report_env, monkeypatch
    ):
        definition = _catalog_definition(kind, _report_env, monkeypatch)
        self._stand_in_child(monkeypatch, 4_194_305, None)

        async def scenario():
            jobs = _JobManager(_FakeLifetime())
            return _text(
                await _bounded(
                    mcp_server._dispatch_booley_mcp_tool(
                        definition["name"], {}, definition, {}, jobs
                    )
                )
            )

        text = asyncio.run(scenario())
        assert "EXIT_CODE: 0" in text and "CHILD DONE" in text
        assert "run_id=" not in text


async def _bounded(awaitable):
    return await asyncio.wait_for(awaitable, hang_guard_s())


def test_every_builtin_endpoint_is_memory_admitted():
    """The audit: each built-in endpoint memory admission can queue runs as a Job."""
    from booley.mcp.registry import discover_mcp_tools

    definitions, errors = catalog.discover_builtin_definitions(
        discover_mcp_tools(), catalog.Exposure()
    )
    assert not errors
    admitted = {d["name"] for d in definitions if d["memory_admitted"]}
    assert admitted == {"sim", "lint", "synth", "fpga", "mutation", "reviewer", "coverage_analyst"}
    for name in admitted:
        assert name in catalog._POLL_MCP_TOOL_DESCRIPTION


class TestReconcileOrphanedJobs:
    """On server start, ghost 'running' records become terminal (ADR 0027)."""

    @pytest.fixture(autouse=True)
    def _top_level(self, monkeypatch):
        # Reconcile only runs in TOP_LEVEL (outer) bootstrap context.
        monkeypatch.delenv("BOOLEY_MCP_NESTED", raising=False)

    def test_dead_running_record_flipped_to_failed(self, _report_env):
        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-x-1",
                endpoint="sim",
                started_at="t",
                timeout_s=60,
                pid=2_000_000_000,
                status=jobrec.STATUS_RUNNING,
            ),
            root=session_jobs_dir(),
        )
        mcp_server._reconcile_orphaned_jobs()
        got = jobrec.read_record("simulate-x-1", root=session_jobs_dir())
        assert got is not None
        assert got.status == jobrec.STATUS_FAILED
        assert got.exit_code == 2

    def test_live_running_record_untouched(self, _report_env):
        import os

        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-x-2",
                endpoint="sim",
                started_at="t",
                timeout_s=60,
                pid=os.getpid(),
                status=jobrec.STATUS_RUNNING,
            ),
            root=session_jobs_dir(),
        )
        mcp_server._reconcile_orphaned_jobs()
        got = jobrec.read_record("simulate-x-2", root=session_jobs_dir())
        assert got is not None and got.status == jobrec.STATUS_RUNNING

    def test_terminal_record_untouched(self, _report_env):
        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-x-3",
                endpoint="sim",
                started_at="t",
                timeout_s=60,
                pid=2_000_000_000,
                status=jobrec.STATUS_DONE,
                exit_code=0,
            ),
            root=session_jobs_dir(),
        )
        mcp_server._reconcile_orphaned_jobs()
        got = jobrec.read_record("simulate-x-3", root=session_jobs_dir())
        assert got is not None and got.status == jobrec.STATUS_DONE
        assert got.exit_code == 0

    def test_dead_record_with_fresh_report_adopts_outcome(self, _report_env):
        # The run completed (fresh report on disk) but the server died before
        # recording: reconcile adopts the run's real exit code instead of
        # branding a finished run as failed.
        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-x-5",
                endpoint="sim",
                started_at=_utc_stamp(-30),
                timeout_s=600,
                pid=2_000_000_000,
                status=jobrec.STATUS_RUNNING,
            ),
            root=session_jobs_dir(),
        )
        _seed_report(
            _report_env,
            "sim",
            {
                "flow": "sim",
                "exit_code": 0,
                "timestamp": _utc_stamp(-5),
                "report_text": "RESULT: PASS",
            },
        )
        mcp_server._reconcile_orphaned_jobs()
        got = jobrec.read_record("simulate-x-5", root=session_jobs_dir())
        assert got is not None
        assert got.status == jobrec.STATUS_DONE
        assert got.exit_code == 0

    def test_nested_mode_skips_reconcile(self, _report_env, monkeypatch):
        monkeypatch.setenv("BOOLEY_MCP_NESTED", "1")
        jobrec.write_record(
            jobrec.JobRecord(
                run_id="simulate-x-4",
                endpoint="sim",
                started_at="t",
                timeout_s=60,
                pid=2_000_000_000,
                status=jobrec.STATUS_RUNNING,
            ),
            root=session_jobs_dir(),
        )
        mcp_server._reconcile_orphaned_jobs()
        got = jobrec.read_record("simulate-x-4", root=session_jobs_dir())
        # Left alone: a nested specialist must not adjudicate shared records.
        assert got is not None and got.status == jobrec.STATUS_RUNNING


class TestQueueCreditWatchdog:
    """The outer watchdog charges only ACTIVE time — queue wait is free."""

    class _NeverExits:
        pid = 4242

        def __init__(self):
            import asyncio

            self._event = asyncio.Event()

        async def wait(self):
            await self._event.wait()
            return 0

        def exit_now(self):
            self._event.set()

    def test_queue_time_is_not_charged(self, monkeypatch):
        # Queued for well past the whole budget, then the process exits as
        # soon as it goes active: must be True (exited), never a timeout.
        import asyncio

        monkeypatch.setattr(endpoint_process, "_WATCHDOG_TICK_SECONDS", _QUEUE_TICK_S)
        proc = self._NeverExits()
        queued_ticks = math.ceil(3 * _QUEUE_BUDGET_S / _QUEUE_TICK_S)
        state = {"calls": 0}
        first_active = []

        def is_queued() -> bool:
            state["calls"] += 1
            if state["calls"] > queued_ticks:  # ~3x the queue budget
                proc.exit_now()
                return False
            return True

        exited = asyncio.run(
            mcp_server._wait_with_queue_credit(
                proc, _QUEUE_BUDGET_S, is_queued, lambda: first_active.append(1)
            )
        )
        assert exited is True
        assert len(first_active) == 1  # stamped once, on the queued→active flip

    def test_active_time_still_times_out(self, monkeypatch):
        import asyncio

        monkeypatch.setattr(endpoint_process, "_WATCHDOG_TICK_SECONDS", 0.01)
        proc = self._NeverExits()
        exited = asyncio.run(
            mcp_server._wait_with_queue_credit(proc, _QUEUE_BUDGET_S, lambda: False, None)
        )
        assert exited is False


class TestAttachStripsTranscriptDir:
    def test_strip_removes_flag_and_value_only(self):
        argv = ["python", "-m", "x", "--transcript-dir", "/t/1", "--slug", "s"]
        assert job_results._strip_transcript_dir(argv) == ["python", "-m", "x", "--slug", "s"]
        assert job_results._strip_transcript_dir(["a", "b"]) == ["a", "b"]

    def test_specialist_resubmit_attaches_despite_fresh_transcript_dir(
        self, _report_env, monkeypatch
    ):
        # The per-call numbered --transcript-dir made specialist argv unique
        # per submit, so the duplicate-submit attach NEVER matched for the
        # exact endpoints whose duplicates each burn a full LLM sub-agent run.
        import os

        monkeypatch.setattr(
            mcp_server.jobrec, "derive_status", lambda rec, alive, **kw: jobrec.STATUS_RUNNING
        )
        jobrec.write_record(
            jobrec.JobRecord(
                run_id="reviewer-z-1",
                endpoint="reviewer",
                started_at=_utc_stamp(-10),
                timeout_s=1800,
                pid=os.getpid(),
                status=jobrec.STATUS_RUNNING,
                argv=["python", "-m", "booley.specialists.reviewer", "--transcript-dir", "/t/1"],
            ),
            root=session_jobs_dir(),
        )
        cmd = ["python", "-m", "booley.specialists.reviewer", "--transcript-dir", "/t/2"]
        assert mcp_server._find_attachable_job("reviewer", cmd) == "reviewer-z-1"

    def test_different_real_args_still_do_not_attach(self, _report_env, monkeypatch):
        import os

        monkeypatch.setattr(
            mcp_server.jobrec, "derive_status", lambda rec, alive, **kw: jobrec.STATUS_RUNNING
        )
        jobrec.write_record(
            jobrec.JobRecord(
                run_id="reviewer-z-2",
                endpoint="reviewer",
                started_at=_utc_stamp(-10),
                timeout_s=1800,
                pid=os.getpid(),
                status=jobrec.STATUS_RUNNING,
                argv=["python", "-m", "booley.specialists.reviewer", "--slug", "a"],
            ),
            root=session_jobs_dir(),
        )
        cmd = ["python", "-m", "booley.specialists.reviewer", "--slug", "b"]
        assert mcp_server._find_attachable_job("reviewer", cmd) is None


class TestJobReportIdentity:
    """run_id-stamped reports are matched by identity, not time window."""

    def _rec(self, run_id="simulate-i-1", **kw):
        base = {
            "run_id": run_id,
            "endpoint": "sim",
            "started_at": _utc_stamp(-100),
            "timeout_s": 600,
            "status": jobrec.STATUS_RUNNING,
        }
        base.update(kw)
        return jobrec.JobRecord(**base)

    def test_matching_run_id_is_proof(self, _report_env):
        # Identity beats any time-window judgment — even a stamp that would
        # fail the legacy window check (no timestamp at all) is fresh.
        _seed_report(_report_env, "sim", {"flow": "sim", "run_id": "simulate-i-1"})
        report, fresh = mcp_server._job_report(self._rec())
        assert fresh is True
        assert report["run_id"] == "simulate-i-1"

    def test_mismatched_flat_copy_falls_back_to_numbered_dir(self, _report_env):
        # Concurrent same-endpoint run overwrote the flat copy; ours is still in
        # its numbered invocation dir and must be found there.
        import json as _json

        reports = _seed_report(
            _report_env, "sim", {"flow": "sim", "run_id": "simulate-OTHER", "passed": False}
        )
        ours = reports / "sim" / "2"
        ours.mkdir(parents=True)
        (ours / "report.json").write_text(
            _json.dumps({"flow": "sim", "run_id": "simulate-i-1", "passed": True}),
            encoding="utf-8",
        )
        report, fresh = mcp_server._job_report(self._rec())
        assert fresh is True
        assert report["run_id"] == "simulate-i-1"
        assert report["passed"] is True

    def test_mismatch_without_our_report_shows_nothing(self, _report_env):
        # Never dress this job's EXIT_CODE in another run's report.
        _seed_report(_report_env, "sim", {"flow": "sim", "run_id": "simulate-OTHER"})
        report, fresh = mcp_server._job_report(self._rec())
        assert report is None
        assert fresh is False

    def test_killed_matrix_falls_back_to_run_scoped_progress(self, _report_env):
        import json as _json

        reports = _seed_report(_report_env, "sim", {"flow": "sim", "run_id": "simulate-OTHER"})
        ours = reports / "sim" / "2"
        ours.mkdir(parents=True)
        (ours / "progress.json").write_text(
            _json.dumps(
                {
                    "flow": "sim",
                    "run_id": "simulate-i-1",
                    "phase": "running",
                    "complete": False,
                    "targets": ["a", "b"],
                    "completed_targets": ["a"],
                    "pending_targets": ["b"],
                }
            ),
            encoding="utf-8",
        )
        report, fresh = mcp_server._job_report(self._rec())
        assert fresh is True
        assert report["partial"] is True
        assert report["completed_targets"] == ["a"]

    def test_stale_legacy_flat_report_does_not_hide_current_progress(self, _report_env):
        import json as _json

        reports = _seed_report(
            _report_env, "sim", {"flow": "sim", "timestamp": _utc_stamp(-3600), "passed": True}
        )
        ours = reports / "sim" / "2"
        ours.mkdir(parents=True)
        (ours / "progress.json").write_text(
            _json.dumps(
                {
                    "flow": "sim",
                    "run_id": "simulate-i-1",
                    "phase": "running",
                    "complete": False,
                    "targets": ["a", "b"],
                    "completed_targets": ["a"],
                    "pending_targets": ["b"],
                }
            ),
            encoding="utf-8",
        )

        report, fresh = mcp_server._job_report(self._rec())

        assert fresh is True
        assert report["partial"] is True
        assert report["completed_targets"] == ["a"]

    def test_running_poll_exposes_nonterminal_checkpoint(self, _report_env, monkeypatch):
        import asyncio
        import json as _json

        rec = self._rec()
        jobrec.write_record(rec, root=session_jobs_dir())
        reports = Path(_report_env) / "flow-reports"
        ours = reports / "sim" / "2"
        ours.mkdir(parents=True)
        (ours / "progress.json").write_text(
            _json.dumps(
                {
                    "flow": "sim",
                    "run_id": rec.run_id,
                    "phase": "current",
                    "complete": False,
                    "targets": ["a", "b"],
                    "completed_targets": ["a"],
                    "pending_targets": ["b"],
                }
            ),
            encoding="utf-8",
        )
        jobs = _JobManager(_FakeLifetime())

        async def _still_running(_run_id, _timeout):
            return False

        monkeypatch.setattr(jobs, "wait", _still_running)
        out = asyncio.run(_dispatch_poll({"run_id": rec.run_id}, jobs))

        assert isinstance(out, tuple)
        assert "completed targets ['a']" in _text(out)
        assert "pending targets ['b']" in _text(out)
        assert "EXIT_CODE:" not in _text(out)
        assert out[1]["reports"][0]["partial"] is True

    def test_legacy_report_window_anchors_at_run_start(self, _report_env):
        # No run_id (legacy writer): the time window's upper bound anchors at
        # run_started_at, so a job that queued past its own budget still owns
        # the report it wrote after finally running.
        rec = self._rec(
            started_at=_utc_stamp(-4000),  # submitted 4000s ago, budget 600
            run_started_at=_utc_stamp(-300),  # but only ran for the last 300s
        )
        _seed_report(
            _report_env, "sim", {"flow": "sim", "timestamp": _utc_stamp(-10), "passed": True}
        )
        report, fresh = mcp_server._job_report(rec)
        assert fresh is True
        assert report["passed"] is True


class TestDiskLongPoll:
    def test_poll_from_disk_returns_result_mid_wait(self, _report_env, monkeypatch):
        # An adopted job (no in-memory task) finishing during the wait budget
        # must resolve to its result, not bounce RUNNING back instantly.
        import asyncio
        import os

        monkeypatch.setattr(job_lifecycle, "_DISK_POLL_TICK_SECONDS", 0.01)
        rec = jobrec.JobRecord(
            run_id="simulate-d-1",
            endpoint="sim",
            started_at=_utc_stamp(-10),
            timeout_s=600,
            pid=os.getpid(),
            status=jobrec.STATUS_RUNNING,
        )
        jobrec.write_record(rec, root=session_jobs_dir())
        statuses = iter([jobrec.STATUS_RUNNING, jobrec.STATUS_RUNNING, jobrec.STATUS_DONE])
        monkeypatch.setattr(
            mcp_server.jobrec, "derive_status", lambda r, alive, **kw: next(statuses)
        )
        jobs = _JobManager(_FakeLifetime())
        result = asyncio.run(
            mcp_server._poll_from_disk("simulate-d-1", jobs, wait_seconds=hang_guard_s())
        )
        text = _text(result)
        assert "still in progress" not in text
        assert "EXIT_CODE" in text
        assert result.is_error is True

    def test_poll_from_disk_zero_wait_answers_immediately(self, _report_env, monkeypatch):
        import asyncio
        import os

        rec = jobrec.JobRecord(
            run_id="simulate-d-2",
            endpoint="sim",
            started_at=_utc_stamp(-10),
            timeout_s=600,
            pid=os.getpid(),
            status=jobrec.STATUS_RUNNING,
        )
        jobrec.write_record(rec, root=session_jobs_dir())
        monkeypatch.setattr(
            mcp_server.jobrec, "derive_status", lambda r, alive, **kw: jobrec.STATUS_RUNNING
        )
        jobs = _JobManager(_FakeLifetime())
        result = asyncio.run(mcp_server._poll_from_disk("simulate-d-2", jobs, wait_seconds=0.0))
        text = _text(result)
        assert "still in progress" in text


class TestSubmitEnvStamp:
    def test_child_env_carries_run_id_and_slot_budget(self, _report_env, monkeypatch):
        # BOOLEY_RUN_ID → report identity; BOOLEY_SLOT_TIMEOUT_S → the
        # child's holder-deadline anchor. Both must reach the subprocess.
        import asyncio

        calls = mcp_runner_fake.install(monkeypatch)

        async def scenario():
            jobs = _JobManager(_FakeLifetime())
            run_id = jobs.submit("sim", ["c"], 60, context=_call_ctx())
            await jobs.wait(run_id, hang_guard_s())
            return run_id

        run_id = asyncio.run(scenario())
        (call,) = calls
        assert call.kwargs["env"]["BOOLEY_RUN_ID"] == run_id
        assert call.kwargs["env"]["BOOLEY_SLOT_TIMEOUT_S"] == "60"


def test_late_interactive_logging_and_job_completion_keep_the_selected_root(tmp_path, monkeypatch):
    """Server import precedes Interactive setup; asynchronous writes retain its root."""
    import asyncio

    # Track the variable even when initially absent: setup writes it directly.
    monkeypatch.setenv("BOOLEY_LOGS_DIR", "")
    monkeypatch.delenv("BOOLEY_RUNTIME_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".booley").mkdir()
    assert session_jobs_dir() is None
    mcp_server._maybe_configure_job_logs_dir()
    root = session_jobs_dir()
    assert root is not None

    async def run(cmd, **kwargs):
        # Another scoped invocation must not redirect this manager's completion record.
        monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / "other-runtime"))
        return 0, "done", "", False

    mcp_runner_fake.install(monkeypatch, run, pid=4242)

    async def scenario():
        manager = _JobManager(_FakeLifetime())
        run_id = manager.submit("sim", ["fake"], 60, context=_call_ctx())
        await manager._tasks[run_id]
        return run_id

    run_id = asyncio.run(scenario())
    assert jobrec.read_record(run_id, root).status == jobrec.STATUS_DONE
    assert not (tmp_path / "other-runtime" / "jobs").exists()
    monkeypatch.delenv("BOOLEY_RUNTIME_DIR")
    restarted = _JobManager(_FakeLifetime())
    assert "EXIT_CODE: 0" in _text(
        asyncio.run(mcp_server._dispatch_poll({"run_id": run_id}, restarted))
    )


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


def test_endpoint_child_relocates_initial_import_and_direct_run_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The endpoint interpreter is protected before a Custom Flow is imported."""
    import asyncio

    from booley.runtime.booley_dir import reset_cache

    module = _write_direct_custom_flow(tmp_path)
    for name in (
        "PYTHONPYCACHEPREFIX",
        "PYTHONDONTWRITEBYTECODE",
        "PYTEST_ADDOPTS",
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_TESTRUNUID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path))
    reset_cache()

    definition = {
        "module": "project_probe",
        "is_custom": True,
        "custom_path": str(module),
        "is_flow": True,
        "is_specialist": False,
    }
    command = mcp_server._endpoint_command("project_probe", {}, definition, {})
    command[0] = sys.executable
    environment = endpoint_process._endpoint_subprocess_env(_call_ctx())
    source_root = Path(mcp_server.__file__).resolve().parents[2]
    environment["PYTHONPATH"] = str(source_root)
    code, _stdout, stderr, timed_out = asyncio.run(
        mcp_server._run_subprocess(command, env=environment)
    )

    assert code == 0 and not timed_out, stderr
    assert Path((tmp_path / "direct-ran").read_text(encoding="utf-8")) == module
    runtime = tmp_path / ".runtime" / "python-artifacts"
    assert any((runtime / "bytecode").rglob("project_helper*.pyc"))
    assert not (tmp_path / "__pycache__").exists()


def test_endpoint_environment_without_project_uses_runtime_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime.booley_dir import reset_cache

    for name in ("BOOLEY_DIR", "BOOLEY_RUNTIME_DIR", "BOOLEY_LOGS_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    reset_cache()

    environment = endpoint_process._endpoint_subprocess_env(_call_ctx())

    assert environment["BOOLEY_RUNTIME_DIR"]
    assert Path(environment["PYTHONPYCACHEPREFIX"]).parts[-2:] == ("python-artifacts", "bytecode")


def test_mcp_simulation_dispatch_reaches_alias_normalization(
    flow_project, project_alias, monkeypatch
):
    import asyncio

    from booley.flows.sim.flow import SimulateFlow

    alias, data = project_alias
    monkeypatch.chdir(flow_project)
    results = []

    async def execute(_name, command, _timeout, _jobs, **_kwargs):
        argv = command[command.index("--work-dir") :]
        result = SimulateFlow().execute_cli(argv)
        results.append(result)
        return mcp_server._dispatch_result([], is_error=bool(result.exit_code))

    monkeypatch.setattr(mcp_server, "_dispatch_async_job", execute)
    asyncio.run(
        mcp_server._dispatch_booley_mcp_tool(
            "sim",
            {
                "work_dir": str(flow_project),
                "report_dir": str(alias / "reports"),
                "target": "sim",
                "test": ["first"],
            },
            {
                "module": "sim",
                "module_path": "booley.flows.sim",
                "is_flow": True,
                "memory_admitted": True,
            },
            {},
            MagicMock(),
        )
    )
    assert len(results) == 1
    assert results[0].exit_code == 0, results[0].outcome.report_text
    assert (data / "reports/sim/1/targets/sim/record/manifest.json").is_file()


def _seeded_report_files(reports: Path, endpoint: str) -> list[Path]:
    return [reports / f"{endpoint}.json", reports / endpoint / "1" / "report.json"]


def test_report_read_survives_transient_sharing_error(_report_env, monkeypatch):
    from tests.sharing_error_support import hold_opens

    reports = _seed_report(_report_env, "sim", {"flow": "sim", "passed": True})
    flat = reports / "sim.json"
    attempts = hold_opens(monkeypatch, {flat: 1})
    report = _latest_report("sim")
    assert report is not None
    assert report["flow"] == "sim"
    assert attempts[flat] == 2


def test_report_read_raises_lasting_sharing_error_as_job_record_error(_report_env, monkeypatch):
    from tests.sharing_error_support import hold_opens

    reports = _seed_report(_report_env, "sim", {"flow": "sim"})
    attempts = hold_opens(monkeypatch, dict.fromkeys(_seeded_report_files(reports, "sim"), 100))
    with pytest.raises(jobrec.JobRecordError, match="unreadable") as unreadable:
        _latest_report("sim")
    assert isinstance(unreadable.value.__cause__, PermissionError)
    assert sum(attempts.values()) > 1


def test_report_read_keeps_missing_and_posix_permission_error_as_unreadable(tmp_path, monkeypatch):
    import errno

    present = tmp_path / "report.json"
    present.write_text("{}", encoding="utf-8")
    assert job_results._read_report_json(tmp_path / "missing.json") is None
    monkeypatch.setattr(sys, "platform", "linux")

    def deny(path, *args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(Path, "open", deny)
    assert job_results._read_report_json(present) is None


def test_progress_lookup_raises_lasting_sharing_error_as_job_record_error(tmp_path, monkeypatch):
    from booley.flows import progress_lifecycle
    from tests.flows.test_progress_lifecycle import _write_progress
    from tests.sharing_error_support import flaky, no_retry_delay

    _write_progress(tmp_path / "sim" / "1" / "progress.json")
    no_retry_delay(monkeypatch)
    opener, _calls = flaky(progress_lifecycle.open_regular_nofollow, 100)
    monkeypatch.setattr(progress_lifecycle, "open_regular_nofollow", opener)
    with pytest.raises(jobrec.JobRecordError) as unreadable:
        job_results._progress_for_run_id("sim", "run-1", report_dirs=(tmp_path,))
    assert isinstance(unreadable.value.__cause__, PermissionError)


def test_held_report_of_another_run_does_not_hide_this_run(tmp_path, monkeypatch):
    from tests.sharing_error_support import hold_opens

    mine = tmp_path / "sim" / "1" / "report.json"
    held = tmp_path / "sim" / "2" / "report.json"
    for path, run_id in ((mine, "mine"), (held, "other")):
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
    os.utime(held, (mine.stat().st_atime + 10, mine.stat().st_mtime + 10))  # scanned first
    hold_opens(monkeypatch, {held: 100})
    report = job_results._report_for_run_id("sim", "mine", report_dirs=(tmp_path,))
    assert report == {"run_id": "mine"}
    with pytest.raises(jobrec.JobRecordError):
        job_results._report_for_run_id("sim", "absent", report_dirs=(tmp_path,))


def test_report_fetch_tool_returns_error_on_lasting_sharing_error(_report_env, monkeypatch):
    from tests.sharing_error_support import hold_opens

    reports = _seed_report(_report_env, "sim", {"flow": "sim"})
    hold_opens(monkeypatch, dict.fromkeys(_seeded_report_files(reports, "sim"), 100))
    out = _dispatch_report({"endpoint": "sim"})
    assert isinstance(out, mcp_server.McpDispatchResult)
    assert out.is_error
    assert "unreadable" in out.value[0].text


def test_inline_result_keeps_verdict_and_notes_unreadable_report(_report_env, monkeypatch):
    import asyncio

    from tests.sharing_error_support import hold_opens

    reports = _seed_report(_report_env, "sim", {"flow": "sim", "report_text": "RESULT: PASS"})
    hold_opens(monkeypatch, dict.fromkeys(_seeded_report_files(reports, "sim"), 100))
    monkeypatch.setattr(
        mcp_server, "_run_inline_endpoint", AsyncMock(return_value=(0, "done", "", False))
    )
    definition = {"module": "lint", "is_flow": True, "default_timeout": 60}
    result = asyncio.run(
        mcp_server._dispatch_booley_mcp_tool("lint", {}, definition, {}, MagicMock())
    )
    text = _text(result)
    assert "EXIT_CODE: 0" in text
    assert "done" in text
    assert "Report unavailable:" in text


def test_running_handoff_notes_unreadable_progress(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from booley.mcp.job_lifecycle import JobPoll

    submission = SimpleNamespace(poll=JobPoll("run-1", "running", True), attached=False)
    jobs = SimpleNamespace(submit_and_wait=AsyncMock(return_value=submission))

    def unreadable(_run_id):
        raise jobrec.JobRecordError("Job progress for run-1 unreadable: held")

    monkeypatch.setattr(mcp_server, "_running_progress", unreadable)
    result = asyncio.run(
        _dispatch_async_job("sim", [], 60, jobs, context=_call_ctx())  # type: ignore[arg-type]
    )
    blocks = result[0] if isinstance(result, tuple) else result
    assert not isinstance(result, tuple)
    assert "run-1" in blocks[0].text
    assert "Progress unavailable: Job progress for run-1 unreadable: held" in blocks[0].text


def _handoff_text(monkeypatch, phase):
    import asyncio
    from types import SimpleNamespace

    from booley.mcp.job_lifecycle import JobPoll

    submission = SimpleNamespace(poll=JobPoll("run-1", "running", True), attached=False)
    jobs = SimpleNamespace(submit_and_wait=AsyncMock(return_value=submission))
    monkeypatch.setattr(mcp_server, "_job_phase", lambda _run_id: phase)
    monkeypatch.setattr(mcp_server, "_running_progress", lambda _run_id: None)
    result = asyncio.run(
        _dispatch_async_job("sim", [], 60, jobs, context=_call_ctx())  # type: ignore[arg-type]
    )
    assert not isinstance(result, tuple)
    return result[0].text


def test_queued_handoff_says_queued_not_started(monkeypatch):
    phase = "QUEUED (position 2): waits in queue order behind run-3 (synth, a); needs 807 MiB"
    text = _handoff_text(monkeypatch, phase)
    assert text.startswith(f"{phase}: 'sim' is queued and has not started yet (run_id=run-1).")
    assert "the run has not started" in text
    assert "call 'booley_poll' with no run_id" in text
    assert "running in the background" not in text
    assert "slot" not in text


def test_requeued_handoff_says_the_retry_has_not_started(monkeypatch):
    phase = "QUEUED (position 1): waits to run alone (requeued after out-of-memory)"
    text = _handoff_text(monkeypatch, phase)
    assert "is queued and has not started yet (run_id=run-1)" in text
    assert "the retry has not started" in text
    assert "the run has not started" not in text


def test_running_handoff_text_is_unchanged(monkeypatch):
    text = _handoff_text(monkeypatch, "RUNNING")
    assert text == (
        "RUNNING: 'sim' is taking longer than the inline wait and is now running in the "
        "background (run_id=run-1). This is NOT the result \u2014 the run has not finished. "
        "With several Jobs running, call 'booley_poll' with no run_id to get whichever of "
        "your Jobs finishes first; pass run_id=run-1 only to wait for this Job alone. Keep "
        "polling until you have its EXIT_CODE. Pass/fail criteria are recorded only when "
        "the run actually completes, so do not conclude the step until then."
    )


def test_attached_untracked_poll_with_held_progress_is_an_error_result(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from booley.mcp.job_lifecycle import JobPoll

    submission = SimpleNamespace(poll=JobPoll("run-1", "running", False), attached=True)
    jobs = SimpleNamespace(submit_and_wait=AsyncMock(return_value=submission))

    def unreadable(_run_id):
        raise jobrec.JobRecordError("Job progress for run-1 unreadable: held")

    monkeypatch.setattr(mcp_server, "_running_progress", unreadable)
    result = asyncio.run(
        _dispatch_async_job("sim", [], 60, jobs, context=_call_ctx())  # type: ignore[arg-type]
    )
    assert isinstance(result, mcp_server.McpDispatchResult) and result.is_error
    assert "run-1" in result.value[0].text


def test_server_supervisor_writes_job_log(tmp_path):
    """The production wrapper forwards ``log_path`` so every MCP Job tees its output."""
    import asyncio

    log = tmp_path / "run-1" / "job.log"
    cmd = [sys.executable, "-c", "print('to-agent')"]
    exit_code, stdout, _stderr, timed_out = asyncio.run(
        mcp_server._run_subprocess(cmd, timeout=hang_guard_s(), log_path=log)
    )
    assert (exit_code, stdout.splitlines(), timed_out) == (0, ["to-agent"], False)
    assert log.read_text(encoding="utf-8").splitlines() == ["to-agent"]


@pytest.mark.asyncio
async def test_flow_tool_call_refuses_retired_jobs_keys(tmp_path, monkeypatch):
    """A Flow call refuses while booley.toml sets a retired [jobs] key; the key's line is named."""
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    (booley_dir / "booley.toml").write_bytes(b"[jobs]\nmax_heavy = 2\n")
    monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    monkeypatch.setattr(
        mcp_server, "_dispatch_booley_mcp_tool", AsyncMock(side_effect=AssertionError("ran"))
    )

    result = await mcp_server._dispatch_application_tool(
        "sim",
        {},
        {"name": "sim", "is_flow": True},
        jobs=_JobManager(_FakeLifetime()),
        status_mcp_tool_names=[],
        mcp_tool_call_counts={},
    )

    assert result.is_error
    text = result.value[0].text
    assert "max_heavy (line 2: memory admission replaced it)" in text
    assert "booley-heal" in text


@pytest.mark.asyncio
async def test_flow_tool_call_refuses_a_goals_section(tmp_path, monkeypatch):
    """A Flow call refuses while booley.toml has a [goals] section; its line and fix are named."""
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    (booley_dir / "booley.toml").write_bytes(
        b'[project]\nname = "unit"\n\n[goals]\nquiet_after = 60\n'
    )
    monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    monkeypatch.setattr(
        mcp_server, "_dispatch_booley_mcp_tool", AsyncMock(side_effect=AssertionError("ran"))
    )

    result = await mcp_server._dispatch_application_tool(
        "sim",
        {},
        {"name": "sim", "is_flow": True},
        jobs=_JobManager(_FakeLifetime()),
        status_mcp_tool_names=[],
        mcp_tool_call_counts={},
    )

    assert result.is_error
    text = result.value[0].text
    assert "[goals] section (line 4)" in text
    assert "delete the [goals] tables (lines 4-5)" in text
    assert "booley-heal" in text
