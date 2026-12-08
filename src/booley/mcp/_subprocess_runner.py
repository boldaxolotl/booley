"""Leaf subprocess supervision and MCP result-encoding helpers."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from mcp.types import TextContent

from booley.mcp import endpoint_process
from booley.mcp.application import McpDispatchResult
from booley.mcp.report_encoding import ReportEncoder

logger = logging.getLogger(__name__)

REPORT_ENCODER = ReportEncoder()
structured_from_report = REPORT_ENCODER.structured_report
format_mcp_tool_result = REPORT_ENCODER.text_result

# One MCP tool call's MCP payload: plain text blocks, or the SDK's combination
# form ``(blocks, structured_dict)``, which attaches ``structuredContent`` to
# the CallToolResult while keeping the text blocks exactly as they were
# (mcp 1.28 ``CombinationContent``). No MCP tool declares an ``outputSchema``,
# so the SDK performs no output validation on the attached dict — a tuple
# return without a schema is explicitly supported.
McpRawContent = list[TextContent] | tuple[list[TextContent], dict[str, Any]]
McpToolContent = McpRawContent | McpDispatchResult


def env_timeout_seconds(name: str, default: float | None) -> float | None:
    """Read a timeout env var; non-positive values disable that timeout."""
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Ignoring invalid %s=%r", name, raw)
        return default
    if value <= 0:
        return None
    return value


async def run_subprocess(
    cmd: list[str],
    *,
    timeout: int = 600,
    on_spawn: Callable[[int], None] | None = None,
    env: dict[str, str] | None = None,
    is_queued: Callable[[], bool] | None = None,
    on_first_active: Callable[[], None] | None = None,
    is_requeued: Callable[[], bool] | None = None,
    stop_grace: float | None = None,
    log_path: Path | None = None,
    cwd: Path | None = None,
) -> tuple[int, str, str, bool]:
    """Delegate process supervision with adapter-configured diagnostic timings."""
    return await endpoint_process.run_subprocess(
        cmd,
        timeout=timeout,
        on_spawn=on_spawn,
        env=env,
        is_queued=is_queued,
        on_first_active=on_first_active,
        is_requeued=is_requeued,
        watchdog_tick=endpoint_process.WATCHDOG_TICK_SECONDS,
        cancel_grace=endpoint_process.CANCEL_GRACE_SECONDS,
        stop_grace=stop_grace,
        log_path=log_path,
        cwd=cwd,
    )


def dispatch_result(content: McpRawContent, *, is_error: bool) -> McpToolContent:
    """Attach an explicit MCP error disposition to existing result content."""
    if not is_error:
        return content
    return McpDispatchResult(value=content, is_error=True)


def error_result(message: str) -> McpDispatchResult:
    """Return one caller-visible MCP error without raising a protocol error."""
    return McpDispatchResult(value=[TextContent(type="text", text=message)], is_error=True)


def with_structured_report(
    content: list[TextContent], report: dict[str, Any] | None
) -> McpRawContent:
    """Attach *report* as structuredContent when possible, else pass through.

    The text blocks are returned untouched either way — structured output is
    additive, never a substitute for the card the agent already parses.
    """
    structured = structured_from_report(report)
    if structured is None:
        return content
    return content, structured


def prepend_health_block(content: object, block: TextContent) -> McpRawContent:
    """Prepend one health block while retaining optional structured content."""
    if isinstance(content, tuple):
        blocks, structured = content
        return [block, *blocks], structured
    if not isinstance(content, list):
        raise TypeError("MCP tool returned content that is not a list")
    return [block, *content]


def frame_content(content: McpToolContent, head: str, tail: str) -> McpToolContent:
    """Surround a result with text blocks, keeping its structured content and error flag."""
    payload = content.value if isinstance(content, McpDispatchResult) else content
    payload = prepend_health_block(payload, TextContent(type="text", text=head))
    if tail:
        blocks, structured = payload if isinstance(payload, tuple) else (payload, None)
        blocks = [*blocks, TextContent(type="text", text=tail)]
        payload = blocks if structured is None else (blocks, structured)
    return replace(content, value=payload) if isinstance(content, McpDispatchResult) else payload
