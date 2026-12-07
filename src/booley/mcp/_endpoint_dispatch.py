"""Endpoint command construction, worktree validation, and inline/async dispatch."""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mcp.types import TextContent

from booley.core.checkout_role import SourceCheckoutProjectError
from booley.mcp import _job_dispatch, _subprocess_runner, endpoint_process
from booley.mcp._job_dispatch import JobManager
from booley.mcp._subprocess_runner import McpToolContent
from booley.mcp.application import McpRequestContext
from booley.mcp.call_context import CallContext, resolve_call_context
from booley.mcp.job_ownership import Caller
from booley.runtime import job_records as jobrec
from booley.runtime.git import is_linked_worktree
from booley.runtime.session_paths import logs_runtime_dir

logger = logging.getLogger(__name__)


def resolve_transcript_dir(
    mcp_tool_name: str, call_counts: dict[str, int], context: CallContext | None = None
) -> Path:
    """Build a per-invocation transcript directory for an agent capability.

    Raw path: $BOOLEY_RUNTIME_DIR/transcripts/<mcp_tool_name>/<N>/
    Rendered Markdown sidecars are written under human-logs/transcripts.
    where N is the 1-based invocation counter for that Specialist.
    Falls back to a tempdir if BOOLEY_LOGS_DIR is not set (with a warning).
    """
    runtime_env = (
        str(context.runtime_dir)
        if context is not None and context.runtime_dir
        else os.environ.get("BOOLEY_RUNTIME_DIR", "")
    )
    logs_dir = (
        str(context.logs_dir)
        if context is not None and context.logs_dir
        else os.environ.get("BOOLEY_LOGS_DIR", "")
    )
    if runtime_env:
        runtime_dir = Path(runtime_env)
    elif logs_dir:
        runtime_dir = logs_runtime_dir(logs_dir)
    else:
        # The Sandbox sets neither env var. Writing transcripts to an
        # ephemeral OS tempdir made a failed specialist impossible to
        # post-mortem — the raw agent output vanished with the session and was
        # never where `booley cheat` advertises (QA_REPORT C1: an ~$0.85
        # reviewer failure could not be inspected at all). Persist under the
        # project's own .runtime tree so the transcript survives and is
        # discoverable. Fall back to a tempdir only when no project exists.
        try:
            from booley.core.booley_dir import runtime_dir as _project_runtime_dir

            runtime_dir = _project_runtime_dir()
            logger.info(
                "BOOLEY_LOGS_DIR not set — persisting agent transcripts under "
                "the project runtime dir %s",
                runtime_dir,
            )
        except (FileNotFoundError, ImportError, SourceCheckoutProjectError):
            import tempfile

            runtime_dir = Path(tempfile.mkdtemp(prefix="booley_logs_"))
            logger.warning(
                "BOOLEY_LOGS_DIR not set and no project found — agent "
                "transcripts go to %s (may be lost after the session)",
                runtime_dir,
            )

    call_counts[mcp_tool_name] += 1
    seq = call_counts[mcp_tool_name]
    transcript_dir = runtime_dir / "transcripts" / mcp_tool_name / str(seq)
    transcript_dir.mkdir(parents=True, exist_ok=True)
    return transcript_dir


def params_to_argv(
    params: dict[str, Any], negative_flags: Mapping[str, str] | None = None
) -> list[str]:
    """Convert MCP params dict to CLI argv list.

    ``True`` sends the flag. ``False`` sends nothing, except for a paired option
    named in *negative_flags* (param -> ``--no-x``), where it sends the negative
    flag so the call can override a Target default.

    Option-like values (a ``--test`` selector such as ``--meminit=...``) are
    rendered in the one-token ``--flag=value`` form: as the *next* argv item,
    argparse would read them as a new option and drop the selector — the F-12
    bug class, fixed here at the top of the forwarding chain.
    """
    argv: list[str] = []

    def emit(flag: str, value: str) -> None:
        argv.extend([f"{flag}={value}"] if value.startswith("-") else [flag, value])

    for key, value in params.items():
        flag = f"--{key.replace('_', '-')}"

        if isinstance(value, bool):
            if value:
                argv.append(flag)
            elif negative_flags and key in negative_flags:
                argv.append(negative_flags[key])
            continue

        if isinstance(value, list):
            for item in value:
                if isinstance(item, list):
                    argv.extend([flag, *map(str, item)])
                else:
                    emit(flag, str(item))
            continue

        emit(flag, str(value))

    return argv


