"""A call without ``work_dir`` runs in the checkout its calling agent works in (#2606)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import TextContent

from booley.mcp import _bootstrap, _endpoint_dispatch, server
from booley.mcp.application import McpApplication, McpDispatchResult, McpRequestContext
from tests.conftest import symlink_or_skip
from tests.git_support import git

CHECKOUT_HEADER = "X-Booley-Checkout"  # The header contract, not the constant under test.


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Two repositories, each with a linked worktree; the server runs in ``main``."""
    paths: dict[str, Path] = {}
    for name in ("main", "other"):
        root = tmp_path / name
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        git(root, "commit", "-q", "--allow-empty", "-m", "base")
        linked = tmp_path / f"{name}-wt"
        git(root, "worktree", "add", "-q", "-b", f"{name}-work", str(linked))
        paths[name], paths[f"{name}_wt"] = root.resolve(), linked.resolve()
    (paths["main_wt"] / "sub").mkdir()
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(paths["main"])
    return SimpleNamespace(
        **paths, sub=paths["main_wt"] / "sub", elsewhere=(tmp_path / "elsewhere").resolve()
    )


def request_with(**headers: str) -> Any:
    """A request carrying *headers*, keyed by header name with ``_`` for ``-``."""
    from starlette.requests import Request

    raw = [
        (key.replace("_", "-").lower().encode(), value.encode()) for key, value in headers.items()
    ]
    return Request({"type": "http", "headers": raw})


def checkout_request(value: str | Path) -> Any:
    return request_with(**{CHECKOUT_HEADER.replace("-", "_"): str(value)})


# --- Which checkout: the routing rule -------------------------------------------------


def test_claude_checkout_header_routes_like_the_callers_cwd(
    tmp_path: Path, repos: SimpleNamespace
) -> None:
    from booley.mcp import caller_checkout

    symlink_to_worktree, symlink_to_main = tmp_path / "wt-link", tmp_path / "main-link"
    symlink_or_skip(symlink_to_worktree, repos.main_wt)
    symlink_or_skip(symlink_to_main, repos.main)
    (tmp_path / "file").write_bytes(b"")
    declared = {
        "linked-worktree": repos.main_wt,
        "symlink-to-worktree": symlink_to_worktree,
        "main-checkout": repos.main,
        "symlink-to-main": symlink_to_main,
        "worktree-subdirectory": repos.sub,
        "unrelated-dir": repos.elsewhere,
        "other-repo-worktree": repos.other_wt,
        "unexpanded": "${PWD}",
        "empty": "",
        "regular-file": tmp_path / "file",
        "nonexistent": tmp_path / "missing",
    }
    routed = {
        case: caller_checkout.caller_checkout(
            checkout_request(value), client_name="claude-code", metadata={}
        ).checkout
        for case, value in declared.items()
    }
    # Only a linked worktree's own root routes, however spelled; every other case
    # keeps the server cwd.
    expected = dict.fromkeys(declared) | {
        "linked-worktree": repos.main_wt,
        "symlink-to-worktree": repos.main_wt,
    }
    assert routed == expected
    # No header, no request: the server cwd.
    no_header = request_with(other="x")
    for request in (None, no_header):
        result = caller_checkout.caller_checkout(request, client_name="claude-code", metadata={})
        assert result == caller_checkout.CallerCheckout(None)
    # The header never routes Codex, which is identified by its metadata.
    codex = caller_checkout.caller_checkout(
        checkout_request(repos.main_wt), client_name="codex-mcp-client", metadata={}
    )
    assert codex.checkout is None and codex.refusal == caller_checkout.NO_WORKSPACE_REFUSAL


def test_server_inside_a_linked_worktree_routes_only_to_other_worktrees(
    tmp_path: Path, repos: SimpleNamespace
) -> None:
    from booley.mcp import caller_checkout

    sibling = tmp_path / "sibling"
    git(repos.main, "worktree", "add", "-q", "-b", "sibling-work", str(sibling))
    assert caller_checkout.routable_checkout(repos.main_wt, server_cwd=repos.main_wt) is None
    routed = caller_checkout.routable_checkout(sibling.resolve(), server_cwd=repos.main_wt)
    assert routed == sibling.resolve()


