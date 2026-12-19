"""Application/SDK boundary tests: the caller's agent across dispatch and error paths."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ElicitRequest,
    ElicitRequestFormParams,
    InputRequiredResult,
    TextContent,
)

from booley.mcp import (
    _bootstrap,
    _endpoint_dispatch,
    _job_dispatch,
    _subprocess_runner,
    agent_thread,
    server,
)
from booley.runtime import job_records

T3_THREAD_HEADER = "X-Booley-T3-Thread"  # The header contract, not the constant under test.


def context():
    return SimpleNamespace(
        session=SimpleNamespace(
            client_capabilities=None,
            client_params=SimpleNamespace(client_info=SimpleNamespace(name="codex-mcp-client")),
        ),
        protocol_version="2026-07-28",
        request=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["ordinary", "custom", "booley_poll", "tools/list"])
async def test_all_application_dispatch_paths_get_same_explicit_identity(monkeypatch, name):
    observed = []

    async def dispatch(_name, arguments, _source, _checkout, agent):
        observed.append((arguments, agent))
        return CallToolResult(content=[TextContent(type="text", text="payload")], is_error=False)

    tools = _bootstrap.register_tools(
        [{"name": name, "schema": {"type": "object"}}], on_discovery_error=lambda _: None
    )

    async def call_tool(tool_name, arguments, checkout=None, agent=None):
        return await _bootstrap.call_registered_tool(
            tools, tool_name, arguments, dispatch=dispatch, checkout=checkout, agent=agent
        )

    await asyncio.gather(
        *(
            server._call_tool(
                call_tool,
                CallToolRequestParams(
                    name=name, arguments={"work_dir": "/fixture"}, _meta={"threadId": thread}
                ),
                context(),
            )
            for thread in ("one", "two")
        )
    )
    assert [agent.thread for _arguments, agent in observed] == ["one", "two"]
    assert all(arguments == {"work_dir": "/fixture"} for arguments, _agent in observed)
    resolved = agent_thread.resolve_agent_thread("codex-mcp-client", {"threadId": "one"}, None)
    assert resolved == agent_thread.AgentThread("codex", "one")


@pytest.mark.asyncio
async def test_validation_unknown_input_required_and_stdio_outcomes(monkeypatch):

    async def dispatch(*_args):
        return InputRequiredResult(
            request_state="opaque-state",
            input_requests={
                "answer": ElicitRequest(
                    method="elicitation/create",
                    params=ElicitRequestFormParams(
                        mode="form", message="human form", requested_schema={"type": "object"}
                    ),
                )
            },
        )

    tools = _bootstrap.register_tools(
        [{"name": "probe", "schema": {"type": "object", "required": ["work_dir"]}}],
        on_discovery_error=lambda _: None,
    )

    async def call_tool(tool_name, arguments, checkout=None, agent=None):
        return await _bootstrap.call_registered_tool(
            tools, tool_name, arguments, dispatch=dispatch, checkout=checkout, agent=agent
        )

    invalid = await server._call_tool(call_tool, CallToolRequestParams(name="probe"))
    assert invalid.is_error
    with pytest.raises(MCPError):
        await server._call_tool(call_tool, CallToolRequestParams(name="unknown"))
    form = await server._call_tool(
        call_tool, CallToolRequestParams(name="probe", arguments={"work_dir": "/fixture"})
    )
    assert form.request_state == "opaque-state"
    assert form.input_requests["answer"].params.message == "human form"


@pytest.mark.parametrize("explicit", [Path("/fixture"), None], ids=["explicit", "server-cwd"])
def test_job_record_is_stamped_with_the_submitting_call(tmp_path, monkeypatch, explicit):
    from booley.mcp.call_context import CallContext

    monkeypatch.chdir(tmp_path)
    rec = job_records.JobRecord("one", "sim", "2026-10-08T10:00:00Z", 60)
    _job_dispatch.JobManager._stamp_context(rec, CallContext(explicit, None, None, None, {}))
    assert rec.work_dir is not None
    assert Path(rec.work_dir).resolve() == (explicit or tmp_path).resolve()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_name", "thread_meta", "thread_header", "expected", "owner"),
    [
        pytest.param(
            "claude-code", None, "t3-1", ("claude", "t3-1"), "mcp-test|claude:t3-1", id="claude-t3"
        ),
        pytest.param("claude-code", None, None, ("claude", None), None, id="neither"),
        pytest.param("claude-code", None, "", ("claude", None), None, id="claude-empty"),
        pytest.param(
            "claude-code", None, "${T3CODE_THREAD_ID:-}", ("claude", None), None, id="raw"
        ),
        pytest.param("cursor", None, "t3-1", (None, None), None, id="other-client"),
        pytest.param(
            "codex-mcp-client",
            "cx-1",
            "t3-1",
            ("codex", "cx-1"),
            "mcp-test|codex:cx-1",
            id="codex",
        ),
    ],
)
async def test_job_records_the_agent_client_and_thread(
    tmp_path, monkeypatch, client_name, thread_meta, thread_header, expected, owner
):
    from booley.runtime.session_paths import session_jobs_dir

    await _start_job(tmp_path, monkeypatch, client_name, thread_meta, thread_header)
    (rec,) = job_records.list_records(session_jobs_dir())
    assert (rec.client, rec.thread) == expected
    assert rec.owner == (owner or "mcp-test")
    assert rec.work_dir is not None and Path(rec.work_dir).resolve() == tmp_path.resolve()


async def _start_job(tmp_path, monkeypatch, client_name, thread_meta, thread_header=None):
    """Call a background Flow through the application as *client_name*."""
    from booley.mcp import job_ownership
    from tests.mcp_tools.test_mcp_dispatch import _FakeLifetime

    for name in ("BOOLEY_RUNTIME_DIR", "BOOLEY_LOGS_DIR", "BOOLEY_SLOTS_DIR"):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.chdir(tmp_path)

    async def run(*_args, **_kwargs):
        return 0, "", "", False

    # The Job's child process, its command and its timeout are not the subject; no public
    # entry point replaces them without spawning a real Flow.
    monkeypatch.setattr(_subprocess_runner, "run_subprocess", run)
    monkeypatch.setattr(_endpoint_dispatch, "endpoint_command", lambda *_: ["fake"])
    monkeypatch.setattr(_endpoint_dispatch, "mcp_tool_timeout_seconds", lambda *_a, **_k: 60)
    jobs = _job_dispatch.JobManager(_FakeLifetime())

    async def dispatch(name, args, source, checkout, agent):
        caller = job_ownership.caller_for("mcp-test", agent)
        return await _endpoint_dispatch.dispatch_booley_mcp_tool(
            name, args, source, {}, jobs, checkout, caller
        )

    tools = _bootstrap.register_tools(
        [{"name": "sim", "schema": {"type": "object"}, "memory_admitted": True}],
        on_discovery_error=lambda _: None,
    )

    async def call_tool(tool_name, arguments, checkout=None, agent=None):
        return await _bootstrap.call_registered_tool(
            tools, tool_name, arguments, dispatch=dispatch, checkout=checkout, agent=agent
        )

    ctx = context()
    ctx.session.client_params.client_info.name = client_name
    headers = {} if thread_header is None else {T3_THREAD_HEADER: thread_header}
    ctx.request = SimpleNamespace(headers=headers, scope={})
    meta = None if thread_meta is None else {"threadId": thread_meta}
    # Codex names no workspace here, so only its call passes ``work_dir``; the others omit it
    # and run in the server cwd.
    arguments = {"work_dir": str(tmp_path)} if client_name.startswith("codex") else {}
    await server._call_tool(
        call_tool, CallToolRequestParams(name="sim", arguments=arguments, _meta=meta), ctx
    )


def test_non_linux_pid_stamping_does_not_run_blocking_ps(tmp_path, monkeypatch):
    from booley.runtime import pid

    monkeypatch.setattr(server.sys, "platform", "win32")
    monkeypatch.setattr(pid, "capture_process_identity", lambda *_: pytest.fail("blocking ps"))
    manager = SimpleNamespace(_write_root=lambda _: tmp_path)
    record = job_records.JobRecord("run", "sim", "2026-10-08T10:00:00Z", 60)
    _job_dispatch.JobManager._stamp_pid(manager, record, 99)
    assert record.pid == 99 and record.process_identity is None


def test_a_codex_call_names_its_thread_without_a_peer_lookup():
    ctx = context()
    ctx.request = SimpleNamespace(headers={T3_THREAD_HEADER: "t3-1"}, scope={})
    params = CallToolRequestParams(name="ordinary", _meta={"threadId": "cx-1"})
    agent = server._agent_thread(ctx, params)
    assert agent == agent_thread.AgentThread("codex", "cx-1")
    # The thread is resolved from the call alone: nothing is awaited or looked up.
    named = agent_thread.resolve_agent_thread("codex", {"threadId": "cx-1"}, ctx.request)
    assert named == agent_thread.AgentThread("codex", "cx-1")


@pytest.mark.parametrize("thread", ["", "t" * 1025, "a\nb", 7])
def test_an_invalid_thread_id_is_not_recorded(thread):
    agent = agent_thread.resolve_agent_thread("codex", {"threadId": thread}, None)
    assert agent == agent_thread.AgentThread("codex", None)
