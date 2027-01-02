"""Leaf subprocess supervision and MCP result-encoding helpers."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.types import CallToolResult, TextContent

from booley.mcp import endpoint_process
from booley.mcp.report_encoding import ReportEncoder

logger = logging.getLogger(__name__)

REPORT_ENCODER = ReportEncoder()
structured_from_report = REPORT_ENCODER.structured_report
format_mcp_tool_result = REPORT_ENCODER.text_result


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
        watchdog_tick=endpoint_process.WATCHDOG_TICK_SECONDS,
        cancel_grace=endpoint_process.CANCEL_GRACE_SECONDS,
        stop_grace=stop_grace,
        log_path=log_path,
        cwd=cwd,
    )


def text_result(
    text: str, *, structured_content: dict[str, Any] | None = None, is_error: bool = False
) -> CallToolResult:
    """Return one text MCP CallToolResult."""
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=structured_content,
        is_error=is_error,
    )


def error_result(message: str) -> CallToolResult:
    """Return one caller-visible MCP error without raising a protocol error."""
    return text_result(message, is_error=True)


def with_structured_report(
    content: list[TextContent], report: dict[str, Any] | None, *, is_error: bool = False
) -> CallToolResult:
    """Attach *report* as structuredContent when possible, keeping the text blocks intact.

    A client may show the model only ``structuredContent``, so structured output must carry
    the text too: ``mirror_text`` copies every text block into its leading ``text`` field
    once the response is final (``_bootstrap.call_registered_tool``). A finished Flow result passes no report.
    """
    return CallToolResult(
        content=list(content), structured_content=structured_from_report(report), is_error=is_error
    )


def prepend_text_block(result: CallToolResult, block: TextContent) -> CallToolResult:
    """Prepend one text block while retaining structured content and error disposition."""
    return result.model_copy(update={"content": [block, *result.content]})


def frame_content(result: CallToolResult, head: str, tail: str) -> CallToolResult:
    """Surround a result with text blocks, keeping its structured content and error flag."""
    blocks = [TextContent(type="text", text=head), *result.content]
    if tail:
        blocks.append(TextContent(type="text", text=tail))
    return result.model_copy(update={"content": blocks})


def mirror_text(result: CallToolResult) -> CallToolResult:
    """Copy every text block of a result with structured content into that content."""
    if result.structured_content is None:
        return result
    texts = [block.text for block in result.content if isinstance(block, TextContent)]
    return result.model_copy(
        update={"structured_content": REPORT_ENCODER.mirror_text(texts, result.structured_content)}
    )
