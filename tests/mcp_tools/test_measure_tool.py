"""``booley_measure``: ``booley measure`` as an MCP Job with submit, poll and cancel (#4134).

The process of an MCP ``measure`` Job is the Job: it writes no record of its own and keeps its
progress and result beside the server's record. The children are scripted here (the real ones
are in ``tests/harness/test_measure_command_flows.py``); the rest is real: the command, the
Job files, the server's poll and its recovery after a restart.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from booley.harness.measure_children import ChildrenOutcome
from booley.mcp import _job_dispatch, catalog, endpoint_process
from booley.measurement.metrics_file import TableRules
from booley.runtime import job_records as jobrec
from booley.runtime.session_paths import session_jobs_dir
from tests import mcp_runner_fake
from tests.harness.test_measure_cli import (  # noqa: F401  (the autouse fixture)
    COMMAND,
    TWO_LINT_TABLES,
    _BrokenPipe,
    _measure,
    _measuring_environment,
    committed_project,
    dashboard_results,
    dashboard_session,
    outcome_of,
    script_children,
    stored_runs,
)
from tests.mcp_tools.test_mcp_dispatch import _run_id_from
from tests.mcp_tools.test_owned_job_poll import (  # noqa: F401  (the autouse fixture)
    _FAKE_CHILD_PID,
    _app,
    _booley_poll,
    _caller,
    _context,
    _env,
    _owner,
    _text,
    _write,
)
from tests.time_budget import hang_guard_s

RUN_ID = "measure-20260101T000000Z-1"


def measure_tool():
    """The tool module, imported inside the test so a missing module fails the test body."""
    try:
        from booley.mcp import measure_tool as module
    except ImportError:
        pytest.fail("booley.mcp.measure_tool does not exist")
    return module


@pytest.mark.parametrize(
    "name", ["booley_measure", "booley_review"], ids=["booley_measure", "booley_review"]
)
def test_the_tool_is_offered_to_the_developer_agent_only(name: str) -> None:
    visible = {"booley_measure": catalog.measure_visible, "booley_review": catalog.review_visible}[
        name
    ]
    developer = catalog.Exposure.from_mapping({"BOOLEY_MCP_DEVELOPER_AGENT": "1"})
    nested = catalog.Exposure.from_mapping(
        {
            "BOOLEY_MCP_DEVELOPER_AGENT": "1",
            "BOOLEY_NESTED_AGENT": "1",
            "BOOLEY_NESTED_MCP_TOOLS": "",
        }
    )
    named = catalog.Exposure.from_mapping({"BOOLEY_MCP_TOOLS": name})
    on = frozenset({"reviewed-commits"})
    developer, nested, named = (replace(e, features=on) for e in (developer, nested, named))

    assert visible(developer) and visible(named)
    assert not visible(nested)
    assert not visible(catalog.Exposure.from_mapping({}))
    assert name in [tool["name"] for tool in catalog.visible_definitions(developer, [])]
    assert name not in [tool["name"] for tool in catalog.visible_definitions(nested, [])]


def test_measure_returns_its_run_id_at_once_and_never_attaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each call starts its own Job, under the calling agent (#5310): HEAD moves while a
    measurement runs, so the same argv can name another commit."""
    from booley.measurement.mcp_job import COMMAND_JOB_TIMEOUT_S

    tool = measure_tool()
    app = _app(monkeypatch, tmp_path)
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))  # must not apply
    release = asyncio.Event()
    # A live PID on the record, so an identical running Job could be attached to.
    calls = mcp_runner_fake.install(
        monkeypatch, (0, "", "", False), pid=_FAKE_CHILD_PID, gate=release
    )
    full = {
        "revision": "--validate",  # a revision is never read as an option
        "base": "main",
        "target": "sim_core",
        "all": True,
        "again": True,
        "validate": True,
        "work_dir": str(tmp_path),
    }
    unsupplied = {"all": False, "base": "", "work_dir": str(tmp_path)}

    async def scenario() -> list[str]:
        texts = []
        for arguments in (full, full, unsupplied):
            call = app.call_tool(tool.MEASURE_TOOL_NAME, arguments, request_context=_context())
            texts.append(_text(await asyncio.wait_for(call, timeout=hang_guard_s())))
        release.set()
        for text in texts:
            await _booley_poll(app, _context(), run_id=_run_id_from(text))
        return texts

    first, again, unsupplied_text = asyncio.run(scenario())

    assert "RUNNING" in first and "attached" not in again.lower()
    assert len({_run_id_from(text) for text in (first, again, unsupplied_text)}) == 3
    measure = [
        sys.executable,
        "-m",
        "booley.harness.booley",
        "--project",
        str(tmp_path),
        "measure",
    ]
    every_option = [*measure, "--base=main", "--target=sim_core", "--all", "--again", "--validate"]
    assert [call.cmd for call in calls] == [
        [*every_option, "--", "--validate"],
        [*every_option, "--", "--validate"],
        measure,
    ]
    assert calls[0].kwargs["timeout"] == COMMAND_JOB_TIMEOUT_S
    assert calls[0].kwargs["stop_grace"] == endpoint_process.MEASURE_STOP_GRACE_SECONDS
    record = jobrec.read_record(_run_id_from(first), session_jobs_dir())
    assert record is not None and record.endpoint == "measure"
    assert (record.owner, record.client, record.thread) == (_owner(_context()), "codex", "t1")