def validate_work_dir(value: Any) -> str | None:
    """Reject a ``work_dir`` argument that is not a usable checkout root.

    The agent-facing ``work_dir`` retargets an endpoint at another checkout (a
    linked git worktree, e.g. a T3 Code thread's). Fail-closed
    validation: an arbitrary directory would silently scan zero cores or —
    worse — a stale copy of the RTL, so anything that is not the session
    workspace itself or the root of a linked worktree (``.git`` is a *file*
    pointing at the parent repo's ``.git/worktrees/``) is refused up front
    with guidance, before a subprocess is ever spawned.

    Returns an error message, or None when the argument is absent or valid.
    """
    if value is None:
        return None
    work_dir = Path(str(value))
    if not work_dir.is_absolute():
        work_dir = Path.cwd() / work_dir
    try:
        resolved = work_dir.resolve()
    except OSError as exc:
        return f"ERROR: work_dir {value!r} cannot be resolved: {exc}"
    if resolved == Path.cwd().resolve():
        return None  # explicit spelling of the default
    if not resolved.is_dir():
        return (
            f"ERROR: work_dir {value!r} does not exist. Pass the root of an "
            "existing linked worktree, such as a T3 Code thread's."
        )
    if not is_linked_worktree(resolved):
        return (
            f"ERROR: work_dir {value!r} is not the root of a linked git "
            "worktree (no .git pointer file). Pass the root of a linked "
            "worktree of this repository, or omit work_dir to run against the session workspace."
        )
    return None


def endpoint_command(
    name: str, arguments: dict[str, Any], definition: dict[str, Any], call_counts: dict[str, int]
) -> list[str]:
    """Build the canonical subprocess command for one endpoint definition."""
    arguments = dict(arguments)
    argv = params_to_argv(arguments, definition.get("negative_flags"))
    if definition.get("is_specialist"):
        transcript_dir = resolve_transcript_dir(name, call_counts)
        argv.extend(["--transcript-dir", str(transcript_dir)])
    module = definition["module"]
    if definition.get("is_custom") and definition.get("custom_path"):
        return ["python", definition["custom_path"], *argv]
    module_path = definition.get("module_path") or f"booley.mcp.{module}"
    return ["python", "-m", module_path, *argv]


async def run_inline_endpoint(
    name: str,
    cmd: list[str],
    timeout: int,
    jobs: JobManager,
    *,
    context: CallContext,
    publish_activity: bool,
) -> tuple[int, str, str, bool]:
    """Run inline work, recording only user-visible endpoint activity."""
    if publish_activity:
        return await jobs.run_synchronous(name, cmd, timeout, context=context)
    return await _subprocess_runner.run_subprocess(
        cmd,
        timeout=timeout,
        env=endpoint_process.endpoint_subprocess_env(
            context, pytest_scope=name, BOOLEY_DISPLAY_INVOCATION_ID=uuid.uuid4().hex
        ),
    )


def unroutable_endpoint_error(
    arguments: Mapping[str, Any], request_context: McpRequestContext | None
) -> str | None:
    """Refuse a routed caller's call that still names no ``work_dir`` after routing.

    The endpoint cannot be retargeted at the caller's checkout (it gets one only
    through ``--work-dir``); running it would silently use the server cwd while the
    Session shows the worktree.
    """
    if request_context is None or request_context.checkout is None or arguments.get("work_dir"):
        return None
    return (
        "ERROR: Project-defined endpoints must declare `work_dir` to run for a caller "
        "working in a linked worktree."
    )


