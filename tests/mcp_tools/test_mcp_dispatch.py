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
from unittest.mock import AsyncMock

import pytest
from mcp import MCPError
from mcp.types import INVALID_PARAMS, CallToolResult

from booley.flows import progress_lifecycle
from booley.mcp import (
    _bootstrap,
    _job_dispatch,
    catalog,
    catalog_worker,
    endpoint_process,
    job_lifecycle,
    job_ownership,
    job_results,
)
from booley.mcp.base import McpTool
from booley.mcp.flow_adapter import flow_schema
from booley.mcp.job_lifecycle import JobPoll
from booley.mcp.registry import discover_mcp_tools
from booley.mcp.report_encoding import ReportEncoder
from booley.mcp.wait_chain import CHAIN_GAP_SECONDS
from booley.runtime.session_paths import session_jobs_dir
from tests import mcp_runner_fake
from tests.booley_checkouts_support import isolate_git, main_project, snapshot
from tests.flows.sim.test_verilator_build_reuse_record import flow_project
from tests.flows.test_progress_lifecycle import _write_progress
from tests.host_platform_fake import use_sys_platform
from tests.sharing_error_support import flaky, hold_opens, no_retry_delay
from tests.time_budget import hang_guard_s, scaled

__all__ = ["flow_project"]

# Poll window the blocked fake job must not beat (the poll answers RUNNING / queued).
_SHORT_POLL_S = scaled(0.05)

# mcp_server.py lives at src/ root, outside the endpoints package
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

pytest.importorskip("mcp", reason="mcp package not installed")

from booley.mcp import server as mcp_server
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
_STRUCTURED_LIMIT = 64 * 1024  # structuredContent and report text cap, in bytes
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
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path, definitions=[_INLINE_TOOL])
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
        pytest.param("main/.booley/common/worktrees/s1", None, id="relative-linked-worktree"),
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
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path, definitions=[_INLINE_TOOL])
    arguments = {"work_dir": work_dir.format(root=tmp_path)}

    run = mcp_runner_fake.call(app, "probe", arguments)
    fetch = mcp_runner_fake.call(app, "booley_report", arguments)

    assert run.is_error is fetch.is_error is (refusal is not None)
    if refusal is None:
        assert len(calls) == 1
    else:
        assert refusal in run.content[0].text and refusal in fetch.content[0].text
        assert calls == []


@pytest.mark.parametrize("name", ["asic_synthesize", "fpga_impl", "simulate"])
def test_retired_flow_name_is_an_unknown_tool(monkeypatch, tmp_path, name):
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path)
    with pytest.raises(MCPError) as raised:
        mcp_runner_fake.call(app, name, {"unexpected": 1})
    assert raised.value.error.code == INVALID_PARAMS
    assert re.fullmatch(
        rf"Unknown MCP tool: {name}\. Available tools: (?=.*\bsim\b)(?=.*\bsynth\b)(?=.*\bfpga\b).*",
        str(raised.value),
    )


def test_flow_timeout_error_is_refused_before_spawn(monkeypatch, tmp_path):
    """A budget the planner rejects is an MCP error result, not a protocol error (#734)."""
    calls = mcp_runner_fake.install(monkeypatch)
    tool = {**_INLINE_TOOL, "default_timeout": "soon"}  # the planner raises ValueError
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path, definitions=[tool])

    payload = mcp_runner_fake.call(app, "probe", {})

    assert payload.is_error
    assert payload.content[0].text.startswith("ERROR: invalid Flow timeout:")
    assert calls == []


def test_inline_flow_publishes_a_running_job_record(monkeypatch, tmp_path):
    started, gate = asyncio.Event(), asyncio.Event()
    mcp_runner_fake.install(monkeypatch, pid=os.getpid(), started=started, gate=gate)
    flow = {**_INLINE_TOOL, "is_flow": True}
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path, definitions=[flow])

    async def scenario():
        task = asyncio.create_task(app("probe", {}, None, None))
        await asyncio.wait_for(started.wait(), hang_guard_s())
        active = jobrec.list_records(session_jobs_dir())
        gate.set()
        await task
        return active, jobrec.list_records(session_jobs_dir())

    active, remaining = asyncio.run(scenario())
    assert [(rec.endpoint, rec.status) for rec in active] == [("probe", jobrec.STATUS_RUNNING)]
    assert remaining == []


_SIM_CARD = "```text\nflow: sim\ntarget: lite\npassed: False\nrun_id: sim-1\n```\n--- report ---\nRESULT: FAIL"
_SIM_REPORT = {"flow": "sim", "target": "lite", "passed": False, "run_id": "sim-1"}
_SIM_REPORT["report_text"] = "RESULT: FAIL"
_RECORD = {"observations": [1], "metrics": {"cycles": 1}}
_PASSING_SIM = {
    **_SIM_REPORT,
    "passed": True,
    "detail": {
        "pre_sim_runs": [{"output": "ok"}],
        "pre_sim_lines": ["ok"],
        "pre_sim_total": 1,
        "records": {"lite": {"grade": "pass", **_RECORD}, "heavy": {"grade": "fail", **_RECORD}},
    },
}
_TRIMMED = (
    '\ndetail: {"pre_sim_total": 1, "records": {"lite": {"grade": "pass"}, '
    '"heavy": {"grade": "fail", "observations": [1]}}}'
)


def _other_report(kind: str, name: str) -> dict:
    return {kind: name, "passed": True, "run_id": "r-1", "detail": {"n": 1}, "report_text": "OK"}


def _other_card(kind: str, name: str) -> str:
    return f"```text\n{kind}: {name}\npassed: True\nrun_id: r-1\n```\n--- report ---\nOK"


