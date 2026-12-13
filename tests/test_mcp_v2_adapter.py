"""Real MCP 2.x coverage for Booley's transport adapter."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import Client, MCPError
from mcp.server.transport_security import TransportSecurityMiddleware
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS, CallToolRequestParams
from starlette.requests import Request

import tests.mcp_runner_fake as fake
from booley.mcp import _bootstrap
from booley.mcp import server as mcp_server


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


def test_context_free_application_call_translates_only_unexpected_errors() -> None:
    # Private seam: the SDK always supplies a request context and an observer; only a direct
    # call reaches the context-free arm.
    params = CallToolRequestParams(name="broken", arguments={})
    for error, code in (
        (MCPError(INVALID_PARAMS, "known"), INVALID_PARAMS),
        (RuntimeError("x"), INTERNAL_ERROR),
    ):

        async def call_tool(_name, _arguments, error=error):
            raise error

        with pytest.raises(MCPError) as raised:
            asyncio.run(
                mcp_server._call_application_tool(SimpleNamespace(call_tool=call_tool), params)
            )
        assert raised.value.code == code


def test_server_does_not_advertise_tool_list_changes(project_sdk) -> None:
    capabilities = project_sdk.get_capabilities()
    assert capabilities.tools is not None
    assert not capabilities.tools.list_changed, "MCP server must not advertise tools list changes"
