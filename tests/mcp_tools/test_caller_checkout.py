"""A call without ``work_dir`` runs in the checkout its calling agent works in (#2606)."""

from __future__ import annotations

import argparse
import contextlib
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, Tool

from booley.mcp import _bootstrap, _endpoint_dispatch, server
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


def capturing_dispatcher(
    *schemas: dict[str, Any],
) -> tuple[list[Tool], _bootstrap.ToolInvoker, list[dict[str, Any]]]:
    """Registered tools and a dispatcher that records the arguments they receive."""
    seen: list[dict[str, Any]] = []

    async def dispatch(_name: str, arguments: dict[str, Any], *_rest: Any) -> CallToolResult:
        seen.append(arguments)
        return CallToolResult(content=[TextContent(type="text", text="ran")], is_error=False)

    tools = _bootstrap.register_tools(
        [{"name": f"tool{number}", "schema": schema} for number, schema in enumerate(schemas)],
        on_discovery_error=lambda _: None,
    )

    async def call_tool(
        name: str, arguments: dict[str, Any], checkout: Path | None = None, agent: Any = None
    ) -> Any:
        return await _bootstrap.call_registered_tool(
            tools, name, arguments, dispatch=dispatch, checkout=checkout, agent=agent
        )

    return [entry.tool for entry in tools.values()], call_tool, seen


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
    _tools, call_tool, seen = capturing_dispatcher(with_work_dir, without, required)

    await call_tool("tool0", {"work_dir": "/explicit"}, repos.main_wt, None)
    await call_tool("tool0", {}, repos.main_wt, None)
    await call_tool("tool0", {"work_dir": ""}, repos.main_wt, None)
    await call_tool("tool0", {}, None, None)
    await call_tool("tool1", {}, repos.main_wt, None)
    assert seen == [
        {"work_dir": "/explicit"},
        {"work_dir": str(repos.main_wt)},
        {"work_dir": str(repos.main_wt)},
        {},
        {},
    ]
    # Validation runs first, so a required work_dir stays required.
    refused = await call_tool("tool2", {}, repos.main_wt, None)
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
    _tools, call_tool = _bootstrap.build_mcp_dispatch(
        [CUSTOM_DEFINITION], [], server._McpLifetime(None, None)
    )
    refused = await call_tool("utility_custom", {}, repos.main_wt, None)
    assert refused.is_error
    assert "must declare `work_dir`" in refused.content[0].text
    runner.assert_not_awaited()
    # A caller that is not routed runs it on the server cwd as before.
    ran = await call_tool("utility_custom", {}, None, None)
    assert not ran.is_error
    runner.assert_awaited_once()


# --- The SDK boundary, end to end -----------------------------------------------------


@contextlib.asynccontextmanager
async def sdk_calls(
    tools: list[Tool], call_tool: _bootstrap.ToolInvoker, client_name: str = "claude-code"
) -> AsyncIterator[Callable[..., Awaitable[httpx.Response]]]:
    """Real stateful SDK HTTP transport; ``call(tool, arguments)`` posts one request."""
    sdk = server._build_sdk_server(tools, call_tool, server._McpLifetime(None, None))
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
    tools, call_tool = _bootstrap.build_mcp_dispatch(
        [LINT_DEFINITION], [], server._McpLifetime(None, None)
    )
    async with sdk_calls(tools, call_tool) as call:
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
    tools, call_tool = _bootstrap.build_mcp_dispatch(
        [LINT_DEFINITION, CUSTOM_DEFINITION], [], server._McpLifetime(None, None)
    )

    # The shared app-server's own cwd names no thread, so only the metadata can route.
    def turn(*roots: Path) -> dict[str, Any]:
        return {"x-codex-turn-metadata": {"workspaces": {str(root): {} for root in roots}}}

    async with sdk_calls(tools, call_tool, "codex-mcp-client") as call:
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
    tools, call_tool = _bootstrap.build_mcp_dispatch([], [], server._McpLifetime(None, None))
    cards: dict[str, str] = {}
    async with sdk_calls(tools, call_tool) as call:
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
    tools, call_tool, seen = capturing_dispatcher(LINT_DEFINITION["schema"])

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("lookup exploded")

    from booley.mcp import caller_checkout

    async with sdk_calls(tools, call_tool) as call:
        # No input makes the resolver raise, so only a patched failure reaches the fallback.
        monkeypatch.setattr(caller_checkout, "caller_checkout", broken)
        response = await call("tool0", {}, checkout=repos.main_wt)
    assert response.status_code == 200, response.text
    assert seen == [{}]


# --- A linked worktree that was never prepared ----------------------------------------


