"""Per-message header reads through the real stateful SDK transport."""

from types import SimpleNamespace

import httpx
import pytest
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent

from booley.mcp import _bootstrap, server

T3_THREAD_HEADER = "X-Booley-T3-Thread"  # The header contract, not the constant under test.


def _thread(agent):
    return None if agent is None else agent.thread


@pytest.mark.asyncio
@pytest.mark.parametrize("stateless", [False, True])
async def test_each_http_post_uses_its_own_thread_header_in_one_sdk_session(tmp_path, stateless):
    seen = []

    async def dispatch(_name, _arguments, _source, _checkout, agent):
        seen.append(_thread(agent))
        return CallToolResult(content=[TextContent(type="text", text="ready")], is_error=False)

    tools = _bootstrap.register_tools(
        [{"name": "probe", "schema": {"type": "object"}}], on_discovery_error=lambda _: None
    )

    async def call_tool(name, arguments, checkout=None, agent=None):
        return await _bootstrap.call_registered_tool(
            tools, name, arguments, dispatch=dispatch, checkout=checkout, agent=agent
        )

    lifetime = SimpleNamespace(
        mark_activity=lambda: None,
        mark_mcp_endpoint_start=lambda: None,
        mark_mcp_endpoint_end=lambda: None,
    )
    sdk = server._build_sdk_server([entry.tool for entry in tools.values()], call_tool, lifetime)
    http = sdk.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=stateless,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    headers = {"accept": "application/json, text/event-stream"}
    async with (
        sdk.session_manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http), base_url="http://localhost", headers=headers
        ) as client,
    ):
        response = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "claude-code", "version": "1"},
                },
            },
        )
        assert response.status_code == 200, response.text
        session_id = response.headers.get("mcp-session-id")
        if session_id:
            client.headers["mcp-session-id"] = session_id
        client.headers["mcp-protocol-version"] = "2025-11-25"
        await client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        for number, thread in enumerate(("t3-a", "t3-b"), 2):
            response = await client.post(
                "/mcp",
                headers={T3_THREAD_HEADER: thread},
                json={
                    "jsonrpc": "2.0",
                    "id": number,
                    "method": "tools/call",
                    "params": {"name": "probe", "arguments": {"work_dir": str(tmp_path)}},
                },
            )
            assert response.status_code == 200, response.text
    assert seen == ([None, None] if stateless else ["t3-a", "t3-b"])


@pytest.mark.asyncio
async def test_reused_sdk_handler_task_reads_message_request_not_inherited_header(tmp_path):
    import asyncio

    from mcp.server.context import ServerRequestContext
    from mcp.shared.message import ServerMessageMetadata
    from mcp.types import CallToolRequestParams
    from starlette.requests import Request

    queue = asyncio.Queue()
    session = SimpleNamespace(
        client_params=SimpleNamespace(client_info=SimpleNamespace(name="claude-code")),
        client_capabilities=None,
    )
    seen = []

    async def worker():
        for _ in range(2):
            metadata = await queue.get()
            ctx = ServerRequestContext(
                session=session,
                lifespan_context={},
                protocol_version="2025-11-25",
                method="tools/call",
                request=metadata.request_context,
            )
            params = CallToolRequestParams(name="probe", arguments={"work_dir": str(tmp_path)})
            seen.append(_thread(server._agent_thread(ctx, params)))

    task = None

    async def downstream(scope, _receive, _send):
        nonlocal task
        if task is None:
            task = asyncio.create_task(worker())
        await queue.put(ServerMessageMetadata(request_context=Request(scope)))

    for thread in ("t3-a", "t3-b"):
        await downstream(
            {"type": "http", "headers": [(T3_THREAD_HEADER.lower().encode(), thread.encode())]},
            None,
            None,
        )
    await task
    assert seen == ["t3-a", "t3-b"]