@pytest.mark.parametrize(
    ("seeded", "arguments", "card", "read", "detail"),
    [
        pytest.param(
            {}, {"endpoint": "sim"}, _SIM_CARD, "flow-reports/sim.json", "", id="endpoint"
        ),
        pytest.param(
            {},
            {"endpoint": "   "},
            _SIM_CARD,
            "flow-reports/sim/1/report.json",
            "",
            id="blank-is-latest",
        ),
        pytest.param(
            {},
            {"endpoint": "lint"},
            "```text\nflow: lint\n```",
            "flow-reports/lint.json",
            "",
            id="report-without-text",
        ),
        pytest.param(
            {"flow-reports/sim.json": _PASSING_SIM},
            {"endpoint": "sim"},
            _SIM_CARD.replace("False", "True"),
            "flow-reports/sim.json",
            _TRIMMED,
            id="passing-sim",
        ),
        pytest.param(
            {"mcp-tool-reports/reviewer.json": _other_report("mcp_tool", "reviewer")},
            {"endpoint": "reviewer"},
            _other_card("mcp_tool", "reviewer"),
            "mcp-tool-reports/reviewer.json",
            '\ndetail: {"n": 1}',
            id="specialist",
        ),
        pytest.param(
            {"flow-reports/drc_check.json": _other_report("flow", "drc_check")},
            {"endpoint": "drc_check"},
            _other_card("flow", "drc_check"),
            "flow-reports/drc_check.json",
            '\ndetail: {"n": 1}',
            id="project-endpoint",
        ),
        pytest.param(
            {},
            {"endpoint": "fpga"},
            "No completed run report found for endpoint 'fpga'. Reports on disk: lint, sim.",
            None,
            "",
            id="other-endpoint",
        ),
        pytest.param(
            None,
            {},
            "No completed run report found. No endpoint reports have been written in this run yet.",
            None,
            "",
            id="no-reports",
        ),
    ],
)
def test_report_tool_fetches_the_latest_report(
    monkeypatch, tmp_path, seeded, arguments, card, read, detail
):
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path)
    runtime = tmp_path / "runtime"
    if seeded is not None:
        lint = _seed_report(runtime, "lint", {"flow": "lint"})
        os.utime(lint / "lint" / "1" / "report.json", (0, 0))  # older than the sim report
        _seed_report(runtime, "sim", _SIM_REPORT)
        for name, report in seeded.items():
            (runtime / name).parent.mkdir(exist_ok=True)
            (runtime / name).write_bytes(json.dumps(report).encode("utf-8"))

    payload = mcp_runner_fake.call(app, "booley_report", arguments)

    assert payload.structured_content is None
    if read is not None:
        card = f"{card}\nreport file: {runtime / read}{detail}"
    assert payload.content[0].text == card


_BIG_TARGETS = ("a", "b", "records", "artifacts")
_SIM_BIG = {
    "flow": "sim",
    "report_text": "RESULT: FAIL",
    "detail": {
        "records": {
            name: {"observations": "x" * 30_000, "artifacts": {"simulation": f"{name}.json"}}
            for name in _BIG_TARGETS
        }
    },
}
_MANY_ARTIFACTS = {
    "flow": "fpga",
    "target": [f"target_{index:04}" for index in range(1200)],
    "artifacts": {f"path_{index:04}": "p" * 40 for index in range(2000)},
    "report_text": "y" * 70_000 + "RESULT: FAIL",
}
_TEXT_ONLY = {"flow": "lint", "report_text": "\u03bb" * 35_000 + "RESULT: FAIL"}
_CUT = "... (only the end of report_text is shown; all of it is in the report file below)\n"
_LEFT_OUT = "detail left out to stay within 64 KB; the full report is in the report file above"


@pytest.mark.parametrize(
    ("report", "present", "absent"),
    [
        pytest.param(
            _SIM_BIG,
            ["--- report ---\nRESULT: FAIL\n", _LEFT_OUT]
            + [f'"{name}": {{"simulation": "{name}.json"}}' for name in _BIG_TARGETS],
            ["\ndetail: ", _CUT],
            id="sim-detail",
        ),
        pytest.param(
            _MANY_ARTIFACTS,
            [_CUT, "yRESULT: FAIL\n", "path_0000", "omitted_artifact_entries: "],
            [_LEFT_OUT],
            id="many-artifacts",
        ),
        pytest.param(_TEXT_ONLY, [_CUT, "\u03bbRESULT: FAIL\n"], [_LEFT_OUT], id="text-only"),
    ],
)
def test_oversized_report_text_stays_within_the_limit(
    monkeypatch, tmp_path, report, present, absent
):
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path)
    reports = _seed_report(tmp_path / "runtime", "sim", {**report, "run_id": "big-1"})
    stored = (reports / "sim.json").read_bytes()

    text = _text(mcp_runner_fake.call(app, "booley_report", {"endpoint": "sim"}))

    assert len(text.encode("utf-8")) <= _STRUCTURED_LIMIT
    assert text.startswith(f"```text\nflow: {report['flow']}\n")
    assert "run_id: big-1\n```" in text
    assert f"report file: {reports / 'sim.json'}" in text
    assert [part for part in present if part not in text] == []
    assert [part for part in absent if part in text] == []
    assert (reports / "sim.json").read_bytes() == stored


def test_report_text_keeps_detail_up_to_the_limit():
    def render(size: int) -> str:
        report = {"detail": {"n": 1}, "report_text": "x" * size}
        return ReportEncoder.fetched_report(report, Path("report.json"))

    fits = _STRUCTURED_LIMIT - len(render(1)) + 1

    assert len(render(fits)) == _STRUCTURED_LIMIT
    assert "\ndetail: " in render(fits)
    assert "\ndetail: " not in render(fits + 1)


def test_report_tool_is_hidden_outside_the_allowlist(monkeypatch):
    monkeypatch.delenv("BOOLEY_MCP_DEVELOPER_AGENT", raising=False)
    monkeypatch.setenv("BOOLEY_MCP_TOOLS", "sim")
    assert catalog.report_visible(catalog.Exposure.from_mapping(os.environ)) is False


