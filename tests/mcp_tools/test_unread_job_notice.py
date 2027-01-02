"""Every Booley MCP tool response lists the caller's finished-but-unread Jobs (#2539).

The tests drive the real application through the SDK adapter, the final step every
stdio and HTTP response takes, with Job records written in the container jobs root.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

try:
    from mcp.types import CallToolRequestParams, CallToolResult, TextContent
except ImportError:
    pytest.skip("mcp package not installed", allow_module_level=True)

from booley.core.timefmt import utc_now_rfc3339
from booley.mcp import _bootstrap, _job_dispatch, server
from booley.mcp.job_lifecycle import JobLifecycle
from booley.runtime import job_records as jobrec
from booley.runtime.session_paths import session_jobs_dir
from tests import mcp_runner_fake
from tests.flows.implementation_blocks_support import implementation_report, target_run
from tests.flows.mutation.report_blocks_support import mutation_report
from tests.flows.sim.report_blocks_support import (
    coverage_report,
    coverage_target,
    simulation_record,
)

SERVER = "mcp-stdio:developer:pid:test:1:1"
NESTED_SERVER = "mcp-stdio:nested:pid:test:2:2"
ME = f"{SERVER}|codex:t1"
OTHER_TAB = f"{SERVER}|codex:t2"
NOTICE = "UNREAD JOB RESULT:"
EARLIER = "2026-01-01T00:00:00Z"


def _context() -> Any:
    """The SDK context of one call: no transport request, so ``_meta`` names the thread."""
    session = SimpleNamespace(client_params=None, client_capabilities=None)
    return SimpleNamespace(session=session, protocol_version="2026-07-28", request=None)


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    for name in ("BOOLEY_NESTED_AGENT", "BOOLEY_MCP_TOOLS", "BOOLEY_MCP_DEVELOPER_AGENT"):
        monkeypatch.delenv(name, raising=False)
    project = tmp_path / ".booley"
    project.mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(project))
    monkeypatch.setenv("BOOLEY_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "jobs" / "slots"))
    monkeypatch.setattr(_job_dispatch, "is_pid_alive", lambda _pid: True)


def _application(identity: str = SERVER):
    # Private seams: no public constructor builds the dispatcher with a chosen server
    # identity without serving it.
    _tools, call_tool = _bootstrap.build_mcp_dispatch(
        [], [], server._McpLifetime(None, None), server_identity=identity
    )
    return call_tool


async def _call(
    call_tool, name: str, arguments: dict[str, Any] | None = None, thread: str | None = "t1"
) -> CallToolResult:
    """One tool call through the SDK adapter, as thread *thread* (None: no context)."""
    params = CallToolRequestParams(
        name=name, arguments=arguments or {}, _meta={"threadId": thread} if thread else None
    )
    # Private seam: the SDK adapter resolves the thread and invokes the dispatcher.
    return await server._call_tool(call_tool, params, _context() if thread else None)


def _texts(result: CallToolResult) -> list[str]:
    return [block.text for block in result.content if isinstance(block, TextContent)]


def _notice_lines(result: CallToolResult) -> list[str]:
    return [
        line for text in _texts(result) for line in text.splitlines() if line.startswith(NOTICE)
    ]


def _write(run_id: str, *, owner: str | None = ME, **fields: Any) -> str:
    """Persist one finished Job record in the container jobs root."""
    defaults: dict[str, Any] = {
        "endpoint": "sim",
        "started_at": utc_now_rfc3339(),
        "timeout_s": 60,
        "pid": 4242,
        "status": jobrec.STATUS_DONE,
        "exit_code": 0,
        "ended_at": EARLIER,
    }
    jobrec.write_record(
        jobrec.JobRecord(run_id=run_id, owner=owner, **{**defaults, **fields}),
        root=session_jobs_dir(),
    )
    return run_id


def _read(run_id: str) -> jobrec.JobRecord:
    rec = jobrec.read_record(run_id, session_jobs_dir())
    assert rec is not None
    return rec


def _report(
    run_id: str | None, report: dict[str, Any], index: int = 1, endpoint: str = "sim"
) -> None:
    """Write a Flow report; stamped with *run_id* it is fresh for exactly that Job."""
    directory = session_jobs_dir().parent / "flow-reports" / endpoint / str(index)
    directory.mkdir(parents=True)
    stamp = {} if run_id is None else {"run_id": run_id}
    (directory / "report.json").write_bytes(json.dumps({**stamp, **report}).encode())


@pytest.mark.asyncio
async def test_notice_lists_only_own_jobs():
    _write("mine-job")
    _write("other-tab-job", owner=OTHER_TAB)
    _write("nested-job", owner=NESTED_SERVER)
    _write("unowned-job", owner=None)

    result = await _call(_application(), "booley_targets")

    shown = {line.split(" · ")[0].removeprefix(NOTICE).strip() for line in _notice_lines(result)}
    assert shown == {"mine-job"}


@pytest.mark.asyncio
async def test_nested_specialist_server_sees_only_its_own_jobs():
    _write("developer-job")
    _write("nested-job", owner=NESTED_SERVER)

    developer = await _call(_application(), "booley_targets")
    nested = await _call(_application(NESTED_SERVER), "booley_targets", thread=None)

    assert [line.split(" · ")[0] for line in _notice_lines(developer)] == [
        f"{NOTICE} developer-job"
    ]
    assert [line.split(" · ")[0] for line in _notice_lines(nested)] == [f"{NOTICE} nested-job"]


# (tool, arguments, whether the response is an error or None when either is fine)
RESPONSE_KINDS: list[tuple[str, dict[str, Any], bool | None]] = [
    ("booley_targets", {}, None),
    ("booley_cancel", {"run_id": "no-such-run"}, None),
    ("booley_poll", {"run_id": "foreign-running", "wait_seconds": 0}, None),
    ("booley_poll", {"wait_seconds": "x"}, True),
]


@pytest.mark.asyncio
async def test_notice_on_every_response_kind(monkeypatch):
    monkeypatch.setenv("BOOLEY_MCP_DEVELOPER_AGENT", "1")
    _write(
        "foreign-running",
        owner=OTHER_TAB,
        status=jobrec.STATUS_RUNNING,
        ended_at=None,
        exit_code=None,
    )
    application = _application()
    baselines = [
        await _call(application, name, arguments) for name, arguments, _ in RESPONSE_KINDS
    ]
    assert all(_notice_lines(baseline) == [] for baseline in baselines)
    _write("mine-job")

    for (name, arguments, is_error), baseline in zip(RESPONSE_KINDS, baselines, strict=True):
        result = await _call(application, name, arguments)

        assert _texts(result)[-1].startswith(f"{NOTICE} mine-job"), name
        assert len(result.content) == len(baseline.content) + 1, name
        assert result.is_error == baseline.is_error, name
        if is_error is not None:
            assert result.is_error is is_error
        assert result.structured_content == baseline.structured_content, name


@pytest.mark.asyncio
async def test_notice_is_bounded():
    for index in range(1, 13):
        _write(f"job-{index:02d}", ended_at=f"2026-01-01T00:{index:02d}:00Z")

    result = await _call(_application(), "booley_targets")

    lines = _texts(result)[-1].splitlines()
    assert [line.split(" · ")[0] for line in lines[:10]] == [
        f"{NOTICE} job-{index:02d}" for index in range(1, 11)
    ]
    assert len(lines) == 11
    assert lines[10].startswith("… and 2 more finished Jobs you have not read")
    assert "'booley_poll' with no run_id" in lines[10]
    assert "job-11" not in "\n".join(lines)


@pytest.mark.asyncio
async def test_notice_line_facts():
    _write(
        "pass-job",
        argv=[
            "python",
            "-m",
            "booley.mcp.builtin_call",
            "sim",
            "--mcp-input",
            '{"target":"tb_top"}',
        ],
    )
    _report("pass-job", {"flow": "sim", "detail": {"targets": 1, "targets_passed": 1}})
    _write(
        "fail-job",
        status=jobrec.STATUS_FAILED,
        exit_code=1,
        ended_at="2026-01-01T00:01:00Z",
        argv=["python", "-m", "booley.flows.sim.flow", "--target", "tb_old"],
    )
    _report(
        "fail-job",
        {
            "flow": "sim",
            **coverage_report(
                {"tb_old": coverage_target("fail", {"line": (40.0, 80.0)})},
                {"tb_old": simulation_record("fail", failed=True)},
            ),
        },
        3,
    )
    _write(
        "cancel-job",
        status=jobrec.STATUS_CANCELLED,
        exit_code=None,
        ended_at="2026-01-01T00:02:00Z",
    )
    # An unstamped, undated report cannot vouch for the run, so no metric is taken from it.
    _write("stale-job", ended_at="2026-01-01T00:03:00Z")
    _report(None, {"flow": "sim", "detail": {"targets": 3, "targets_passed": 3}}, 2)
    # Killed by a signal: no verdict word exists for the code, so the status is shown.
    _write(
        "killed-job", status=jobrec.STATUS_FAILED, exit_code=-9, ended_at="2026-01-01T00:04:00Z"
    )
    _write("measure-job", endpoint="measure", argv=[], ended_at="2026-01-01T00:05:00Z")
    # A lint Job takes its headline from the blocks its report stores.
    _write(
        "lint-job",
        endpoint="lint",
        ended_at="2026-01-01T00:06:00Z",
        argv=["python", "-m", "booley.flows.lint.flow", "--target", "lint_top"],
    )
    _report(
        "lint-job",
        {
            "flow": "lint",
            "detail": {"total_warnings": 3},
            "report_blocks": {
                "headline": "Lint: 3 warnings · verilator",
                "highlights": [{"label": "Warnings", "value": "3", "tone": "warn"}],
                "sections": [
                    {"title": "Lint Findings", "blocks": [{"text": "none", "tone": None}]}
                ],
            },
        },
        endpoint="lint",
    )
    # An ASIC Synthesis Job does too, from the blocks its Flow builds from the Target results.
    _write(
        "synth-job",
        endpoint="synth",
        ended_at="2026-01-01T00:07:00Z",
        argv=["python", "-m", "booley.flows.synth.flow", "--target", "core"],
    )
    _report(
        "synth-job",
        {
            "flow": "synth",
            **implementation_report(
                "synth", {"core": target_run({"area_kge": 4.5}, warning_reasons=("slack",))}
            ),
        },
        endpoint="synth",
    )
    # A Specialist Job takes its headline from its blocks too.
    from booley.specialists.report_blocks import reviewer_report_blocks

    review_detail = {
        "review_outcome": "no_findings",
        "gate_passed": True,
        "CRITICAL": 0,
        "MAJOR": 0,
        "MINOR": 0,
        "issues": 0,
        "observation_count": 0,
        "contract": {"category": "rtl", "focus": "", "scope": [], "mode": "done"},
        "issue_list": [],
    }
    _write("review-job", endpoint="reviewer", ended_at="2026-01-01T00:08:00Z", argv=[])
    _report(
        "review-job",
        {
            "mcp_tool": "reviewer",
            "detail": review_detail,
            "report_blocks": reviewer_report_blocks(review_detail).as_json(),
        },
        endpoint="reviewer",
    )
    # A Mutation Job that stopped in a phase takes its headline from the blocks too.
    _write(
        "mutation-job",
        endpoint="mutation",
        status=jobrec.STATUS_FAILED,
        exit_code=2,
        ended_at="2026-01-01T00:10:00Z",
        argv=["python", "-m", "booley.flows.mutation.flow", "--target", "mut_top"],
    )
    _report(
        "mutation-job",
        {
            "flow": "mutation",
            **mutation_report(
                {"failed": True, "phase": "baseline_elaboration", "reason": "pristine source"}
            ),
        },
        endpoint="mutation",
    )
    measure_result = session_jobs_dir() / "measure-job" / "result.json"
    measure_result.parent.mkdir(parents=True, exist_ok=True)
    measure_result.write_bytes(
        json.dumps(
            {
                "run_id": "measure-job",
                "endpoint": "measure",
                "exit_code": 0,
                "summary": "5 of 5 enforced met\nRun measure-job: measured\nMarkdown: .booley/r.md\nJSON: .booley/r.json",
            }
        ).encode()
    )

    lines = _notice_lines(await _call(_application(), "booley_targets"))

    assert lines == [
        f"{NOTICE} pass-job · sim · Target tb_top · PASSED"
        " · call 'booley_poll' with run_id=pass-job for the full result.",
        f"{NOTICE} fail-job · sim · Target tb_old · FAILED · Coverage: 0/1 Targets met"
        " · call 'booley_poll' with run_id=fail-job for the full result.",
        f"{NOTICE} cancel-job · sim · Target default · CANCELLED"
        " · call 'booley_poll' with run_id=cancel-job for the full result.",
        f"{NOTICE} stale-job · sim · Target default · PASSED"
        " · call 'booley_poll' with run_id=stale-job for the full result.",
        f"{NOTICE} killed-job · sim · Target default · FAILED"
        " · call 'booley_poll' with run_id=killed-job for the full result.",
        f"{NOTICE} measure-job · measure · Target default · PASSED · 5 of 5 enforced met · measured"
        " · call 'booley_poll' with run_id=measure-job for the full result.",
        f"{NOTICE} lint-job · lint · Target lint_top · PASSED with warnings"
        " · Lint: 3 warnings · verilator"
        " · call 'booley_poll' with run_id=lint-job for the full result.",
        f"{NOTICE} synth-job · synth · Target core · PASSED with warnings"
        " · Synthesis: 1 Target · grade warn"
        " · call 'booley_poll' with run_id=synth-job for the full result.",
        f"{NOTICE} review-job · reviewer · Target default · no_findings · Review: no_findings"
        " · call 'booley_poll' with run_id=review-job for the full result.",
        f"{NOTICE} mutation-job · mutation · Target mut_top · ERROR"
        " · Mutation: stopped in phase baseline_elaboration"
        " · call 'booley_poll' with run_id=mutation-job for the full result.",
    ]


@pytest.mark.asyncio
async def test_poll_by_run_id_clears_notice():
    _write("mine-job")
    application = _application()
    assert len(_notice_lines(await _call(application, "booley_targets"))) == 1

    polled = await _call(application, "booley_poll", {"run_id": "mine-job"})
    later = await _call(application, "booley_targets")

    assert "EXIT_CODE: 0" in "\n".join(_texts(polled))
    assert _notice_lines(polled) == []
    assert _notice_lines(later) == []
    assert _read("mine-job").read_at is not None


@pytest.mark.asyncio
async def test_argument_free_poll_lists_others_once():
    _write("first-job", ended_at="2026-01-01T00:01:00Z")
    _write("second-job", ended_at="2026-01-01T00:02:00Z")

    result = await _call(_application(), "booley_poll")

    text = "\n".join(_texts(result))
    assert "Result of job first-job" in text
    assert "Also finished, not yet read" not in text
    assert [line.split(" · ")[0] for line in _notice_lines(result)] == [f"{NOTICE} second-job"]


@pytest.mark.parametrize(
    ("tool", "arguments", "markers", "endpoint", "structured"),
    [
        pytest.param(
            "booley_poll",
            {"run_id": "done-job"},
            ["EXIT_CODE: 0"],
            "reviewer",
            True,
            id="poll-run-id",
        ),
        pytest.param(
            "booley_poll",
            {},
            ["EXIT_CODE: 0", "Result of job done-job:", "Still running:", "live-job"],
            "reviewer",
            True,
            id="poll-no-run-id",
        ),
        pytest.param(
            "booley_poll", {"run_id": "done-job"}, ["EXIT_CODE: 0"], "sim", False, id="poll-flow"
        ),
        pytest.param(
            "booley_report", {"endpoint": "sim"}, ["flow: sim"], "sim", False, id="report"
        ),
    ],
)
@pytest.mark.asyncio
async def test_structured_view_carries_every_text_block(
    monkeypatch, tool, arguments, markers, endpoint, structured
):
    """A client that shows only ``structuredContent`` still sees the card and the notice."""
    monkeypatch.setenv("BOOLEY_MCP_DEVELOPER_AGENT", "1")
    _write("done-job", endpoint=endpoint)
    kind = "flow" if endpoint == "sim" else "mcp_tool"
    _report("done-job", {kind: endpoint, "passed": True}, endpoint=endpoint)
    _write("later-job", endpoint="lint", ended_at="2026-01-01T00:05:00Z")
    _write("live-job", status=jobrec.STATUS_RUNNING, ended_at=None, exit_code=None, pid=4_194_305)

    result = await _call(_application(), tool, arguments)

    if structured:
        assert result.structured_content is not None
        assert result.structured_content["text"] == _texts(result)
    else:  # a finished Flow result and a fetched report are text only
        assert result.structured_content is None
    view = mcp_runner_fake.model_view(result)
    for marker in [*markers, f"{NOTICE} later-job"]:
        assert marker in view


@pytest.mark.asyncio
async def test_no_unread_leaves_response_unchanged():
    application = _application()
    before = await _call(application, "booley_targets")
    _write("other-tab-job", owner=OTHER_TAB)
    _write("nested-job", owner=NESTED_SERVER)

    after = await _call(application, "booley_targets")

    assert after == before


@pytest.mark.asyncio
async def test_notice_failure_keeps_result(monkeypatch, caplog):
    application = _application()
    baseline = await _call(application, "booley_targets")
    _write("mine-job")

    def broken(_self, _caller):
        raise RuntimeError("scan failed")

    # No public hook forces unread_owned to raise during notice assembly.
    monkeypatch.setattr(JobLifecycle, "unread_owned", broken)
    with caplog.at_level(logging.WARNING):
        result = await _call(application, "booley_targets")

    assert result == baseline
    assert any(
        record.levelno == logging.WARNING and record.exc_info is not None
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_first_read_time_is_recorded_once():
    _write("mine-job", ended_at=EARLIER)
    application = _application()

    await _call(application, "booley_poll", {"run_id": "mine-job"})
    rec = _read("mine-job")
    assert rec.read_at is not None
    await _call(application, "booley_poll", {"run_id": "mine-job"})
    # The second poll did not move the first-read time.
    assert _read("mine-job").read_at == rec.read_at
