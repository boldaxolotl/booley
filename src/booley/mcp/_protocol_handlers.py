"""Synthetic MCP protocol utility handlers, health-alert framing, and tool routing."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from mcp.types import CallToolResult, TextContent

from booley.mcp import (
    _endpoint_dispatch,
    _job_dispatch,
    _subprocess_runner,
    caller_checkout,
    catalog,
    job_ownership,
    measure_tool,
    review_tool,
)
from booley.mcp._job_dispatch import JobManager
from booley.mcp.agent_thread import AgentThread
from booley.mcp.call_context import CallContext, resolve_call_context, resolve_work_dir
from booley.mcp.job_ownership import Caller
from booley.measurement import mcp_job
from booley.runtime import job_records as jobrec
from booley.runtime.build_metadata import format_status_line
from booley.runtime.paths import native_bwave_binary


def request_exposure() -> catalog.Exposure:
    """Environment-only exposure for request dispatch; never re-reads booley.toml."""
    return catalog.Exposure.from_mapping(os.environ)


def interactive_session_id() -> str:
    """Stable per-tab identifier for the Sandbox logs directory.

    The container hostname is Docker's short container ID by default — so
    this also identifies which tab the logs belong to.  Falls back to the
    MCP server's PID when the hostname is missing or degenerate (e.g.
    running directly on the host instead of in the sandbox container).
    """
    try:
        hostname = socket.gethostname().strip()
    except OSError:
        hostname = ""
    if hostname and hostname != "localhost":
        return hostname
    return f"pid{os.getpid()}"


def _unprepared_warning(worktree: Path) -> str:
    return (
        f"WARNING: worktree {worktree} is not prepared. "
        "Run `booley worktree prepare` in it before other work."
    )


def _checkout_lines(checkout: Path | None) -> tuple[str, str]:
    """Branch and checkout lines of *checkout*, with what Git metadata cannot say as unknown."""
    try:
        metadata = caller_checkout.git_checkout_metadata((checkout or Path.cwd()).resolve())
    except (OSError, ValueError, UnicodeError):
        metadata = None
    if metadata is None:
        return "Branch: unknown", "Checkout: unknown"
    root, git_dir, common_dir = metadata
    kind = "main checkout" if git_dir == common_dir else "worktree"
    return (
        f"Branch: {caller_checkout.git_branch(git_dir) or 'unknown'}",
        f"Checkout: {root} ({kind})",
    )


def format_status_card(mcp_tool_names: list[str], checkout: Path | None) -> str:
    """Return the concise user-facing Sandbox status card.

    *checkout* is the caller's routed checkout; ``None`` is the server's own cwd.
    """
    session_id = interactive_session_id()
    mcp_tools_text = ", ".join(mcp_tool_names) if mcp_tool_names else "none"
    try:
        from booley.runtime.health_presentation import current_summary

        health = current_summary(Path.cwd())
    except Exception:  # noqa: BLE001 — status must survive corrupt/missing advisory state
        health = "Automatic Doctor status unavailable."
    identity = "\n".join(_checkout_lines(checkout))
    unprepared = caller_checkout.unprepared_worktree(checkout)
    if unprepared is not None:
        identity += f"\n{_unprepared_warning(unprepared)}"
    return (
        "```text\n"
        f"Booley ready. Sandbox container {session_id} is running.\n"
        f"{identity}\n"
        f"{format_status_line()}\n"
        f"Available MCP tools: {mcp_tools_text}.\n"
        f"Health: {health}\n"
        "```"
    )


def dispatch_status(mcp_tool_names: list[str], checkout: Path | None = None) -> CallToolResult:
    """Handle the synthetic status MCP tool without spawning a subprocess."""
    return _subprocess_runner.text_result(format_status_card(mcp_tool_names, checkout))


def prepend_changed_health_alert(result: CallToolResult) -> CallToolResult:
    """Prepend a changed automatic-health issue to the first interactive result."""
    if not catalog.status_visible(request_exposure()):
        return result
    try:
        from booley.runtime.health_presentation import consume_changed_summary

        alert = consume_changed_summary(Path.cwd(), channel="mcp-tool", issues_only=True)
    except Exception:  # noqa: BLE001 — health reporting must never break a Booley Flow result
        return result
    if alert is None:
        return result
    block = TextContent(type="text", text=f"HEALTH WARNING: {alert}")
    return _subprocess_runner.prepend_text_block(result, block)


def prepend_unprepared_warning(result: CallToolResult, worktree: Path | None) -> CallToolResult:
    """Put the warning about the unprepared *worktree* first; ``None`` changes nothing."""
    if worktree is None:
        return result
    block = TextContent(type="text", text=_unprepared_warning(worktree))
    return _subprocess_runner.prepend_text_block(result, block)


def dispatch_targets(arguments: dict[str, Any]) -> CallToolResult:
    """Handle the synthetic targets-listing MCP tool in-process (no subprocess).

    The same cheap ``.core``-YAML surface as ``booley targets --json``
    (:mod:`booley.targets.target_surface`); the expensive resolved detail view stays
    CLI-only — an agent that needs resolved files runs the Booley Flow itself.
    """
    import json as _json

    from booley.flows.synth.recipe import synth_target_tools
    from booley.targets import target_surface
    from booley.targets.domain import FuseSocError

    work_dir_error = _endpoint_dispatch.validate_work_dir(arguments.get("work_dir"))
    if work_dir_error is not None:
        return _subprocess_runner.text_result(work_dir_error)
    project_root = resolve_work_dir(arguments)

    try:
        surface = target_surface.collect_surface(project_root)
        surface = target_surface.filter_surface(
            surface, for_flow=arguments.get("for_flow"), glob=arguments.get("glob")
        )
    except (FuseSocError, ValueError) as exc:
        return _subprocess_runner.text_result(f"ERROR: {exc}")

    payload = target_surface.surface_payload(surface, project_root, synth_tools=synth_target_tools)
    return _subprocess_runner.text_result(_json.dumps(payload, indent=2))


def _format_report_card(
    report: dict[str, Any] | None, endpoint: str | None, *, context: CallContext | None = None
) -> str:
    """Render a fetched run report (or a helpful not-found message)."""
    if report is None:
        which = f" for endpoint {endpoint!r}" if endpoint else ""
        available = _job_dispatch.MCP_JOB_REPOSITORY.available_report_endpoints(context=context)
        hint = (
            f" Reports on disk: {', '.join(available)}."
            if available
            else " No endpoint reports have been written in this run yet."
        )
        return f"No completed run report found{which}.{hint}"

    header_fields = ("flow", "mcp_tool", "target", "passed", "exit_code", "timestamp", "elapsed_s")
    lines = [
        f"{field}: {report[field]}"
        for field in header_fields
        if report.get(field) not in (None, "")
    ]
    detail = report.get("detail")
    if isinstance(detail, dict) and detail:
        lines.append(f"detail: {json.dumps(detail)}")
    card = "```text\n" + "\n".join(lines) + "\n```"
    report_text = report.get("report_text")
    if report_text:
        card += f"\n--- report ---\n{report_text}"
    return card


def dispatch_report(arguments: dict[str, Any]) -> CallToolResult:
    """Handle the synthetic report-fetch MCP tool without spawning a subprocess."""
    raw = arguments.get("endpoint")
    endpoint = raw.strip() if isinstance(raw, str) and raw.strip() else None
    work_dir_error = _endpoint_dispatch.validate_work_dir(arguments.get("work_dir"))
    if work_dir_error is not None:
        return _subprocess_runner.error_result(work_dir_error)
    context = resolve_call_context(arguments)
    try:
        report = _job_dispatch.latest_report(endpoint, context=context)
    except jobrec.JobRecordError as exc:
        return _subprocess_runner.error_result(str(exc))
    content = [
        TextContent(type="text", text=_format_report_card(report, endpoint, context=context))
    ]
    return _subprocess_runner.with_structured_report(content, report)


async def dispatch_bwave(
    name: str, arguments: dict[str, Any], checkout: Path | None = None
) -> CallToolResult | None:
    """Handle B-Wave MCP tool calls. Returns None if *name* is not a B-Wave MCP tool.

    The child runs in the calling agent's routed checkout, so ``@<alias>`` resolves
    from that checkout's session store; unrouted callers keep the server cwd.
    """
    bwave_subcmds = {
        "bwave": lambda a: [str(native_bwave_binary() or "bwave"), *a.get("extra_args", [])]
    }
    builder = bwave_subcmds.get(name)
    if builder is None:
        return None
    if not catalog.tool_visible(name, request_exposure()):
        return None
    cmd = builder(arguments)
    exit_code, stdout, stderr, _timed_out = await _subprocess_runner.run_subprocess(
        cmd, cwd=checkout
    )
    return _subprocess_runner.text_result(
        _subprocess_runner.format_mcp_tool_result(exit_code, stdout, stderr)
    )


def dispatch_coverage_evidence(arguments: dict[str, Any]) -> CallToolResult:
    """Serve one bounded query from the Coverage Record-scoped evidence module."""
    from booley.mcp.coverage_evidence import query_active_coverage_evidence

    try:
        result = query_active_coverage_evidence(arguments)
    except (OSError, ValueError) as exc:
        result = {"error": "coverage_evidence_rejected", "message": str(exc)}
    return _subprocess_runner.text_result(
        json.dumps(result, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    )


async def dispatch_command_job(
    endpoint: str,
    argv: list[str],
    arguments: dict[str, Any],
    jobs: JobManager,
    caller: Caller | None,
) -> CallToolResult:
    """Submit ``booley measure`` or ``booley review`` as a Job; hand its ``run_id`` back at once.

    The command runs with the plain call context. It never
    attaches to an identical live Job: ``HEAD`` and the base branch move while one runs, so
    the same argv can name another commit.
    """
    work_dir_error = _endpoint_dispatch.validate_work_dir(arguments.get("work_dir"))
    if work_dir_error is not None:
        return _subprocess_runner.error_result(work_dir_error)
    context = resolve_call_context(arguments)
    return await _job_dispatch.dispatch_async_job(
        endpoint,
        argv,
        mcp_job.COMMAND_JOB_TIMEOUT_S,
        jobs,
        context=context,
        caller=caller,
        inline_wait=0,
        attach=False,
    )


# Command Job tool name -> its endpoint, its argv builder and whether the tool is offered.
_COMMAND_TOOLS: dict[
    str, tuple[str, Callable[[dict[str, Any]], list[str]], Callable[[catalog.Exposure], bool]]
] = {
    measure_tool.MEASURE_TOOL_NAME: (
        mcp_job.MEASURE_ENDPOINT,
        measure_tool.measure_argv,
        catalog.measure_visible,
    ),
    review_tool.REVIEW_TOOL_NAME: (
        mcp_job.REVIEW_ENDPOINT,
        review_tool.review_argv,
        catalog.review_visible,
    ),
}


async def dispatch_command_or_cancel(
    name: str, arguments: dict[str, Any], jobs: JobManager, caller: Caller | None
) -> CallToolResult | None:
    """Route a command Job tool and ``booley_cancel``; ``None`` when the tool is hidden."""
    exposure = request_exposure()
    if name == catalog.CANCEL_MCP_TOOL_NAME:
        return (
            await _job_dispatch.dispatch_cancel(arguments, jobs)
            if catalog.utilities_visible(exposure)
            else None
        )
    endpoint, argv_of, visible = _COMMAND_TOOLS[name]
    if not visible(exposure):
        return None
    return await dispatch_command_job(endpoint, argv_of(arguments), arguments, jobs, caller)


async def dispatch_special_mcp_tool(
    name: str,
    arguments: dict[str, Any],
    jobs: JobManager,
    status_mcp_tool_names: list[str],
    checkout: Path | None = None,
    caller: Caller | None = None,
) -> CallToolResult | None:
    """Route the catalog's synthetic MCP tools according to current exposure.

    Returns ``None`` when *name* isn't one of these or is hidden — the caller
    falls through to Booley/B-Wave MCP-tool dispatch.
    """
    # The synchronous meta MCP tools share one shape (visibility gate + handler);
    # a hidden-but-named MCP tool falls through to None like an unknown name.
    exposure = request_exposure()
    sync_meta: dict[str, tuple[Callable[[], bool], Callable[[], CallToolResult]]] = {
        catalog.STATUS_MCP_TOOL_NAME: (
            lambda: catalog.status_visible(exposure),
            lambda: dispatch_status(status_mcp_tool_names, checkout),
        ),
        catalog.REPORT_MCP_TOOL_NAME: (
            lambda: catalog.report_visible(exposure),
            lambda: dispatch_report(arguments),
        ),
        catalog.TARGETS_MCP_TOOL_NAME: (
            lambda: catalog.utilities_visible(exposure),
            lambda: dispatch_targets(arguments),
        ),
        catalog.COVERAGE_EVIDENCE_TOOL_NAME: (
            lambda: catalog.coverage_visible(exposure),
            lambda: dispatch_coverage_evidence(arguments),
        ),
    }
    entry = sync_meta.get(name)
    if entry is not None:
        visible, handler = entry
        return handler() if visible() else None
    if name == catalog.POLL_MCP_TOOL_NAME and catalog.utilities_visible(exposure):
        return await _job_dispatch.dispatch_poll(arguments, jobs, caller)
    if name in _COMMAND_TOOLS or name == catalog.CANCEL_MCP_TOOL_NAME:
        return await dispatch_command_or_cancel(name, arguments, jobs, caller)
    return None


async def unprepared_target(
    name: str, arguments: Mapping[str, Any], checkout: Path | None
) -> Path | None:
    """The unprepared worktree the call targets, when its result must warn about it.

    ``booley_status`` says it in its card. A Specialist's own server stays silent: the
    call that started the Specialist carries the warning.
    """
    if name == catalog.STATUS_MCP_TOOL_NAME or not catalog.status_visible(request_exposure()):
        return None
    work_dir = arguments.get("work_dir")
    target = Path(str(work_dir)) if work_dir else checkout
    return await asyncio.to_thread(caller_checkout.unprepared_worktree, target)


async def dispatch_tool(
    name: str,
    arguments: dict[str, Any],
    mcp_tool_def: Mapping[str, Any],
    *,
    jobs: JobManager,
    status_mcp_tool_names: list[str],
    mcp_tool_call_counts: dict[str, int],
    checkout: Path | None = None,
    agent: AgentThread | None = None,
    server_identity: str | None = None,
) -> CallToolResult:
    """Dispatch one validated MCP tool call to its concrete endpoint."""
    caller = None if server_identity is None else job_ownership.caller_for(server_identity, agent)
    special_result = await dispatch_special_mcp_tool(
        name, arguments, jobs, status_mcp_tool_names, checkout=checkout, caller=caller
    )
    if special_result is not None:
        return special_result
    bwave_result = await dispatch_bwave(name, arguments, checkout)
    if bwave_result is not None:
        return prepend_changed_health_alert(bwave_result)
    result = await _endpoint_dispatch.dispatch_booley_mcp_tool(
        name,
        arguments,
        dict(mcp_tool_def),
        mcp_tool_call_counts,
        jobs,
        checkout=checkout,
        caller=caller,
    )
    return prepend_changed_health_alert(result)