@pytest.mark.parametrize(
    ("tool", "arguments", "exit_code", "fresh", "kind"),
    [
        pytest.param("sim", {"target": "x"}, 0, True, "flow", id="fresh-flow-report-named"),
        pytest.param("sim", {"target": "x"}, 0, False, "flow", id="stale-report-not-named"),
        pytest.param("reviewer", {}, 1, True, "mcp_tool", id="specialist-exit-1"),
        pytest.param("reviewer", {}, 2, False, "mcp_tool", id="specialist-exit-2"),
        pytest.param("reviewer", {}, 0, True, "flow", id="name-reused-by-a-flow"),
        pytest.param("sim", {"target": "x"}, 0, True, "mcp_tool", id="name-reused-by-another"),
    ],
)
def test_job_result_attaches_only_its_own_report(
    monkeypatch, tmp_path, tool, arguments, exit_code, fresh, kind
):
    """A report predating the Job must not vouch for it; a nonzero exit is an MCP error (#734)."""

    async def child(cmd, *, env, **_kwargs):
        stamp = {"run_id": env["BOOLEY_RUN_ID"]} if fresh else {"timestamp": _utc_stamp(-3600)}
        _seed_report(tmp_path / "runtime", tool, {kind: tool, "passed": True, **stamp})
        return (exit_code, "CHILD OUT", "", False)

    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    mcp_runner_fake.install(monkeypatch, child, pid=_FAKE_CHILD_PID)
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path)

    payload = mcp_runner_fake.call(app, tool, arguments)

    assert payload.is_error is (exit_code != 0)
    assert payload.content[0].text.startswith(f"EXIT_CODE: {exit_code}")
    assert "CHILD OUT" in payload.content[0].text
    structured = payload.structured_content
    assert (structured is not None and structured["passed"]) is (fresh and kind == "mcp_tool")
    named = f"report: {tmp_path / 'runtime' / 'flow-reports' / tool / '1' / 'report.json'}"
    assert (named in payload.content[0].text.splitlines()) is (fresh and kind == "flow")


@pytest.mark.parametrize(
    "report_fields",
    [
        pytest.param({}, id="inline-endpoint"),
        pytest.param({"detail": {"blob": _BIG}}, id="oversized-report"),
    ],
)
def test_structured_view_carries_card_and_unread_notice(monkeypatch, tmp_path, report_fields):
    """A client that shows only ``structuredContent`` still sees the card and the notice."""

    async def child(cmd, *, env, **_kwargs):
        stamp = env.get("BOOLEY_RUN_ID", "inline-run")
        report = {"mcp_tool": "probe", "run_id": stamp, **report_fields}
        _seed_report(tmp_path / "runtime", "probe", report)
        return (0, "CHILD OUT", "", False)

    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "runtime" / "jobs" / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    mcp_runner_fake.install(monkeypatch, child)
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path, definitions=[_INLINE_TOOL])
    owner = job_ownership.caller_for(job_ownership.server_identity(), None).owner
    _write_job(
        "earlier-job",
        endpoint="lint",
        status=jobrec.STATUS_DONE,
        exit_code=0,
        ended_at=_utc_stamp(-5),
        owner=owner,
    )

    payload = mcp_runner_fake.call(app, "probe", {})

    structured = payload.structured_content
    assert structured is not None
    assert structured["text"] == [block.text for block in payload.content]
    view = mcp_runner_fake.model_view(payload)
    for marker in ("EXIT_CODE: 0", "CHILD OUT", "UNREAD JOB RESULT: earlier-job"):
        assert marker in view
    if report_fields:
        assert structured["truncated"] is True
        assert structured["run_id"] == "inline-run"


_COVERAGE_HEADLINE = (
    "sim_custom: simulation PASS · coverage collection COMPLETE · "
    "evaluation FAIL (branch: observed 1/2 points; displayed 50%; minimum 80%)"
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


_VERDICT = {"flow": "sim", "target": "default", "passed": False, "exit_code": 1, "run_id": "run-1"}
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
            {"artifacts": _LOG},
            id="implementation",
        ),
        pytest.param(
            {
                "detail": {
                    "artifacts": {"board": _LOG},
                    "implementation": {
                        "schema_version": 1,
                        "targets": ["board"],
                        "results": {
                            "board": {
                                "artifacts": {
                                    "report": "reports/fpga/1/targets/board.json",
                                    **_LOG,
                                }
                            }
                        },
                    },
                }
            },
            {"artifacts": {"board": {"report": "reports/fpga/1/targets/board.json", **_LOG}}},
            id="aggregate-implementation",
        ),
        pytest.param({"detail": "not-a-dict", "artifacts": ["log"]}, {}, id="malformed"),
    ],
)
def test_oversized_report_keeps_the_verdict_and_artifact_pointers(fields, rescued):
    """Truncation hits the big, noisy runs: the pointers are the agent's way to the log."""
    report = {**_VERDICT, **fields, "report_text": _BIG}
    before = json.dumps(report, sort_keys=True)

    payload = ReportEncoder().structured_report(report)

    assert payload == {"reports": [], "truncated": True, **_VERDICT, **rescued}
    assert json.dumps(report, sort_keys=True) == before


def test_artifact_omission_metadata_is_itself_bounded():
    artifacts = {f"artifact-{index:04d}-{'x' * 100}": {"log": "run.log"} for index in range(2_000)}

    payload = ReportEncoder().structured_report({"artifacts": artifacts, "report_text": _BIG})

    assert len(json.dumps(payload).encode("utf-8")) <= _STRUCTURED_LIMIT
    omitted = payload["omitted_artifact_entries"]
    assert omitted["count"] > 0
    assert len(omitted["sample"]) <= 10


def test_final_budget_guard_keeps_only_the_verdict():
    # A field the fallback always copies (flow) stays over budget after every reduction.
    report = {
        "flow": "f" * (70 * 1_024),
        "run_id": "run-1",
        "passed": False,
        "artifacts": {"log": "run.log"},
    }

    payload = ReportEncoder().structured_report(report)

    assert payload == {"reports": [], "truncated": True, "run_id": "run-1", "passed": False}


class _FakeLifetime:
    """Minimal stand-in tracking the busy counter the JobManager holds."""

    def __init__(self) -> None:
        self.inflight = 0

    def mark_mcp_endpoint_start(self) -> None:
        self.inflight += 1

    def mark_mcp_endpoint_end(self) -> None:
        self.inflight -= 1


def _text(result: CallToolResult) -> str:
    """First text block of an MCP tool call's result."""
    return result.content[0].text


