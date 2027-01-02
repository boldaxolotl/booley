"""Real MCP 2.x coverage for Booley's transport adapter."""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path

import httpx
import pytest
from mcp import Client, MCPError
from mcp.server.stdio import stdio_server
from mcp.server.transport_security import TransportSecurityMiddleware
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS
from starlette.requests import Request

import tests.mcp_runner_fake as fake
from booley.core.timefmt import utc_now_rfc3339
from booley.mcp import _bootstrap
from booley.mcp import server as mcp_server
from booley.runtime import job_records as jobrec
from tests.time_budget import hang_guard_s


def _built(tmp_path, monkeypatch, logs_dir=None):
    """Build the SDK server and its catalog reader over the real catalog; its endpoint child
    process is faked."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("BOOLEY_LOGS_DIR", logs_dir or str(tmp_path / "logs"))
    fake.install(monkeypatch)
    # Private seam: only `main()` builds the SDK server, and it serves until stopped.
    return mcp_server._build_server()


def _server(tmp_path, monkeypatch):
    """Build the SDK server over the real catalog; its endpoint child process is faked."""
    return _built(tmp_path, monkeypatch)[0]


@pytest.fixture
def sdk(tmp_path, monkeypatch):
    """A server started where no Project is selected: built-ins only."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    yield _server(tmp_path, monkeypatch)