def test_the_measurement_flow_jobs_carry_the_agent_of_its_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#5310: each Flow Job of the measurement records the measuring agent too."""
    from booley.harness import measure_children

    project = committed_project(tmp_path, TWO_LINT_TABLES)
    mcp_job_environment(monkeypatch, client="codex", thread="t1")
    script_progress(monkeypatch, lambda: None, [0, 0])
    requests: list[Any] = []

    def prepare(request: Any) -> SimpleNamespace:
        requests.append(request)
        return SimpleNamespace(discard=lambda: None)

    # A real child preflight refuses outside the Sandbox, so it is replaced; the requests
    # it receives are built by the real measurement, which is what this test checks.
    monkeypatch.setattr(f"{COMMAND}.prepare_children", measure_children.prepare_children)
    monkeypatch.setattr(measure_children, "prepare_checkout_flow", prepare)

    assert _measure(monkeypatch, project) == 0
    assert [(request.client, request.thread) for request in requests] == [("codex", "t1")] * 2


def mcp_job_environment(
    monkeypatch: pytest.MonkeyPatch, run_id: str = RUN_ID, endpoint: str = "measure", **record: Any
) -> None:
    """The process of the *endpoint* Job the server recorded: its record, run id and origin."""
    record.setdefault("owner", _caller().owner)
    _write(run_id, status=jobrec.STATUS_RUNNING, endpoint=endpoint, exit_code=None, **record)
    monkeypatch.setenv("BOOLEY_RUN_ID", run_id)
    monkeypatch.setenv("_BOOLEY_CLI_INVOCATION_ORIGIN", "transport")


def script_progress(
    monkeypatch: pytest.MonkeyPatch, between: Callable[[], None], warnings: Sequence[int | None]
) -> None:
    """Children that report progress, call *between* with one Flow running, then finish."""

    def run_children(
        _prepared: object,
        tables: Sequence[TableRules],
        *,
        progress: Callable[[int, int, tuple[str, ...]], None],
        **_options: object,
    ) -> ChildrenOutcome:
        first, second = (f"{table.target}.{table.flow}" for table in tables)
        progress(0, 2, ())
        progress(0, 2, (first, second))
        progress(1, 2, (second,))
        between()
        progress(2, 2, ())
        return outcome_of(tables, warnings)

    monkeypatch.setattr(f"{COMMAND}.prepare_children", lambda *_a, **_o: [])
    monkeypatch.setattr(f"{COMMAND}.run_children", run_children)