def _run_id_from(text: str) -> str:
    """Extract the run_id a detach/attach handoff message carries.

    ``_JobManager.active_run_id`` is gone (no in-server admission
    slot), so tests recover the id the way an agent does — from the message.
    """
    match = re.search(r"run_id=([A-Za-z0-9_-]+)", text)
    assert match is not None, f"no run_id in message: {text!r}"
    return match.group(1)


@pytest.fixture()
def app(monkeypatch, tmp_path) -> _bootstrap.ToolInvoker:
    """The MCP dispatcher over a Job slot store; a memory-admitted call detaches at once."""
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "runtime" / "jobs" / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", "0")
    return mcp_runner_fake.dispatcher(monkeypatch, tmp_path)


def _write_job(run_id: str, *, started_s: float = -10.0, **fields) -> None:
    """Persist a ``sim`` Job record the dispatcher reads from disk, as after a restart."""
    defaults = {"endpoint": "sim", "timeout_s": 600, "status": jobrec.STATUS_RUNNING}
    record = jobrec.JobRecord(run_id=run_id, started_at=_utc_stamp(started_s), **defaults)
    for name, value in fields.items():
        setattr(record, name, value)
    jobrec.write_record(record, root=session_jobs_dir())


def _poll(app: _bootstrap.ToolInvoker, run_id: str, wait_seconds: int = 0):
    return app("booley_poll", {"run_id": run_id, "wait_seconds": wait_seconds}, None, None)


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
    # The wait that calls made back to back share; the submit below detaches at once.
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    release = asyncio.Event()

    async def child(_cmd, **_kwargs):
        await release.wait()
        # A legacy report: only its timestamp, inside the Job's lifetime, ties it to this run.
        report = {"flow": "synth", "summary": "OURS", "timestamp": _utc_stamp()}
        _seed_report(tmp_path / "runtime", "synth", report)
        return (0, "SYNTH DONE", "", False)

    mcp_runner_fake.install(monkeypatch, child, pid=_FAKE_CHILD_PID)

    async def scenario():
        handoff = _text(await app("synth", {"target": "lite", "wait_seconds": 0}, None, None))
        run_id = _run_id_from(handoff)
        asyncio.get_running_loop().call_later(scaled(0.2), release.set)
        polled = await app("booley_poll", {"run_id": run_id, **wait}, None, None)
        release.set()
        await _poll(app, run_id, hang_guard_s())  # the Job finishes before the loop closes
        return handoff, polled

    handoff, polled = asyncio.run(scenario())
    assert handoff.startswith("RUNNING: 'synth' is taking longer than the inline wait")
    assert _text(polled).startswith(answer)
    if answer != "RUNNING":
        assert "SYNTH DONE" in _text(polled)
        assert "summary: OURS" in _text(polled)  # the report is judged to be this run's
        assert polled.structured_content is None


_COVERAGE_EDIT_WARNING = (
    "Editing this Target's `.core`, RTL or testbench sources before its coverage build "
    "has compiled invalidates the run; to be safe, wait until the simulation is running, "
    "or, if you cannot tell, until the Job finishes."
)


def _assert_handoff_context(calls, expected_work_dir, expected_root):
    for text, args in calls:
        lines = text.splitlines()
        assert expected_work_dir in lines and expected_root in lines
        if "target" in args:
            assert f"Target: {args['target']}" in lines
        else:
            assert "Target:" not in text


def _with_checkpoint(tmp_path, first_args, again_args):
    """Write the coverage checkpoint a ``resume_from`` case names and point both calls at it."""
    if "resume_from" not in first_args:
        return first_args, again_args
    checkpoint = tmp_path / first_args["resume_from"]
    checkpoint.write_text(
        json.dumps({"checkpoint": {"workload": {"coverage": True}}}), encoding="utf-8"
    )
    args = {"resume_from": str(checkpoint)}
    return args, args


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
        pytest.param(
            "sim",
            {"target": "a", "coverage": True},
            {"target": "a", "coverage": True},
            True,
            False,
            False,
            id="coverage",
        ),
        pytest.param(
            "sim",
            {"resume_from": "simulation.json"},
            {"resume_from": "simulation.json"},
            True,
            False,
            False,
            id="coverage-resume",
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
    first_args, again_args = _with_checkpoint(tmp_path, first_args, again_args)
    started, release = asyncio.Event(), asyncio.Event()
    calls = mcp_runner_fake.install(monkeypatch, started=started, gate=release)
    polled: list[str] = []

    async def scenario():
        if concurrent_first:
            first_task = asyncio.create_task(app(tool, first_args, None, None))
            await asyncio.wait_for(started.wait(), hang_guard_s())
            again_payload = await asyncio.wait_for(
                app(tool, again_args, None, None), hang_guard_s()
            )
            release.set()
            first_payload = await asyncio.wait_for(first_task, hang_guard_s())
            return first_payload, again_payload
        first_payload = await asyncio.wait_for(app(tool, first_args, None, None), hang_guard_s())
        again_payload = await asyncio.wait_for(app(tool, again_args, None, None), hang_guard_s())
        polled.append(_text(await _poll(app, _run_id_from(_text(first_payload)))))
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
    _assert_handoff_context(
        ((first, first_args), (again, again_args)), expected_work_dir, expected_root
    )
    warned = "coverage" in first_args or "resume_from" in first_args
    assert [_COVERAGE_EDIT_WARNING in text for text in (first, again, *polled)] == [warned] * 3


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
    if slot != "waiter":
        assert "was force-killed" not in text
        assert "up to 0s grace before force-kill" in text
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
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path, definitions=definitions)
    gate = asyncio.Event()
    calls = mcp_runner_fake.install(monkeypatch, (0, "DONE", "", False), gate=gate)

    async def detach_zero():
        payload = await asyncio.wait_for(
            app(name, {**base_args, "wait_seconds": 0}, None, None), hang_guard_s()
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
        task = asyncio.create_task(app("sim", args, None, None))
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
            app("sim", {"target": "a", "wait_seconds": _SHORT_POLL_S}, None, None), hang_guard_s()
        )
        short_gate.set()
        await _poll(app, _run_id_from(_text(payload)), hang_guard_s())
        return payload

    assert _text(asyncio.run(detach_short())).startswith("RUNNING:")