def test_server_outside_git_never_routes(repos: SimpleNamespace) -> None:
    from booley.mcp import caller_checkout

    assert caller_checkout.routable_checkout(repos.main_wt, server_cwd=repos.elsewhere) is None


def test_caller_checkout_falls_back_to_the_server_cwd_on_unreadable_state(
    repos: SimpleNamespace,
) -> None:
    from booley.mcp import caller_checkout

    # A malformed Git marker is unreadable metadata, not a reason to fail the call.
    marker = repos.main_wt / ".git"
    marker.unlink()  # Git may mark the file hidden on Windows, which forbids truncating it.
    marker.write_text("not a pointer\n")
    result = caller_checkout.caller_checkout(
        checkout_request(repos.main_wt), client_name="claude-code", metadata={}
    )
    assert result == caller_checkout.CallerCheckout(None)
    # The same unreadable workspace is not a missing one: Codex keeps the server cwd.
    workspace = {"x-codex-turn-metadata": {"workspaces": {str(repos.main_wt): {}}}}
    codex = caller_checkout.caller_checkout(None, client_name="codex", metadata=workspace)
    assert codex.checkout is None and codex.refusal is None


def test_codex_workspace_with_an_unreadable_git_marker_does_not_hide_a_later_worktree(
    tmp_path: Path, repos: SimpleNamespace
) -> None:
    from booley.mcp import caller_checkout

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / ".git").write_bytes(b"not a gitdir marker\n")
    metadata = {"x-codex-turn-metadata": {"workspaces": {str(broken): {}, str(repos.main_wt): {}}}}

    result = caller_checkout.caller_checkout(None, client_name="codex", metadata=metadata)

    assert result.checkout == repos.main_wt and result.refusal is None


# --- Routing the call: work_dir injection ---------------------------------------------


def capturing_application(*schemas: dict[str, Any]) -> tuple[McpApplication, list[dict[str, Any]]]:
    """An application whose tools record the arguments they are dispatched with."""
    seen: list[dict[str, Any]] = []

    async def dispatch(_name: str, arguments: dict[str, Any], *_rest: Any) -> McpDispatchResult:
        seen.append(arguments)
        return McpDispatchResult([TextContent(type="text", text="ran")], False)

    application = McpApplication(
        [{"name": f"tool{number}", "schema": schema} for number, schema in enumerate(schemas)],
        dispatch=dispatch,
        request_dispatch=dispatch,
        canonicalize=lambda name: name,
        on_discovery_error=lambda _: None,
    )
    return application, seen


@pytest.mark.asyncio
async def test_explicit_work_dir_and_tools_without_work_dir_are_never_rewritten(
    repos: SimpleNamespace,
) -> None:
    with_work_dir = {
        "type": "object",
        "properties": {"work_dir": {"type": "string"}},
        "additionalProperties": False,
    }
    without = {"type": "object", "properties": {}, "additionalProperties": False}
    required = {**with_work_dir, "required": ["work_dir"]}
    application, seen = capturing_application(with_work_dir, without, required)
    context = McpRequestContext(checkout=repos.main_wt)

    await application.call_tool("tool0", {"work_dir": "/explicit"}, request_context=context)
    await application.call_tool("tool0", {}, request_context=context)
    await application.call_tool("tool0", {"work_dir": ""}, request_context=context)
    await application.call_tool("tool0", {}, request_context=McpRequestContext())
    await application.call_tool("tool1", {}, request_context=context)
    assert seen == [
        {"work_dir": "/explicit"},
        {"work_dir": str(repos.main_wt)},
        {"work_dir": str(repos.main_wt)},
        {},
        {},
    ]
    # Validation runs first, so a required work_dir stays required.
    refused = await application.call_tool("tool2", {}, request_context=context)
    assert refused.is_error and len(seen) == 5