def test_a_poll_shows_flows_finished_of_total_and_the_running_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = committed_project(tmp_path, TWO_LINT_TABLES)
    app = _app(monkeypatch, tmp_path)  # a server that reads the Job's files, as after a restart
    mcp_job_environment(monkeypatch, owner=_owner(_context()))
    seen: list[str] = []

    def poll_twice() -> None:
        for arguments in ({"run_id": RUN_ID}, {}):
            seen.append(_text(asyncio.run(_booley_poll(app, _context(), wait=0, **arguments))))

    script_progress(monkeypatch, poll_twice, [0, 0])

    assert _measure(monkeypatch, project) == 0

    by_run_id, argument_free = seen
    for text in seen:
        assert "1 of 2 Flows finished; running: sim_two.lint" in text
        assert "sim_core.lint" not in text  # finished
    assert "RUNNING" in by_run_id or "still in progress" in by_run_id
    assert "Still running" in argument_free
    # The process is the Job: it wrote no Standalone record of its own.
    assert not (project / ".booley" / "common" / "job_logs" / "standalone" / ".runtime").exists()


def measure_child(
    monkeypatch: pytest.MonkeyPatch, project: Path, capsys: pytest.CaptureFixture[str]
) -> Callable[..., Any]:
    """The endpoint child: the real ``booley measure``, run in this process as the server's Job."""

    async def run(cmd: list[str], *, env: dict[str, str], **_kwargs: object):
        for name in ("BOOLEY_RUN_ID", "_BOOLEY_CLI_INVOCATION_ORIGIN"):
            monkeypatch.setenv(name, env[name])
        code = _measure(monkeypatch, project, *cmd[cmd.index("measure") + 1 :])
        captured = capsys.readouterr()
        return code, captured.out, captured.err, False

    return run


def test_the_final_result_carries_verdict_failing_rows_paths_and_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from booley.measurement.measuring_rules import UNMET_RULE

    project = committed_project(tmp_path, TWO_LINT_TABLES)
    app = _app(monkeypatch, tmp_path)
    # After the app: the server runs in the Project, and its Job records land
    # where the Project's Dashboard scans them.
    monkeypatch.chdir(project)
    dashboard_session(monkeypatch, project)
    script_progress(monkeypatch, lambda: None, [3, 0])
    mcp_runner_fake.install(monkeypatch, measure_child(monkeypatch, project, capsys))

    async def scenario() -> tuple[str, str]:
        call = app.call_tool(measure_tool().MEASURE_TOOL_NAME, {}, request_context=_context())
        run_id = _run_id_from(_text(await call))
        return run_id, _text(await _booley_poll(app, _context(), run_id=run_id))

    run_id, text = asyncio.run(scenario())

    lines = text.splitlines()
    assert lines[0] == "EXIT_CODE: 1"
    assert lines[1] == "1 unmet of 2 enforced"
    assert lines[2].endswith(
        ": failing"
    )  # the header line, as the agent's green-header rule needs
    assert "sim_core lint warnings_max: 3 vs ≤ 0, unmet" in text
    markdown = next(line for line in lines if line.startswith("Markdown: "))
    json_path = next(line for line in lines if line.startswith("JSON: "))
    assert Path(markdown.removeprefix("Markdown: ")).is_file()
    assert Path(json_path.removeprefix("JSON: ")).is_file()
    assert text.rstrip().endswith(UNMET_RULE)
    assert text.count("1 unmet of 2 enforced") == 1  # the summary, not the whole report again
    [(result, served)] = dashboard_results(project, "measure")
    assert (result, served and served["run_id"]) == ("FAILED", run_id)
    assert "view" in served
    # A cancel that lands after the report was written, as the server records it.
    record = jobrec.read_record(run_id, session_jobs_dir())
    assert record is not None
    record.status, record.exit_code = jobrec.STATUS_CANCELLED, 130
    jobrec.write_record(record, session_jobs_dir())
    assert dashboard_results(project, "measure") == [("CANCELLED", None)]