def test_wait_seconds_validation_and_clamping(monkeypatch, tmp_path):
    """Schema rejects out-of-range/non-numeric wait_seconds; clamping helper bounds direct calls."""
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "runtime" / "jobs" / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    calls = mcp_runner_fake.install(monkeypatch, (0, "OK", "", False))
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path)

    for bad in (-1, 271, True, "5"):
        res = mcp_runner_fake.call(app, "sim", {"target": "a", "wait_seconds": bad})
        assert res.is_error
    assert calls == []

    ok = mcp_runner_fake.call(app, "sim", {"target": "a", "wait_seconds": 270})
    assert not ok.is_error and "EXIT_CODE: 0" in _text(ok)

    nan_ok = mcp_runner_fake.call(app, "sim", {"target": "a", "wait_seconds": float("nan")})
    assert not nan_ok.is_error and "EXIT_CODE: 0" in _text(nan_ok)

    from booley.mcp import _job_dispatch

    # private: Draft202012Validator rejects <0/>270 before dispatch reaches the helper.
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", "42")
    assert _job_dispatch.requested_inline_wait_seconds({"wait_seconds": -5}) == 0.0
    assert _job_dispatch.requested_inline_wait_seconds({"wait_seconds": 300}) == 270.0
    assert _job_dispatch.requested_inline_wait_seconds({"wait_seconds": 12.5}) == 12.5
    for fallback in (True, float("nan"), None):
        assert _job_dispatch.requested_inline_wait_seconds({"wait_seconds": fallback}) == 42.0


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


@pytest.mark.parametrize("kind", ["lint", "custom_flow"])
def test_queued_call_hands_back_run_id_and_poll_follows_the_job(monkeypatch, tmp_path, kind):
    """A Job memory admission can queue hands back a run_id at once."""
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "runtime" / "jobs" / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(_SHORT_POLL_S))
    definitions = None if kind == "lint" else [_custom_flow_definition(tmp_path)]
    name = "lint" if definitions is None else definitions[0]["name"]
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path, definitions=definitions)
    release = asyncio.Event()
    answer = (0, "CHILD DONE", "", False)
    calls = mcp_runner_fake.install(monkeypatch, answer, pid=os.getpid(), gate=release)
    store = job_slots.SlotStore(job_slots.slots_dir())
    waiter = store.submit(job_slots.CLASS_MEMORY, pid=os.getpid(), argv=[], memory=_RUN_ALONE)
    queued = "QUEUED (position 1): waits to run alone"

    async def scenario():
        # Inline dispatch would block on the gate, so bound the call.
        call = app(name, {"target": "a"}, None, None)
        run_id = _run_id_from(handoff := _text(await asyncio.wait_for(call, hang_guard_s())))
        first = _text(await _poll(app, run_id))
        assert store.refresh(waiter).state == job_slots.HOLDING
        second = _text(await _poll(app, run_id))
        release.set()
        await asyncio.sleep(CHAIN_GAP_SECONDS + 0.2)  # a pause ends the chain
        monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
        return run_id, handoff, first, second, _text(await _poll(app, run_id, hang_guard_s()))

    run_id, handoff, first, second, done = asyncio.run(scenario())

    assert handoff.startswith(queued)
    assert f"is queued and has not started yet (run_id={run_id})" in handoff
    assert "the run has not started" in handoff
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
    assert second.startswith("RUNNING") and f": job {run_id} " in second
    assert "EXIT_CODE: 0" in done and "CHILD DONE" in done
    (call,) = calls
    # The child needs both: report identity and its slot holder deadline.
    assert call.kwargs["env"]["BOOLEY_RUN_ID"] == run_id
    assert call.kwargs["env"]["BOOLEY_SLOT_TIMEOUT_S"] == str(call.kwargs["timeout"])


_FINISHED = {"status": "done", "exit_code": 0}

_NARRATE = """
import sys
from types import SimpleNamespace
from booley.flows import endpoint_admission, endpoint_cli
endpoint = SimpleNamespace(name=sys.argv[1], owns_cli_logging=sys.argv[1] != "project_probe")
endpoint_cli.configure_cli_logging(endpoint)
for position in (3, 2, 1):
    endpoint_admission._narrate_line(endpoint, f"queued (position {position}): needs 4 GB")
"""

# A memory-admitted Project Custom Flow, as the catalog defines it.
_PROJECT_FLOW = {**_INLINE_TOOL, "name": "project_probe", "is_flow": True, "memory_admitted": True}


@functools.cache
def _queue_stderr(flow: str) -> str:
    """The stderr of a queued Flow process, with its real CLI logging."""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
    return subprocess.run(
        [sys.executable, "-c", _NARRATE, flow],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=hang_guard_s(),
    ).stderr


def _synth_detail() -> dict:
    results = {
        target: {
            "artifacts": {
                "live_dirs": {"build": f"b/{target}", "timing": f"live/{target}"},
                "timing": f"n/{target}/timing",
                "baseline_timing": f"n/{target}/baseline_timing",
            }
        }
        for target in ("lite", "big")
    }
    return {"implementation": {"results": results}}


