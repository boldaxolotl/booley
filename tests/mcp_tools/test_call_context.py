"""The per-call context resolves exactly what the server's scattered reads did."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest

from booley.flows.base import BuiltinFlow
from booley.flows.cli_selection import INVOCATION_ORIGIN_ENV
from booley.flows.lint.flow import LintFlow
from booley.flows.synth.flow import AsicSynthesizeFlow
from booley.mcp.call_context import resolve_call_context, resolve_work_dir
from booley.runtime import job_records as jobrec
from booley.runtime.booley_dir import reset_cache
from booley.runtime.session_paths import session_jobs_dir
from tests import mcp_runner_fake
from tests.sharing_error_support import hold_opens
from tests.time_budget import hang_guard_s

try:
    from booley.mcp import server as mcp_server
    from booley.mcp.application import McpApplication, McpToolPayload
except ImportError:
    pytest.skip("mcp package not installed", allow_module_level=True)

from tests.mcp_tools.test_mcp_dispatch import _run_id_from

_CALL_ENV = ("BOOLEY_LOGS_DIR", "BOOLEY_RUNTIME_DIR")


@pytest.fixture
def bare_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Server environment with none of the call variables set, cwd at *tmp_path*."""
    for name in _CALL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> McpApplication:
    """The MCP application with its own slot store; a started Job is handed off at once."""
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", "0")
    monkeypatch.delenv("BOOLEY_TICKET_FILE", raising=False)
    return mcp_runner_fake.application(monkeypatch, tmp_path)


def _deleted_cwd() -> Path:
    raise FileNotFoundError("server cwd was deleted")


def _text(payload: McpToolPayload) -> str:
    return "\n".join(block.text for block in payload.content)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(lambda base: ({}, base), id="omitted"),
        pytest.param(lambda base: ({"work_dir": None}, base), id="none"),
        pytest.param(lambda base: ({"work_dir": ""}, base), id="empty"),
        pytest.param(lambda base: ({"work_dir": str(base / "wt")}, base / "wt"), id="absolute"),
        # Resolving a relative path is the reader's job.
        pytest.param(lambda _base: ({"work_dir": "wt"}, Path("wt")), id="relative"),
    ],
)
def test_work_dir_resolution(
    bare_env: Path, case: Callable[[Path], tuple[dict[str, object], Path]]
) -> None:
    arguments, expected = case(bare_env)

    assert resolve_call_context(arguments).work_dir == expected
    assert resolve_work_dir(arguments) == expected


def test_cwd_default_is_read_only_when_work_dir_is_read(
    bare_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "cwd", staticmethod(_deleted_cwd))

    context = resolve_call_context({})

    assert context.explicit_work_dir is None
    with pytest.raises(FileNotFoundError):
        _ = context.work_dir
    explicit = resolve_call_context({"work_dir": str(bare_env)})
    assert explicit.work_dir == explicit.explicit_work_dir == bare_env


@pytest.mark.parametrize(
    ("flow", "expected"), [(LintFlow, 31), (AsicSynthesizeFlow, 181)], ids=["lint", "synth"]
)
def test_requested_timeout_budget_never_reads_cwd(
    bare_env: Path, monkeypatch: pytest.MonkeyPatch, flow: type[BuiltinFlow], expected: int
) -> None:
    # resolve_timeout_ms applies the cwd default itself, and only for config lookup.
    monkeypatch.setattr(Path, "cwd", staticmethod(_deleted_cwd))

    # Private seam: the server chooses which of the context's directories the budget gets.
    arguments = {"timeout_ms": 1_000}
    definition = {"default_timeout": 10, "job_time_budget": flow.job_time_budget_s}
    context = resolve_call_context(arguments)

    timeout = mcp_server._mcp_tool_timeout_seconds(arguments, definition, context=context)

    assert timeout == expected


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        pytest.param({}, (None, None, None), id="unset"),
        pytest.param(dict.fromkeys(_CALL_ENV, ""), (None, None, None), id="empty"),
        # runtime_dir mirrors the variable itself, not the logs-derived fallback.
        pytest.param(
            {"BOOLEY_LOGS_DIR": "logs"}, ("logs/.runtime/jobs", "logs", None), id="logs-only"
        ),
        pytest.param(
            {"BOOLEY_LOGS_DIR": "logs", "BOOLEY_RUNTIME_DIR": "rt"},
            ("rt/jobs", "logs", "rt"),
            id="logs-and-runtime",
        ),
        pytest.param({"BOOLEY_RUNTIME_DIR": "rt"}, (None, None, "rt"), id="runtime-only"),
    ],
)
def test_environment_facts(
    bare_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    expected: tuple[str | None, str | None, str | None],
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, str(bare_env / value) if value else "")

    context = resolve_call_context({})

    assert (context.jobs_root, context.logs_dir, context.runtime_dir) == tuple(
        None if value is None else bare_env / value for value in expected
    )