@contextlib.asynccontextmanager
async def tool_texts(
    repos: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Callable[[Path], Awaitable[list[list[str]]]]]:
    """``texts(checkout)``: what status, a routed call and a ``work_dir`` call answer there."""
    monkeypatch.setenv("BOOLEY_DIR", str(repos.main / ".booley"))
    monkeypatch.setenv("BOOLEY_MCP_DEVELOPER_AGENT", "1")
    tools, call_tool = _bootstrap.build_mcp_dispatch([], [], server._McpLifetime(None, None))
    async with sdk_calls(tools, call_tool) as call:

        async def texts(checkout: Path) -> list[list[str]]:
            answers = [
                await call("booley_status", {}, checkout=checkout),
                await call("booley_targets", {}, checkout=checkout),
                await call("booley_targets", {"work_dir": str(checkout)}),
            ]
            return [
                [block["text"] for block in answer.json()["result"]["content"]]
                for answer in answers
            ]

        yield texts


def assert_warned(answers: list[list[str]], worktree: Path) -> None:
    warning = (
        f"WARNING: worktree {worktree} is not prepared. "
        "Run `booley worktree prepare` in it before other work."
    )
    status, *others = answers
    assert f"(worktree)\n{warning}\n" in status[0]
    for first, result in others:
        assert first == warning
        assert '"cores"' in result


def assert_not_warned(answers: list[list[str]]) -> None:
    assert [len(answer) for answer in answers] == [1, 1, 1]
    assert "not prepared" not in str(answers)


@pytest.mark.asyncio
@pytest.mark.parametrize("tracked", [True, False], ids=["tracked", "untracked"])
async def test_tools_warn_until_the_last_prepare_of_the_worktree_succeeded(
    repos: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracked: bool
) -> None:
    from booley.harness import worktree_cmd
    from booley.runtime.worktrees import prepare_worktree, rollback_prepared_worktree

    hook = repos.main / ".booley/config/hooks/post-setup.py"
    hook.parent.mkdir(parents=True)
    broken = tmp_path / "broken"
    hook.write_text(f"import pathlib, sys\nsys.exit(pathlib.Path({str(broken)!r}).exists())\n")
    if tracked:
        git(repos.main, "add", ".booley")
        git(repos.main, "commit", "-q", "-m", "track")
    worktree, nested = tmp_path.resolve() / "fresh", tmp_path.resolve() / "from-prepared"
    git(repos.main, "worktree", "add", "-q", "-b", "fresh", str(worktree))

    def prepare() -> int:
        return worktree_cmd.run(argparse.Namespace(path=worktree), worktree)

    async with tool_texts(repos, monkeypatch) as texts:
        assert_warned(await texts(worktree), worktree)
        for hook_fails in (True, False, True, False):
            broken.touch() if hook_fails else broken.unlink()
            assert prepare() == int(hook_fails)
            if hook_fails:
                assert_warned(await texts(worktree), worktree)
            else:
                assert_not_warned(await texts(worktree))
        # A run still in its hook, or killed there; then its hook fails after another run's success.
        running = prepare_worktree(worktree)
        assert running is not None
        assert_warned(await texts(worktree), worktree)
        assert prepare() == 0
        assert_not_warned(await texts(worktree))
        rollback_prepared_worktree(running)
        assert_warned(await texts(worktree), worktree)
        assert prepare() == 0
        # Git copies the prepared worktree's own settings to one added from inside it.
        git(worktree, "worktree", "add", "-q", "-b", "nested", str(nested))
        assert_warned(await texts(nested), nested)


def test_finishing_a_prepare_waits_for_the_worktree_mutation_lock(
    repos: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.core.worktree_lock import worktree_mutation_lock
    from booley.runtime.worktrees import prepare_worktree

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    (repos.main / ".booley").mkdir()
    prepared = prepare_worktree(repos.main_wt)
    assert prepared is not None
    marker = prepared.git_dir / "booley-prepare-unfinished"
    finisher = threading.Thread(target=prepared.finish)
    with worktree_mutation_lock(repos.main):  # a rollback in progress
        finisher.start()
        finisher.join(0.3)
        assert finisher.is_alive()
        assert marker.exists()
    finisher.join(10)
    assert not marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["main", "other-project", "unreadable", "earlier-release"])
async def test_tools_do_not_warn_without_an_unprepared_worktree_of_the_project(
    repos: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    for root in (repos.main, repos.other, repos.main_wt):
        (root / ".booley").mkdir()
    checkout = {"main": repos.main, "other-project": repos.other_wt}.get(case, repos.main_wt)
    if case == "unreadable":
        (repos.main / ".git/worktrees/main-wt/config.worktree").write_text("[broken\n")
    if case == "earlier-release":  # The setting every release's prepare leaves, and no more.
        git(repos.main, "config", "extensions.worktreeConfig", "true")
        git(repos.main_wt, "config", "--worktree", "core.worktree", str(repos.main_wt))

    async with tool_texts(repos, monkeypatch) as texts:
        assert_not_warned(await texts(checkout))