CUSTOM_DEFINITION = {
    "name": "utility_custom",
    "description": "Project-defined",
    "schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "module": "utility_custom",
    "is_custom": True,
    "custom_path": "utility_custom.py",
    "default_timeout": 60,
}


@pytest.mark.asyncio
async def test_routed_caller_is_refused_by_an_endpoint_without_work_dir(
    repos: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = AsyncMock(return_value=(0, "done", "", False))
    monkeypatch.setattr(_endpoint_dispatch, "run_inline_endpoint", runner)
    application = _bootstrap.build_mcp_application(
        [CUSTOM_DEFINITION], [], server._McpLifetime(None, None)
    )
    routed = McpRequestContext(checkout=repos.main_wt)
    refused = await application.call_tool("utility_custom", {}, request_context=routed)
    assert refused.is_error
    assert "must declare `work_dir`" in refused.content[0].text
    runner.assert_not_awaited()
    # A caller that is not routed runs it on the server cwd as before.
    ran = await application.call_tool("utility_custom", {}, request_context=McpRequestContext())
    assert not ran.is_error
    runner.assert_awaited_once()


# --- The SDK boundary, end to end -----------------------------------------------------


@contextlib.asynccontextmanager
async def sdk_calls(
    application: McpApplication, client_name: str = "claude-code"
) -> AsyncIterator[Callable[..., Awaitable[httpx.Response]]]:
    """Real stateful SDK HTTP transport; ``call(tool, arguments)`` posts one request."""
    sdk = server._build_sdk_server(application, server._McpLifetime(None, None))
    http = sdk.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    headers = {"accept": "application/json, text/event-stream"}
    async with (
        sdk.session_manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http), base_url="http://localhost", headers=headers
        ) as client,
    ):
        initialize = {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": client_name, "version": "1"},
        }
        response = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": initialize}
        )
        client.headers["mcp-session-id"] = response.headers["mcp-session-id"]
        client.headers["mcp-protocol-version"] = "2025-11-25"
        await client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        numbers = iter(range(2, 1000))

        async def call(
            tool: str,
            arguments: dict[str, Any],
            meta: dict[str, Any] | None = None,
            *,
            checkout: Path | str | None = None,
        ) -> httpx.Response:
            body = {"name": tool, "arguments": arguments} | ({"_meta": meta} if meta else {})
            sent = {} if checkout is None else {CHECKOUT_HEADER: str(checkout)}
            return await client.post(
                "/mcp",
                headers=sent,
                json={
                    "jsonrpc": "2.0",
                    "id": next(numbers),
                    "method": "tools/call",
                    "params": body,
                },
            )

        yield call


LINT_DEFINITION = {
    "name": "lint",
    "description": "Run lint",
    "schema": {
        "type": "object",
        "properties": {"work_dir": {"type": "string"}},
        "additionalProperties": False,
    },
    "module": "flow",
    "module_path": "booley.flows.lint.flow",
    "is_flow": True,
    "is_custom": False,
    "is_specialist": False,
    "default_timeout": 60,
}