def _render_inline_endpoint_result(
    exit_code: int,
    stdout: str,
    stderr: str,
    arguments: Mapping[str, Any],
    mcp_tool_def: Mapping[str, Any],
) -> McpToolContent:
    """Format an inline endpoint run with its optional persisted report."""
    skip_report = bool(arguments.get("dry_run")) and bool(
        mcp_tool_def.get("non_persisting_dry_run")
    )
    report_note = ""
    try:
        report = None if skip_report else _job_dispatch.try_read_report()
    except jobrec.JobRecordError as exc:
        # The run finished: keep its verdict and say the report was unreadable.
        report = None
        report_note = f"\nReport unavailable: {exc}"
    content = [
        TextContent(
            type="text",
            text=_subprocess_runner.format_mcp_tool_result(exit_code, stdout, stderr, report)
            + report_note,
        )
    ]
    rendered = _subprocess_runner.with_structured_report(content, report)
    return _subprocess_runner.dispatch_result(rendered, is_error=exit_code != 0)


async def dispatch_booley_mcp_tool(
    name: str,
    arguments: dict[str, Any],
    mcp_tool_def: dict[str, Any],
    mcp_tool_call_counts: dict[str, int],
    jobs: JobManager,
    request_context: McpRequestContext | None = None,
    caller: Caller | None = None,
) -> McpToolContent:
    """Run a Booley Flow subprocess and return an MCP result.

    Memory-admitted endpoints (``memory_admitted`` in the definition) go through
    the submit/poll job model (ADR 0027): admission can queue them past the MCP
    client's call cap, so holding the call open orphans the subprocess and BLOCKs
    the next call. Everything else stays synchronous and returns its full result
    inline.
    """
    work_dir_error = validate_work_dir(arguments.get("work_dir")) or unroutable_endpoint_error(
        arguments, request_context
    )
    if work_dir_error is not None:
        return _subprocess_runner.error_result(work_dir_error)
    context = resolve_call_context(arguments)

    memory_admitted = bool(mcp_tool_def.get("memory_admitted"))
    endpoint_args = (
        {key: value for key, value in arguments.items() if key != "wait_seconds"}
        if memory_admitted
        else arguments
    )
    cmd = endpoint_command(name, endpoint_args, mcp_tool_def, mcp_tool_call_counts)

    try:
        mcp_tool_timeout = mcp_tool_timeout_seconds(endpoint_args, mcp_tool_def, context=context)
    except ValueError as exc:
        return _subprocess_runner.error_result(f"ERROR: invalid Flow timeout: {exc}")
    logger.info("Dispatching %s (timeout=%ds): %s", name, mcp_tool_timeout, " ".join(cmd))

    if memory_admitted:
        if "is_flow" in mcp_tool_def:
            jobs.remember_endpoint_kind(name, bool(mcp_tool_def["is_flow"]))
        return await _job_dispatch.dispatch_async_job(
            name,
            cmd,
            mcp_tool_timeout,
            jobs,
            context=context,
            caller=caller,
            inline_wait=_job_dispatch.requested_inline_wait_seconds(arguments),
        )

    exit_code, stdout, stderr, _timed_out = await run_inline_endpoint(
        name,
        cmd,
        mcp_tool_timeout,
        jobs,
        context=context,
        publish_activity=bool(mcp_tool_def.get("is_flow") or mcp_tool_def.get("is_specialist")),
    )
    return _render_inline_endpoint_result(exit_code, stdout, stderr, arguments, mcp_tool_def)


def mcp_tool_timeout_seconds(
    arguments: dict[str, Any], mcp_tool_def: dict[str, Any], *, context: CallContext
) -> int:
    """Outer kill budget for an endpoint subprocess.

    The Flow's Job time budget for this call, never less than the definition's
    default timeout; an endpoint that declares no budget gets that default.
    """
    default = int(mcp_tool_def.get("default_timeout") or 600)
    budget = mcp_tool_def.get("job_time_budget")
    if budget is None:
        return default
    return max(default, budget(arguments, context.explicit_work_dir))