@pytest.fixture
def source_sdk(tmp_path, monkeypatch):
    """A server started in Booley's own Source Checkout: built-in tools only."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    (tmp_path / "pyproject.toml").write_text(
        "[tool.booley]\nsource_checkout = true\n", encoding="utf-8"
    )
    # Private seam: real discovery refuses a Source Checkout; schema-only adapters serve the
    # built-in tools without selecting a Project, and no public entry builds that server.
    monkeypatch.setattr(_bootstrap, "discover_booley_mcp_tools", lambda: ([], []))
    yield _server(tmp_path, monkeypatch)


@pytest.fixture
def catalog_dir(tmp_path, monkeypatch):
    """A Project Booley Directory used at server startup."""
    directory = tmp_path / ".booley"
    directory.mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(directory))
    return directory


@pytest.fixture
def project_sdk(tmp_path, monkeypatch, catalog_dir):
    """The SDK server built over `catalog_dir`."""
    yield _server(tmp_path, monkeypatch)


def _http_app(sdk):
    # Private seam: `main()` serves the HTTP app on a fixed loopback port until stopped.
    return mcp_server._streamable_http_app(sdk, lambda: {})


def test_modern_inprocess_client_lists_and_calls_without_initialize(source_sdk) -> None:
    sdk = source_sdk

    async def exercise() -> None:
        async with Client(sdk, mode="2026-07-28") as client:
            assert client.protocol_version == "2026-07-28"
            listed = await client.list_tools()
            assert "bwave" in [tool.name for tool in listed.tools]
            called = await client.call_tool("bwave", {"extra_args": ["--help"]})
            assert called.is_error is False
            assert "EXIT_CODE: 0" in called.content[0].text

    asyncio.run(exercise())


def test_schema_failure_is_tool_error_but_unknown_tool_is_protocol_error(source_sdk) -> None:
    sdk = source_sdk

    async def exercise() -> None:
        async with Client(sdk, mode="2026-07-28") as client:
            invalid = await client.call_tool("bwave", {"unexpected": True})
            assert invalid.is_error is True
            assert "Invalid tool arguments at $" in invalid.content[0].text
            with pytest.raises(MCPError) as raised:
                await client.call_tool("missing", {})
            assert raised.value.code == INVALID_PARAMS

    asyncio.run(exercise())


def test_http_adapter_rejects_host_and_origin_injection(source_sdk) -> None:
    sdk = source_sdk
    _http_app(sdk)
    settings = sdk._session_manager.security_settings
    middleware = TransportSecurityMiddleware(settings)

    def request(host: str, origin: str | None = None) -> Request:
        headers = [(b"host", host.encode()), (b"content-type", b"application/json")]
        if origin is not None:
            headers.append((b"origin", origin.encode()))
        return Request({"type": "http", "method": "POST", "headers": headers})

    hostile_host = asyncio.run(middleware.validate_request(request("attacker.invalid"), True))
    hostile_origin = asyncio.run(
        middleware.validate_request(request("localhost", "https://attacker.invalid"), True)
    )
    loopback = asyncio.run(middleware.validate_request(request("localhost"), True))

    assert hostile_host is not None and hostile_host.status_code == 421
    assert hostile_origin is not None and hostile_origin.status_code == 403
    assert loopback is None


def test_identity_route_answers_without_an_mcp_session_on_loopback_hosts_only(source_sdk) -> None:
    from starlette.testclient import TestClient

    import booley

    sdk = source_sdk
    client = TestClient(_http_app(sdk), base_url="http://127.0.0.1:8814")

    answer = client.get("/.well-known/booley/mcp")
    foreign_host = client.get("/.well-known/booley/mcp", headers={"Host": "attacker.invalid"})
    foreign_origin = client.get(
        "/.well-known/booley/mcp", headers={"Origin": "https://attacker.invalid"}
    )

    assert answer.status_code == 200
    assert answer.json() == {"server": "booley-mcp", "version": booley.__version__}
    assert "mcp-session-id" not in answer.headers
    # Private state: the session manager exposes no session count.
    assert sdk._session_manager._server_instances == {}
    assert foreign_host.status_code == 421
    assert foreign_origin.status_code == 403


@pytest.mark.parametrize("case", ["live", "discovery-error", "relative-logs"])
def test_catalog_route_reports_the_live_catalog_without_an_mcp_session(
    tmp_path, monkeypatch, catalog_dir, case
) -> None:
    from starlette.testclient import TestClient

    if case == "discovery-error":
        # A Project endpoint that fails to import: the live discovery reports it.
        (catalog_dir / "config" / "mcp_tools").mkdir(parents=True, exist_ok=True)
        (catalog_dir / "config" / "mcp_tools" / "broken.py").write_text(
            "raise RuntimeError('broken endpoint boom')\n"
            "class Broken(McpTool):\n"
            "    name = 'broken_check'\n"
            "    description = 'Check the design'\n",
            encoding="utf-8",
        )
    sdk, catalog = _built(tmp_path, monkeypatch, "logs" if case == "relative-logs" else None)
    # Private seam: `main()` serves the HTTP app on a fixed loopback port until stopped.
    client = TestClient(
        mcp_server._streamable_http_app(sdk, catalog), base_url="http://127.0.0.1:8814"
    )

    answer = client.get("/.well-known/booley/mcp/catalog")
    foreign_host = client.get(
        "/.well-known/booley/mcp/catalog", headers={"Host": "attacker.invalid"}
    )

    assert answer.status_code == 200
    reply = answer.json()
    assert "mcp-session-id" not in answer.headers
    # Private state: the session manager exposes no session count.
    assert sdk._session_manager._server_instances == {}
    assert foreign_host.status_code == 421
    if case == "discovery-error":
        (error,) = reply["errors"]
        assert error.startswith("IMPORT FAILED: custom MCP tool ")
        assert "broken endpoint boom" in error
        return
    assert "bwave" in reply["tools"]
    assert reply["errors"] == []
    assert Path(reply["logs_dir"]).is_absolute()
    assert Path(reply["logs_dir"]).resolve() == (tmp_path / "logs").resolve()


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (MCPError(INVALID_PARAMS, "known protocol error"), INVALID_PARAMS),
        (RuntimeError("private detail"), INTERNAL_ERROR),
    ],
    ids=["known", "unexpected"],
)
def test_application_call_translates_only_unexpected_errors(
    sdk, monkeypatch, error, expected_code
) -> None:
    fake.install(monkeypatch, error)

    async def exercise() -> None:
        async with Client(sdk, mode="2026-07-28") as client:
            with pytest.raises(MCPError) as raised:
                await client.call_tool("bwave", {"extra_args": ["--help"]})
            assert raised.value.code == expected_code
            if expected_code == INTERNAL_ERROR:
                assert raised.value.message == "Internal server error"

    asyncio.run(exercise())


@pytest.mark.parametrize("case", ["boundary", "application"])
def test_layout_refusal_is_a_tool_error(tmp_path, monkeypatch, case) -> None:
    """A layout refusal reaches the agent as a tool error naming Doctor, not an internal error."""
    from booley.core.booley_layout import BooleyLayoutError

    if case == "boundary":
        directory = tmp_path / ".booley"
        directory.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(directory))
        server = _server(tmp_path, monkeypatch)
        # The layout turns old under the running server.
        (directory / ".runtime" / "sim-runs").mkdir(parents=True)
        expected = ".runtime/sim-runs/"
    else:
        monkeypatch.delenv("BOOLEY_DIR", raising=False)
        server = _server(tmp_path, monkeypatch)
        expected = "old layout"
        fake.install(monkeypatch, BooleyLayoutError("old layout; run `booley doctor`"))

    async def exercise() -> tuple[bool | None, str]:
        async with Client(server, mode="2026-07-28") as client:
            try:
                called = await client.call_tool("bwave", {"extra_args": ["--help"]})
            except MCPError as exc:
                return None, exc.message
            return called.is_error, called.content[0].text

    is_error, text = asyncio.run(exercise())
    assert is_error is True, text
    assert "booley doctor" in text and expected in text


_PARITY_INIT = {
    "protocolVersion": "2025-11-25",
    "capabilities": {},
    "clientInfo": {"name": "parity-client", "version": "1"},
}


async def _recv_wire_reply(
    out_lines: asyncio.Queue[str], server_task: asyncio.Task[None], timeout: float
) -> dict:
    get_task = asyncio.create_task(out_lines.get())
    try:
        done, _ = await asyncio.wait(
            {get_task, server_task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
        if not done:
            raise TimeoutError(f"stdio MCP server did not reply within {timeout}s")
        if server_task in done and get_task not in done:
            server_task.result()
            raise RuntimeError("stdio MCP server exited before replying")
        return json.loads(get_task.result())
    finally:
        if not get_task.done():
            get_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await get_task


async def _stdio_wire_calls(sdk, calls: list[dict]) -> list[dict]:
    in_lines: asyncio.Queue[str | None] = asyncio.Queue()
    out_lines: asyncio.Queue[str] = asyncio.Queue()
    timeout = hang_guard_s()

    class _Stdin:
        def __aiter__(self):
            return self

        async def __anext__(self) -> str:
            line = await in_lines.get()
            if line is None:
                raise StopAsyncIteration
            return line

    class _Stdout:
        async def write(self, data: str) -> None:
            await out_lines.put(data)

        async def flush(self) -> None:
            pass

    async def send(msg: dict) -> None:
        await in_lines.put(json.dumps(msg) + "\n")

    async with stdio_server(stdin=_Stdin(), stdout=_Stdout()) as (read_stream, write_stream):
        server_task = asyncio.create_task(
            sdk.run(read_stream, write_stream, sdk.create_initialization_options())
        )
        try:
            await send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": _PARITY_INIT})
            assert (await _recv_wire_reply(out_lines, server_task, timeout))["id"] == 1
            await send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            results = []
            for idx, params in enumerate(calls, start=2):
                await send({"jsonrpc": "2.0", "id": idx, "method": "tools/call", "params": params})
                reply = await _recv_wire_reply(out_lines, server_task, timeout)
                assert reply["id"] == idx
                results.append(reply["result"])
            await in_lines.put(None)
            await asyncio.wait_for(server_task, timeout=timeout)
            return results
        finally:
            if not server_task.done():
                in_lines.put_nowait(None)
                server_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait_for(server_task, timeout=timeout)


async def _http_wire_calls(sdk, catalog, calls: list[dict]) -> list[dict]:
    http = mcp_server._streamable_http_app(sdk, catalog)
    headers = {"accept": "application/json, text/event-stream"}
    async with (
        sdk.session_manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http), base_url="http://127.0.0.1", headers=headers
        ) as client,
    ):
        init = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": _PARITY_INIT},
        )
        assert init.status_code == 200, init.text
        client.headers["mcp-session-id"] = init.headers["mcp-session-id"]
        client.headers["mcp-protocol-version"] = "2025-11-25"
        await client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        results = []
        for idx, params in enumerate(calls, start=2):
            resp = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": idx, "method": "tools/call", "params": params},
            )
            assert resp.status_code == 200, resp.text
            results.append(resp.json()["result"])
        return results


def test_http_and_stdio_return_identical_text_and_structured_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2: HTTP and stdio transports return identical text, structuredContent, and isError."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.setenv("BOOLEY_MCP_DEVELOPER_AGENT", "1")
    reports = tmp_path / "runtime" / "flow-reports" / "sim" / "1"
    reports.mkdir(parents=True)
    report = {"flow": "sim", "target": "lite", "passed": True, "report_text": "RESULT: PASS"}
    (reports / "report.json").write_bytes(json.dumps(report).encode("utf-8"))
    (tmp_path / "runtime" / "flow-reports" / "sim.json").write_bytes(
        json.dumps(report).encode("utf-8")
    )

    review = {"mcp_tool": "reviewer", "run_id": "review-1", "passed": True}
    (tmp_path / "runtime" / "mcp-tool-reports").mkdir()
    (tmp_path / "runtime" / "mcp-tool-reports" / "reviewer.json").write_bytes(
        json.dumps(review).encode("utf-8")
    )
    job = jobrec.JobRecord("review-1", "reviewer", utc_now_rfc3339(), 60, status="done")
    job.exit_code, job.ended_at = 0, job.started_at
    jobrec.write_record(job, root=tmp_path / "runtime" / "jobs")

    calls = [
        {"name": "booley_report", "arguments": {"endpoint": "sim"}},
        {"name": "booley_report", "arguments": {"unexpected": 1}},
        {"name": "booley_poll", "arguments": {"run_id": "review-1"}},
    ]
    stdio_sdk, _ = _built(tmp_path, monkeypatch)
    stdio_results = asyncio.run(_stdio_wire_calls(stdio_sdk, calls))
    http_sdk, http_catalog = _built(tmp_path, monkeypatch)
    http_results = asyncio.run(_http_wire_calls(http_sdk, http_catalog, calls))

    assert http_results == stdio_results
    ok_result, err_result, poll_result = http_results
    assert ok_result["isError"] is False
    assert "RESULT: PASS" in ok_result["content"][0]["text"]
    assert "structuredContent" not in ok_result
    assert poll_result["structuredContent"] == {
        "text": [block["text"] for block in poll_result["content"]],
        "reports": [review],
        "passed": True,
    }
    assert err_result["isError"] is True
    assert err_result["content"][0]["text"].startswith("Invalid tool arguments at $")
    assert "structuredContent" not in err_result


def test_server_does_not_advertise_tool_list_changes(project_sdk) -> None:
    capabilities = project_sdk.get_capabilities()
    assert capabilities.tools is not None
    assert not capabilities.tools.list_changed, "MCP server must not advertise tools list changes"