@pytest.mark.parametrize("exit_code", [0, 1, 2])
@pytest.mark.parametrize("entry", ["direct", "booley_poll"])
@pytest.mark.parametrize("flow", ["sim", "lint", "synth", "fpga", "mutation", "project_probe"])
def test_finished_flow_result_is_text_naming_its_files(
    monkeypatch, tmp_path, flow, entry, exit_code
):
    """A finished Flow result is text: one queue line, and the files even when output is cut."""
    stored = tmp_path / "runtime" / "flow-reports" / flow / "1" / "report.json"
    written: list[bytes] = []

    async def child(_cmd, *, env, **_kwargs):
        report = {"flow": flow, "run_id": env["BOOLEY_RUN_ID"]}
        if flow == "synth":
            report["detail"] = _synth_detail()
        _write_report_files(stored.parents[2], {f"{flow}/1/report.json": report})
        written.append(stored.read_bytes())
        # An errored run says enough afterwards for the cut to pass the queue lines.
        later = "diagnostic\n" * 500 if exit_code == 2 else ""
        return (exit_code, "x" * 13_000, _queue_stderr(flow) + later, False)

    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "runtime" / "jobs" / "slots"))
    wait = hang_guard_s() if entry == "direct" else 0
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(wait))
    release = asyncio.Event()
    mcp_runner_fake.install(monkeypatch, child, pid=_FAKE_CHILD_PID, gate=release)
    definitions = [_PROJECT_FLOW] if flow == "project_probe" else None
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path, definitions=definitions)
    arguments = {} if flow == "project_probe" else {"target": "x"}

    async def scenario():
        if entry == "direct":
            release.set()
            return await app(flow, arguments, None, None)
        run_id = _run_id_from(_text(await app(flow, arguments, None, None)))
        release.set()
        return await _poll(app, run_id, hang_guard_s())

    payload = asyncio.run(scenario())

    text = _text(payload)
    lines = text.splitlines()
    assert payload.structured_content is None
    assert text.startswith(f"EXIT_CODE: {exit_code}") and "truncated" in text
    assert text.count(str(stored.resolve())) == 1
    assert f"report: {stored.resolve()}" in lines
    assert text.count("queued (position") == 1 and "queued (position 1)" in text
    assert stored.read_bytes() == written[0]
    if flow == "synth":
        for target in ("lite", "big"):
            assert f"{target}: build folder: b/{target}" in lines
            assert f"{target}: timing folder: n/{target}/timing" in lines
            assert f"{target}: baseline timing folder: n/{target}/baseline_timing" in lines
        assert "live/" not in text


def test_flow_without_a_report_still_shows_one_queue_line(monkeypatch, tmp_path):
    async def child(_cmd, **_kwargs):
        return (2, "", _queue_stderr("synth"), False)

    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "runtime" / "jobs" / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    mcp_runner_fake.install(monkeypatch, child, pid=_FAKE_CHILD_PID)
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path)

    text = _text(asyncio.run(app("synth", {"target": "x"}, None, None)))

    assert text.count("queued (position") == 1 and "--- files ---" not in text


@pytest.mark.parametrize(
    ("report", "row"),
    [
        pytest.param(
            {"flow": "sim", "detail": {"standalone": {"log": "b/sweep/run.log"}}},
            "standalone sweep log: b/sweep/run.log",
            id="standalone-sweep",
        ),
        pytest.param(
            {"flow": "lint", "detail": {"artifacts": {"report": "r/lint_report.json"}}},
            "lint report: r/lint_report.json",
            id="failed-lint",
        ),
        pytest.param(
            {
                "flow": "sim",
                "detail": {"a": {"run_logs": {"listed": [{"test_run": "t", "log": "r.log"}]}}},
            },
            "a: log of t: r.log",
            id="sim-checkpoint",
        ),
        pytest.param(
            {
                "flow": "mutation",
                "detail": {
                    "artifacts": {"baseline_build_log": "b.log", "dirs": {"mutant_logs": "m"}}
                },
            },
            "baseline build log: b.log",
            id="mutation-before-the-sweep",
        ),
    ],
)
def test_files_section_names_a_path_the_card_left_out(report, row):
    from booley.mcp import flow_result_text

    assert flow_result_text.name_files("CARD", report, None).splitlines()[-1] == row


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
    """On server start, ghost 'running' records become terminal."""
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


_OTHER = {"flow": "sim", "run_id": "sim-other", "summary": "OTHER"}
_OURS = {"flow": "sim", "run_id": "sim-i", "summary": "OURS"}
_CHECKPOINT = {
    "summary": "CHECKPOINT",
    "flow": "sim",
    "run_id": "sim-i",
    "phase": "current",
    "complete": False,
    "targets": ["a", "b"],
    "completed_targets": ["a"],
    "pending_targets": ["b"],
}


@pytest.mark.parametrize(
    ("record", "files", "shown", "named"),
    [
        # Identity beats the time window: this report has no timestamp at all.
        pytest.param(_FINISHED, {"sim.json": _OURS}, "OURS", None, id="identity"),
        # A concurrent run overwrote the flat copy; ours is in its numbered directory.
        pytest.param(
            _FINISHED,
            {"sim.json": _OTHER, "sim/2/report.json": _OURS},
            "OURS",
            "report: sim/2/report.json",
            id="numbered",
        ),
        pytest.param(_FINISHED, {"sim.json": _OTHER}, None, None, id="other-run-only"),
        pytest.param(
            _FINISHED,
            {"sim.json": _OTHER, "sim/2/progress.json": _CHECKPOINT},
            "CHECKPOINT",
            "progress: sim/2/progress.json",
            id="killed-matrix",
        ),
        pytest.param(
            _FINISHED,
            {
                "sim.json": {"flow": "sim", "summary": "STALE", "timestamp": -3600},
                "sim/2/progress.json": _CHECKPOINT,
            },
            "CHECKPOINT",
            "progress: sim/2/progress.json",
            id="stale-legacy-report",
        ),
        # Queued past its budget: the window anchors at the run start, not the submit.
        pytest.param(
            {**_FINISHED, "started_s": -4000, "run_started_s": -300},
            {"sim.json": {"flow": "sim", "summary": "LEGACY", "timestamp": -10}},
            "LEGACY",
            None,
            id="legacy-window",
        ),
        pytest.param(
            {"pid": os.getpid()},
            {"sim/2/progress.json": _CHECKPOINT},
            None,
            None,
            id="running-checkpoint",
        ),
    ],
)
def test_poll_shows_only_this_runs_report_or_checkpoint(
    app, tmp_path, record, files, shown, named
):
    """Reports are matched to a Job by run_id, with a time window for legacy writers."""
    fields = dict(record)
    if "run_started_s" in fields:
        fields["run_started_at"] = _utc_stamp(fields.pop("run_started_s"))
    if "pid" in fields:
        fields["work_dir"] = str(tmp_path / "wt")
    _write_job("sim-i", **fields)
    _write_report_files(tmp_path / "runtime" / "flow-reports", files)

    payload = mcp_runner_fake.call(app, "booley_poll", {"run_id": "sim-i", "wait_seconds": 0})

    text = _text(payload)
    assert payload.structured_content is None
    if "pid" in record:
        lines = text.splitlines()
        assert "completed targets ['a']; pending targets ['b']" in text
        assert "Progress:" not in text  # the checkpoint counts no Test Runs
        assert "EXIT_CODE:" not in text
        assert f"work_dir: {tmp_path / 'wt'}" in lines
        assert f"report_root: {tmp_path / 'runtime' / 'flow-reports'}" in lines
    if shown is None:
        assert "summary:" not in text
        return
    assert f"summary: {shown}" in text
    if named is not None:
        label, relative = named.split(" ")
        assert f"{label} {tmp_path / 'runtime' / 'flow-reports' / relative}" in text.splitlines()