@pytest.mark.parametrize(
    ("case", "answer"),
    [
        ("written", "EXIT_CODE: 0"),
        ("unknown", "Unknown run_id 'nope-1'"),
        ("no-jobs-root", "Unknown run_id"),
        # Terminal, cancel and reconcile writes share this lookup: a record held
        # open must read as "not found", not raise.
        ("held", "Unknown run_id"),
    ],
)
def test_poll_by_run_id_reads_the_record_where_it_is_written(
    app: McpApplication, monkeypatch: pytest.MonkeyPatch, case: str, answer: str
) -> None:
    record = jobrec.JobRecord(
        run_id="sim-20261005T000000Z-1",
        endpoint="sim",
        started_at="2026-10-05T00:00:00Z",
        timeout_s=60,
        status=jobrec.STATUS_DONE,
        exit_code=0,
    )
    root = session_jobs_dir()
    assert root is not None
    jobrec.write_record(record, root=root)
    if case == "no-jobs-root":
        for name in _CALL_ENV:
            monkeypatch.delenv(name)
    if case == "held":
        hold_opens(monkeypatch, {root / f"{record.run_id}.json": 100})
    run_id = "nope-1" if case == "unknown" else record.run_id

    payload = mcp_runner_fake.call(app, "booley_poll", {"run_id": run_id, "wait_seconds": 0})

    assert answer in _text(payload)


def test_endpoint_child_env_keeps_the_server_env_and_marks_the_transport(
    app: McpApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOOLEY_R1_PROBE", "server")
    calls = mcp_runner_fake.install(monkeypatch, (0, "DONE", "", False))

    mcp_runner_fake.call(app, "reviewer", {})

    env = calls[0].kwargs["env"]
    assert env["BOOLEY_R1_PROBE"] == "server"
    assert env[INVOCATION_ORIGIN_ENV] == "transport"


def test_call_without_work_dir_runs_with_the_cwd_gone(
    app: McpApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A deleted cwd must not stop a work_dir-less Specialist call: the
    # transcript dir, timeout, and attach scan come from the environment.
    release = asyncio.Event()
    mcp_runner_fake.install(monkeypatch, (0, "DONE", "", False), gate=release)
    monkeypatch.setattr(Path, "cwd", staticmethod(_deleted_cwd))

    async def scenario() -> tuple[str, str]:
        first = await app.call_tool("reviewer", {})
        second = await app.call_tool("reviewer", {})
        release.set()
        return _text(first), _text(second)

    first, second = asyncio.run(scenario())

    assert "RUNNING" in first, first
    assert "attached to it" in second, second
    (record,) = jobrec.list_records(session_jobs_dir())
    assert record.work_dir is None


def test_poll_and_cancel_use_the_submit_root_after_the_env_moves(
    app: McpApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A run the server started is read where it is written, whatever the env says now."""
    gates = {"done": asyncio.Event(), "live": asyncio.Event()}
    started = asyncio.Event()

    async def child(cmd: list[str], **_kwargs: object) -> tuple[int, str, str, bool]:
        target = cmd[cmd.index("--target") + 1]
        if target == "live":
            started.set()
        await gates[target].wait()
        return (0, f"OUT-{target}", "", False)

    mcp_runner_fake.install(monkeypatch, child)
    pinned = session_jobs_dir()
    assert pinned is not None

    async def finished(run_id: str) -> None:
        while True:
            record = jobrec.read_record(run_id, root=pinned)
            if record is not None and record.status == jobrec.STATUS_DONE:
                return
            await asyncio.sleep(0.01)

    async def scenario() -> tuple[str, str, str]:
        done_id = _run_id_from(_text(await app.call_tool("sim", {"target": "done"})))
        gates["done"].set()
        live_id = _run_id_from(_text(await app.call_tool("sim", {"target": "live"})))
        await asyncio.wait_for(
            asyncio.gather(started.wait(), finished(done_id)), timeout=hang_guard_s()
        )
        monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / "other-runtime"))
        monkeypatch.setenv("BOOLEY_LOGS_DIR", str(tmp_path / "other-logs"))
        polled = await app.call_tool("booley_poll", {"run_id": done_id, "wait_seconds": 0})
        cancelled = await app.call_tool("booley_cancel", {"run_id": live_id})
        return live_id, _text(polled), _text(cancelled)

    live_id, polled, cancelled = asyncio.run(scenario())

    assert "EXIT_CODE: 0" in polled
    assert "CANCELLED" in cancelled
    record = jobrec.read_record(live_id, root=pinned)
    assert record is not None and record.status == jobrec.STATUS_CANCELLED
    assert not (tmp_path / "other-runtime" / "jobs").exists()


def test_ordinary_call_and_job_roots_work_without_a_project(
    bare_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("RTL_PROJECT_ROOT", raising=False)
    reset_cache()
    context = resolve_call_context({"work_dir": str(bare_env)})
    assert context.work_dir == bare_env
    assert mcp_server.job_roots() == ()
