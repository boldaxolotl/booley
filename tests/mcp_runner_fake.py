"""The one fake of the Booley MCP server's endpoint child process, and the dispatcher it serves."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolResult

from booley.mcp import _bootstrap, catalog, server
from booley.mcp.agent_thread import AgentThread
from booley.mcp.registry import discover_mcp_tools


@dataclass
class RunnerCall:
    cmd: list[str]
    kwargs: dict[str, Any]


def install(
    monkeypatch: pytest.MonkeyPatch,
    answer: Any = (0, "ok", "", False),
    *,
    pid: int | None = None,
    started: asyncio.Event | None = None,
    gate: asyncio.Event | None = None,
) -> list[RunnerCall]:
    """Replace the server's child-process runner; record each call; answer it.

    Each given step runs in order: report *pid* through ``on_spawn``, set *started*,
    wait for *gate*. Then *answer*: a result tuple, an exception to raise, or an async
    callable ``(cmd, **kwargs) -> tuple`` (a child that writes a report, routes by command).
    """
    calls: list[RunnerCall] = []

    async def run(cmd: list[str], **kwargs: Any) -> tuple[int, str, str, bool]:
        calls.append(RunnerCall(list(cmd), kwargs))
        if pid is not None:
            kwargs["on_spawn"](pid)
        if started is not None:
            started.set()
        if gate is not None:
            await gate.wait()
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            return await answer(cmd, **kwargs)
        return answer

    from booley.mcp import _subprocess_runner

    # Boundary patch: `run_subprocess` is the one function that starts an endpoint child.
    monkeypatch.setattr(_subprocess_runner, "run_subprocess", run)
    return calls


def dispatcher(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    definitions: Sequence[dict[str, Any]] | None = None,
) -> _bootstrap.ToolInvoker:
    """The in-process MCP dispatcher over the real catalog (or *definitions*).

    Developer exposure; Job records and reports land under *tmp_path*.
    """
    for name in ("BOOLEY_NESTED_AGENT", "BOOLEY_NESTED_MCP_TOOLS", "BOOLEY_MCP_TOOLS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("BOOLEY_STATE_FILE", raising=False)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.setenv("BOOLEY_MCP_DEVELOPER_AGENT", "1")
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("BOOLEY_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.chdir(tmp_path)
    if definitions is None:
        definitions, errors = catalog.discover_builtin_definitions(
            discover_mcp_tools(), catalog.Exposure.from_mapping(os.environ)
        )
        assert errors == []

    # Private seam: no public constructor builds the dispatcher without serving it;
    # `main()` serves stdio or HTTP until the client leaves.
    _tools, call_tool = _bootstrap.build_mcp_dispatch(
        list(definitions), [], server._McpLifetime(None, None)
    )
    return call_tool


def call(
    call_tool: _bootstrap.ToolInvoker,
    name: str,
    arguments: dict[str, Any],
    *,
    checkout: Path | None = None,
    agent: AgentThread | None = None,
) -> CallToolResult:
    return asyncio.run(call_tool(name, arguments, checkout, agent))


def model_view(result: CallToolResult) -> str:
    """What a client that shows only ``structuredContent`` when present shows the model."""
    if result.structured_content is not None:
        return json.dumps(result.structured_content)
    return "\n".join(block.text for block in result.content if block.type == "text")