def test_handoff_context_uses_explicit_report_root_and_linked_worktree(monkeypatch, tmp_path):
    """Handoff context respects explicit report roots, Flow args, and linked worktrees with no Git."""
    isolate_git(tmp_path, monkeypatch)
    wt = snapshot(main_project(tmp_path))
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "runtime" / "jobs" / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path)

    # No git binary on PATH during submit/poll: proves zero Git subprocess calls.
    monkeypatch.setenv("PATH", "")
    gate = asyncio.Event()
    mcp_runner_fake.install(monkeypatch, (0, "WT DONE", "", False), gate=gate)
    explicit_dir = tmp_path / "custom-reports"
    rec_root = tmp_path / "rec-root"

    async def scenario():
        handoff = await asyncio.wait_for(
            app("sim", {"work_dir": str(wt), "target": "a,b", "wait_seconds": 0}, None, None),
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
                    app(
                        "lint",
                        {
                            "work_dir": str(wt),
                            "scope": "booley.specialists.foo",
                            "wait_seconds": 0,
                        },
                        None,
                        None,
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
    assert polled_payload.structured_content is None
    assert f"report_root: {explicit_dir}" in rep_text.splitlines()
    assert f"report_root: {rec_root / 'flow-reports'}" in lint_text.splitlines()


def test_unpersisted_queued_job_keeps_queued_phase_and_context(monkeypatch, tmp_path):
    """Unpersisted queued Jobs keep QUEUED phase, work_dir, Target, and runtime report_root."""
    slots_root, unpersisted_rt = tmp_path / "slots", tmp_path / "unpersisted-rt"
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(slots_root))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path)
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
                app("sim", {"target": "a", "wait_seconds": 0}, None, None), hang_guard_s()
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
    tool_app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path, definitions=[mem_tool])
    gate = asyncio.Event()
    mcp_runner_fake.install(monkeypatch, (0, "TOOL DONE", "", False), gate=gate)

    async def scenario():
        handoff = _text(
            await asyncio.wait_for(
                tool_app("mem_tool", {"wait_seconds": 0}, None, None), hang_guard_s()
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
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path)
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
    restarted = mcp_runner_fake.dispatcher(monkeypatch, tmp_path)
    monkeypatch.delenv("BOOLEY_RUNTIME_DIR")
    monkeypatch.setenv("BOOLEY_LOGS_DIR", logs)
    polled = mcp_runner_fake.call(restarted, "booley_poll", {"run_id": record.run_id})
    assert "EXIT_CODE: 0" in _text(polled)
    from booley.mcp import _job_dispatch

    # private: every application call passes its caller; direct `dispatch_poll`
    # covers the caller-less fallback branch.
    jobs = _job_dispatch.JobManager(_FakeLifetime())
    callerless = asyncio.run(_job_dispatch.dispatch_poll({"run_id": record.run_id}, jobs))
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
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path, definitions=[definition])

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
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path, definitions=[_INLINE_TOOL])
    for name in ("BOOLEY_RUNTIME_DIR", "BOOLEY_LOGS_DIR"):
        monkeypatch.delenv(name)
    if project:
        monkeypatch.setenv("BOOLEY_DIR", str(tmp_path))

    mcp_runner_fake.call(app, "probe", {})

    environment = calls[0].kwargs["env"]
    runtime = Path(environment["BOOLEY_RUNTIME_DIR"])
    prefix = Path(environment["PYTHONPYCACHEPREFIX"])
    assert prefix.parts[-2:] == ("python-artifacts", "bytecode")
    if project:
        assert runtime.resolve() == (tmp_path / "build").resolve()
        assert (tmp_path / "build" / ".gitignore").read_bytes() == b"*\n"
        assert prefix.resolve().is_relative_to(runtime.resolve())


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

    assert "summary: OURS" in _text(found)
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
        handoff = await app("sim", {"target": "a"}, None, None)
        release.set()
        await _poll(app, _run_id_from(_text(handoff)), hang_guard_s())
        return handoff

    handoff = asyncio.run(scenario())

    assert not handoff.is_error
    run_id = _run_id_from(_text(handoff))
    assert f"Progress unavailable: Job progress for {run_id} unreadable" in _text(handoff)


def test_inline_result_keeps_verdict_and_notes_unreadable_report(monkeypatch, tmp_path):
    mcp_runner_fake.install(monkeypatch, (0, "done", "", False))
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path, definitions=[_INLINE_TOOL])
    reports = _seed_report(tmp_path / "runtime", "probe", {"flow": "probe"})
    files = [reports / "probe.json", reports / "probe" / "1" / "report.json"]
    hold_opens(monkeypatch, dict.fromkeys(files, 100))

    text = _text(mcp_runner_fake.call(app, "probe", {}))

    assert "EXIT_CODE: 0" in text and "done" in text
    assert "Report unavailable:" in text