@pytest.mark.asyncio
async def test_flow_call_without_work_dir_runs_on_the_callers_worktree(
    repos: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = AsyncMock(return_value=(0, "done", "", False))
    monkeypatch.setattr(_endpoint_dispatch, "run_inline_endpoint", runner)
    application = _bootstrap.build_mcp_application(
        [LINT_DEFINITION], [], server._McpLifetime(None, None)
    )
    async with sdk_calls(application) as call:
        routed = await call("lint", {}, checkout=repos.main_wt)
        main_checkout = await call("lint", {}, checkout=repos.main)
        unexpanded = await call("lint", {}, checkout="${PWD}")
        no_header = await call("lint", {})
        explicit = await call("lint", {"work_dir": str(repos.other_wt)}, checkout=repos.main_wt)
    responses = (routed, main_checkout, unexpanded, no_header, explicit)
    assert all(response.status_code == 200 for response in responses)
    commands = [item.args[1] for item in runner.await_args_list]
    assert commands[0][-2:] == ["--work-dir", str(repos.main_wt)]
    # A main-checkout, unexpanded or missing header is the server cwd: no checkout is named.
    assert all("--work-dir" not in command for command in commands[1:4])
    # An explicit work_dir wins over the header.
    assert commands[4][-2:] == ["--work-dir", str(repos.other_wt)]


@pytest.mark.asyncio
async def test_codex_call_routes_by_the_workspace_in_its_turn_metadata(
    repos: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = AsyncMock(return_value=(0, "done", "", False))
    monkeypatch.setattr(_endpoint_dispatch, "run_inline_endpoint", runner)
    application = _bootstrap.build_mcp_application(
        [LINT_DEFINITION, CUSTOM_DEFINITION], [], server._McpLifetime(None, None)
    )

    # The shared app-server's own cwd names no thread, so only the metadata can route.
    def turn(*roots: Path) -> dict[str, Any]:
        return {"x-codex-turn-metadata": {"workspaces": {str(root): {} for root in roots}}}

    async with sdk_calls(application, "codex-mcp-client") as call:
        results = [
            (await call(tool, arguments, meta)).json()["result"]
            for tool, arguments, meta in [
                ("lint", {}, turn(repos.main_wt)),
                ("lint", {}, turn(repos.main)),
                ("lint", {}, turn(repos.elsewhere)),
                ("lint", {}, turn(repos.main, repos.other_wt, repos.main_wt)),
                ("lint", {}, {"x-codex-turn-metadata": {}}),
                ("lint", {"work_dir": str(repos.other_wt)}, {"x-codex-turn-metadata": {}}),
                ("utility_custom", {}, turn(repos.main_wt)),
            ]
        ]
    commands = [item.args[1] for item in runner.await_args_list]
    routed = [command[-1] if "--work-dir" in command else None for command in commands]
    assert routed == [str(repos.main_wt), None, None, str(repos.main_wt), str(repos.other_wt)]
    assert [result["isError"] for result in results] == [False] * 4 + [True, False, True]
    assert "Retry the call" in results[4]["content"][0]["text"]
    assert "must declare `work_dir`" in results[6]["content"][0]["text"]
    # A checkout header never routes Codex: its metadata does.
    from booley.mcp import caller_checkout

    request = request_with(x_booley_checkout=str(repos.main_wt))
    header_only = caller_checkout.caller_checkout(request, client_name="codex", metadata={})
    assert header_only.checkout is None and header_only.refusal is not None


@pytest.mark.asyncio
async def test_status_card_names_the_routed_checkout(
    repos: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    common = repos.main / ".booley"
    common.mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(common))
    monkeypatch.setenv("BOOLEY_MCP_DEVELOPER_AGENT", "1")
    application = _bootstrap.build_mcp_application([], [], server._McpLifetime(None, None))
    cards: dict[str, str] = {}
    async with sdk_calls(application) as call:
        for name, checkout in (("main", repos.main), ("worktree", repos.main_wt)):
            response = await call("booley_status", {}, checkout=checkout)
            assert response.status_code == 200, response.text
            cards[name] = response.json()["result"]["content"][0]["text"]
    assert "Session:" not in cards["main"] + cards["worktree"]
    assert f"Branch: main\nCheckout: {repos.main} (main checkout)\n" in cards["main"]
    assert f"Branch: main-work\nCheckout: {repos.main_wt} (worktree)\n" in cards["worktree"]


@pytest.mark.asyncio
async def test_boundary_lookup_failure_degrades_to_the_server_cwd(
    repos: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    application, seen = capturing_application(LINT_DEFINITION["schema"])

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("lookup exploded")

    from booley.mcp import caller_checkout

    async with sdk_calls(application) as call:
        # No input makes the resolver raise, so only a patched failure reaches the fallback.
        monkeypatch.setattr(caller_checkout, "caller_checkout", broken)
        response = await call("tool0", {}, checkout=repos.main_wt)
    assert response.status_code == 200, response.text
    assert seen == [{}]