def test_the_result_is_published_before_the_report_is_printed_to_a_gone_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.measurement.mcp_job import read_result

    project = committed_project(tmp_path, TWO_LINT_TABLES)
    mcp_job_environment(monkeypatch)
    script_progress(monkeypatch, lambda: None, [3, 0])
    monkeypatch.setattr(sys, "stdout", _BrokenPipe())  # the server, its reader, is gone

    assert _measure(monkeypatch, project) == 2  # the process fails, the published result stays

    result = read_result(session_jobs_dir() / RUN_ID)
    assert result is not None and result["exit_code"] == 1
    assert result["summary"].splitlines()[0] == "1 unmet of 2 enforced"


@pytest.mark.parametrize(
    ("exit_code", "status"), [(1, jobrec.STATUS_FAILED), (0, jobrec.STATUS_DONE)]
)
def test_a_server_that_lost_the_measurement_recovers_its_exit_code_and_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int, status: str
) -> None:
    from booley.measurement.mcp_job import McpCommandJob

    app = _app(monkeypatch, tmp_path)
    run_id = f"measure-lost-{exit_code}"
    _write(
        run_id,
        owner=_owner(_context()),
        status=jobrec.STATUS_RUNNING,
        endpoint="measure",
        exit_code=None,
    )
    jobs_root = session_jobs_dir()
    McpCommandJob(run_id, jobs_root / run_id, "measure").publish_result(
        exit_code, f"SUMMARY {exit_code}"
    )
    monkeypatch.setattr(
        _job_dispatch, "is_pid_alive", lambda _pid: False
    )  # boundary: process liveness
    # Private: a restarted server reconciles its Jobs in `main()` only, which then serves
    # until the client leaves.
    _job_dispatch.reconcile_orphaned_jobs()

    text = _text(asyncio.run(_booley_poll(app, _context(), wait=0, run_id=run_id)))

    record = jobrec.read_record(run_id, jobs_root)
    assert record is not None and (record.status, record.exit_code) == (status, exit_code)
    assert text.splitlines()[:2] == [f"EXIT_CODE: {exit_code}", f"SUMMARY {exit_code}"]


def test_a_refusal_or_a_validation_renders_as_any_tool_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = measure_tool()

    refused = tool.result_text(2, "", "ERROR: no\nExit 2: stop and report the error.", None)
    stale = tool.result_text(
        1, "out", "", {"endpoint": "measure", "exit_code": 0, "summary": "SUMMARY"}
    )
    unverifiable = tool.result_text(130, "", "CANCELLED: job r was stopped by request.", None)
    raced = tool.result_text(
        130,
        "",
        "CANCELLED: job r was stopped by request.",
        {"endpoint": "measure", "exit_code": 0, "summary": "done"},
    )

    assert refused.startswith("EXIT_CODE: 2\n") and "ERROR: no" in refused
    # A summary of another exit status is not laid out as this result's own.
    assert stale.splitlines()[1] != "SUMMARY" and "out" in stale
    assert "storage outcome unknown" in unverifiable and "nothing stored" not in unverifiable
    assert "nothing stored" not in raced


def _cancelled_measure_child(
    monkeypatch: pytest.MonkeyPatch, project: Path, started: asyncio.Event, case: str
) -> Callable[..., Any]:
    async def run(cmd: list[str], *, env: dict[str, str], **_kwargs: object):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if case != "before-process-starts":
                for name in ("BOOLEY_RUN_ID", "_BOOLEY_CLI_INVOCATION_ORIGIN"):
                    monkeypatch.setenv(name, env[name])
                if case == "after-one-flow-unwritable-result":
                    (session_jobs_dir() / env["BOOLEY_RUN_ID"] / "result.json").mkdir(
                        parents=True, exist_ok=True
                    )
                with pytest.raises(KeyboardInterrupt):
                    _measure(monkeypatch, project, *cmd[cmd.index("measure") + 1 :])
            raise
        return 0, "", "", False

    return run