def test_attached_untracked_poll_notes_held_progress(monkeypatch):
    # An untracked attach needs a live child of an earlier server whose process argv
    # matches the Job's command, which no test child can have: stub the Job manager.
    submission = SimpleNamespace(poll=JobPoll("run-1", "running", False), attached=True)
    jobs = SimpleNamespace(submit_and_wait=AsyncMock(return_value=submission))

    def unreadable(_run_id):
        raise jobrec.JobRecordError("Job progress for run-1 unreadable: held")

    from booley.mcp import _job_dispatch

    # private: the poll card reads progress through this one function.
    monkeypatch.setattr(_job_dispatch, "running_progress", unreadable)
    # private: no public call reaches an untracked attach (see above).
    result = asyncio.run(
        _job_dispatch.dispatch_async_job("sim", [], 60, jobs, context=_call_ctx())  # type: ignore[arg-type]
    )
    assert isinstance(result, CallToolResult) and not result.is_error
    assert "Progress unavailable: Job progress for run-1 unreadable" in result.content[0].text


@pytest.mark.parametrize("logged", [True, False], ids=["log", "no-log"])
def test_server_supervisor_writes_job_log(tmp_path, logged):
    """The production wrapper forwards ``log_path`` so every MCP Job tees its output."""
    log = tmp_path / "run-1" / "job.log" if logged else None
    cmd = [sys.executable, "-c", "print('to-agent')"]
    from booley.mcp import _subprocess_runner

    # private: the shared endpoint-child fake replaces this wrapper, so only a direct
    # call shows that it forwards ``log_path``.
    exit_code, stdout, _stderr, timed_out = asyncio.run(
        _subprocess_runner.run_subprocess(cmd, timeout=hang_guard_s(), log_path=log)
    )
    assert (exit_code, stdout.splitlines(), timed_out) == (0, ["to-agent"], False)
    if log is None:
        assert list(tmp_path.iterdir()) == []
    else:
        assert log.read_text(encoding="utf-8").splitlines() == ["to-agent"]


def _coverage_checkpoint(path: Path, content: bytes) -> Path:
    path.write_bytes(content)
    return path


@pytest.mark.parametrize(
    ("argv", "warned"),
    [
        pytest.param(["flow", "sim", "--cov"], True, id="cli-alias"),
        pytest.param(["flow", "sim", "--", "--coverage"], False, id="after-separator"),
        pytest.param(["flow", "sim", "--resume-from={covered}"], True, id="resume-equals"),
        pytest.param(["flow", "sim", "--resume-from", "{plain}"], False, id="resume-plain"),
        pytest.param(["flow", "sim", "--resume-from", "{missing}"], False, id="resume-missing"),
        pytest.param(["flow", "sim", "--resume-from", "{broken}"], False, id="resume-broken"),
        pytest.param(["flow", "sim", "--resume-from", "{huge}"], False, id="resume-oversized"),
    ],
)
def test_running_text_warns_only_for_coverage_jobs(tmp_path, argv, warned):
    covered = b'{"checkpoint": {"workload": {"coverage": true}}}'
    checkpoints = {
        "covered": _coverage_checkpoint(tmp_path / "covered.json", covered),
        "plain": _coverage_checkpoint(tmp_path / "plain.json", covered.replace(b"true", b"false")),
        "missing": tmp_path / "missing.json",
        "broken": _coverage_checkpoint(tmp_path / "broken.json", b"{"),
        "huge": _coverage_checkpoint(tmp_path / "huge.json", covered + b" " * (1024 * 1024)),
    }
    record = jobrec.JobRecord(
        run_id=f"sim-warning-{tmp_path.name}",
        endpoint="sim",
        started_at="2026-01-01T00:00:00Z",
        timeout_s=60,
        argv=[item.format(**checkpoints) for item in argv],
    )

    text = _job_dispatch.format_job_running("sim", record.run_id, record=record)

    assert (_COVERAGE_EDIT_WARNING in text) is warned


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        pytest.param(
            "reviewer",
            {"spec": "a.md", "spec_text": "b"},
            "spec_text",
            id="reviewer-spec-and-spec-text",
        ),
        pytest.param(
            "mutation", {"target": "a", "count": "many"}, "count", id="mutation-count-word"
        ),
        pytest.param(
            "sim",
            {"target": "a", "no_waivers": True},
            "no_waivers requires coverage",
            id="sim-no-waivers-without-coverage",
        ),
    ],
)
def test_model_invalid_builtin_call_is_refused_before_any_process(
    app, monkeypatch, tool, arguments, message
):
    calls = mcp_runner_fake.install(monkeypatch)

    payload = asyncio.run(app(tool, arguments, None, None))

    assert payload.is_error
    assert _text(payload).startswith("Invalid tool arguments")
    assert message in _text(payload)
    assert calls == []
    assert jobrec.list_records(root=session_jobs_dir()) == []


# The literal command forms are the durable record format a server upgrade must match.
_LEGACY_SIM = ["python", "-m", "booley.flows.sim.flow", "--target", "a"]


@pytest.mark.parametrize(
    ("recorded", "arguments"),
    [
        pytest.param(_LEGACY_SIM, {"target": "a"}, id="legacy-argv"),
        pytest.param(
            _LEGACY_SIM, {"target": "a", "dry_run": False}, id="legacy-argv-explicit-default"
        ),
        pytest.param(
            ["python", "-m", "booley.mcp.builtin_call", "sim", "--mcp-input", '{"target":"a"}'],
            {"target": "a"},
            id="builtin-call",
        ),
    ],
)
def test_call_attaches_to_a_live_job_of_either_command_form(app, monkeypatch, recorded, arguments):
    calls = mcp_runner_fake.install(monkeypatch)
    # No /proc entry owns this PID, so the record's argv cannot be contradicted
    # and the Job reads as live.
    for module in (job_results, _job_dispatch):
        alive = lambda pid: pid == _FAKE_CHILD_PID  # noqa: E731 — keeps the patch on one line
        monkeypatch.setattr(module, "is_pid_alive", alive)  # boundary: process table
    _write_job("live-job", argv=recorded, pid=_FAKE_CHILD_PID)

    text = _text(asyncio.run(app("sim", arguments, None, None)))

    assert calls == []
    assert [record.run_id for record in jobrec.list_records(session_jobs_dir())] == ["live-job"]
    assert text.startswith("RUNNING")
    assert "live-job" in text