@pytest.mark.parametrize(
    "case",
    [
        "before-process-starts",
        "before-children",
        "before-any-flow",
        "after-one-flow",
        "after-one-flow-unwritable-result",
    ],
)
def test_cancelled_measure_job_reports_storage_outcome_and_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from booley.measurement.run_document import RunStatus

    project = committed_project(tmp_path, TWO_LINT_TABLES)
    app = _app(monkeypatch, tmp_path)
    monkeypatch.chdir(project)
    dashboard_session(monkeypatch, project)
    started = asyncio.Event()

    if case == "before-children":
        script_children(
            monkeypatch,
            lambda *_: pytest.fail("no child may run"),
            prepare=lambda: (_ for _ in ()).throw(KeyboardInterrupt()),
        )
    elif case != "before-process-starts":
        finished = [False, False] if case == "before-any-flow" else [True, False]
        script_children(
            monkeypatch,
            lambda tables, _c: outcome_of(
                tables, [0, 0], status=RunStatus.CANCELLED, finished=finished
            ),
        )
    mcp_runner_fake.install(
        monkeypatch, _cancelled_measure_child(monkeypatch, project, started, case)
    )

    async def scenario() -> tuple[str, str, str]:
        call = app.call_tool(measure_tool().MEASURE_TOOL_NAME, {}, request_context=_context())
        run_id = _run_id_from(_text(await call))
        await asyncio.wait_for(started.wait(), timeout=hang_guard_s())
        cancel_text = _text(
            await app.call_tool(
                catalog.CANCEL_MCP_TOOL_NAME, {"run_id": run_id}, request_context=_context()
            )
        )
        return run_id, cancel_text, _text(await _booley_poll(app, _context(), run_id=run_id))

    run_id, cancel_text, poll_text = asyncio.run(scenario())

    assert f"CANCELLED: running job {run_id} received SIGTERM" in cancel_text
    assert (
        "was force-killed" not in cancel_text
        and "up to 45s grace before force-kill" in cancel_text
    )
    assert poll_text.splitlines()[0] == "EXIT_CODE: 130"
    assert dashboard_results(project, "measure") == [("CANCELLED", None)]
    if case in {"after-one-flow", "after-one-flow-unwritable-result"}:
        assert "nothing stored" not in cancel_text and "nothing stored" not in poll_text
        for text in (cancel_text, poll_text):
            assert f"Run {run_id}: cancelled" in text
            lines = text.splitlines()
            md = next(line for line in lines if line.startswith("Markdown: "))
            js = next(line for line in lines if line.startswith("JSON: "))
            assert Path(md.removeprefix("Markdown: ")).is_file()
            assert Path(js.removeprefix("JSON: ")).is_file()
        assert len(stored_runs(project)) == 1
    else:
        expected = (
            "nothing stored"
            if case == "before-process-starts"
            else "cancelled before any Flow finished; nothing stored"
        )
        assert expected in cancel_text and expected in poll_text
        assert stored_runs(project) == []


def test_cancelled_summary_on_disk_recovery_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.core import booley_dir_parts
    from booley.core.booley_dir import BooleyPaths

    tool = measure_tool()
    project = committed_project(tmp_path, TWO_LINT_TABLES)
    common = BooleyPaths.for_checkout(project).common_dir

    # Completed run stored before late cancel keeps its stored status rather than "cancelled".
    done_dir = booley_dir_parts.MEASUREMENTS.under(common) / "tree1"
    done_dir.mkdir(parents=True)
    done_json = done_dir / "run-done.json"
    done_json.write_bytes(b'{"status": "completed"}')
    done_text = tool.cancelled_summary(None, run_id="run-done", work_dir=str(project))
    assert done_text == f"Run run-done: completed\nJSON: {done_json}"

    # Standalone --target store root is also searched when result.json is absent.
    tgt_dir = (
        booley_dir_parts.MEASUREMENTS.under(
            booley_dir_parts.JOB_LOGS.under(common) / "standalone" / "run-tgt"
        )
        / "tree1"
    )
    tgt_dir.mkdir(parents=True)
    tgt_json = tgt_dir / "run-tgt.json"
    tgt_md = tgt_dir / "run-tgt.md"
    tgt_json.write_bytes(b'{"status": "cancelled"}')
    tgt_md.write_bytes(b"# report\n")
    tgt_text = tool.cancelled_summary(None, run_id="run-tgt", work_dir=str(project))
    assert tgt_text == f"Run run-tgt: cancelled\nMarkdown: {tgt_md}\nJSON: {tgt_json}"

    # Unresolvable work_dir, unreadable tree entry, and non-dir store root report unknown outcome.
    unknown = "cancelled; storage outcome unknown (measurement result unavailable)"
    assert tool.cancelled_summary(None, run_id="r", work_dir=str(tmp_path / "missing")) == unknown
    real_stat = Path.stat

    def _deny_entry(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if self == done_dir / "missing.json":
            raise PermissionError(self)
        return real_stat(self, follow_symlinks=follow_symlinks)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "stat", _deny_entry)
        assert tool.cancelled_summary(None, run_id="missing", work_dir=str(project)) == unknown
    meas_root = booley_dir_parts.MEASUREMENTS.under(common)
    shutil.rmtree(meas_root)
    meas_root.write_bytes(b"not-a-dir")
    assert tool.cancelled_summary(None, run_id="r", work_dir=str(project)) == unknown


def test_report_cancelled_publishes_json_path_when_build_view_fails(tmp_path: Path) -> None:
    from booley.harness import measure_command

    stored_json = tmp_path / "r-view.json"
    published: list[tuple[int, str]] = []
    hooks = measure_command._JobHooks(
        "r-view",
        lambda *_: None,
        lambda _: None,
        publish=lambda code, text: published.append((code, text)),
    )
    request = measure_command.MeasureRequest("HEAD", None, False, False, False, ())
    with pytest.raises(KeyboardInterrupt):
        measure_command._report_cancelled(
            cast(Any, SimpleNamespace(run_id="r-view", path=stored_json)),
            lambda: (_ for _ in ()).throw(RuntimeError("boom")),
            request,
            hooks,
        )
    assert published == [(130, f"Run r-view: cancelled\nJSON: {stored_json}")]


def test_a_progress_file_that_is_missing_or_torn_reads_as_no_progress(tmp_path: Path) -> None:
    from booley.measurement.mcp_job import read_progress, read_result

    (tmp_path / "result.json").write_text("{torn", encoding="utf-8")
    (tmp_path / "progress.json").write_text(json.dumps([1]), encoding="utf-8")

    assert read_progress(tmp_path) is None and read_result(tmp_path) is None
    assert read_progress(tmp_path / "absent") is None


def test_the_measure_stop_grace_outlasts_the_child_stop_window() -> None:
    from booley.harness import checkout_flow

    assert endpoint_process.stop_grace_seconds("measure") > checkout_flow.STOP_GRACE_S
    assert (
        endpoint_process.stop_grace_seconds("review")
        == endpoint_process.MEASURE_STOP_GRACE_SECONDS
    )
    assert endpoint_process.stop_grace_seconds("sim") is None
    assert endpoint_process.cancel_grace_seconds("sim") == endpoint_process.CANCEL_GRACE_SECONDS


def test_a_process_outside_an_mcp_measure_job_finds_no_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from booley.measurement.mcp_job import McpCommandJob

    monkeypatch.setenv("BOOLEY_RUN_ID", RUN_ID)
    monkeypatch.setenv("_BOOLEY_CLI_INVOCATION_ORIGIN", "transport")
    assert McpCommandJob.find("measure") is None  # no record
    _write(RUN_ID, owner=None, status=jobrec.STATUS_RUNNING, endpoint="sim", exit_code=None)
    assert McpCommandJob.find("measure") is None  # another endpoint's record
    monkeypatch.delenv("_BOOLEY_CLI_INVOCATION_ORIGIN")
    assert McpCommandJob.find("measure") is None  # not a transport child
