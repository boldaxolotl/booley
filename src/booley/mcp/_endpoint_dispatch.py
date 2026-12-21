"""Endpoint command construction, worktree validation, and inline/async dispatch."""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.core.directories import make_directories
from booley.flows import builtin_cli
from booley.mcp import _job_dispatch, _subprocess_runner, endpoint_process
from booley.mcp._job_dispatch import JobManager
from booley.mcp.call_context import CallContext, resolve_call_context
from booley.mcp.job_ownership import Caller
from booley.runtime import job_records as jobrec
from booley.runtime.git import is_linked_worktree
from booley.runtime.session_paths import logs_runtime_dir

logger = logging.getLogger(__name__)


def _fallback_transcript_runtime_dir() -> Path:
    """Resolve Common Booley State ``common/.runtime`` for transcripts, else a tempdir."""
    try:
        runtime_dir = BooleyPaths.from_ambient().common_path(booley_dir_parts.TRANSCRIPTS).parent
        logger.info(
            "BOOLEY_LOGS_DIR not set — persisting agent transcripts under "
            "the project runtime dir %s",
            runtime_dir,
        )
        return runtime_dir
    except (FileNotFoundError, SourceCheckoutProjectError):
        import tempfile

        runtime_dir = Path(tempfile.mkdtemp(prefix="booley_logs_"))
        logger.warning(
            "BOOLEY_LOGS_DIR not set and no project found — agent "
            "transcripts go to %s (may be lost after the session)",
            runtime_dir,
        )
        return runtime_dir


def resolve_transcript_dir(
    mcp_tool_name: str, call_counts: dict[str, int], context: CallContext | None = None
) -> Path:
    """Build a per-invocation transcript directory for an agent capability.

    Raw path: $BOOLEY_RUNTIME_DIR/transcripts/<mcp_tool_name>/<N>/
    Rendered Markdown sidecars are written under common/human-logs/transcripts.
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
        runtime_dir = _fallback_transcript_runtime_dir()

    call_counts[mcp_tool_name] += 1
    seq = call_counts[mcp_tool_name]
    transcript_dir = runtime_dir / "transcripts" / mcp_tool_name / str(seq)
    make_directories(transcript_dir)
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
    """Build the argv subprocess command of an endpoint without an input model."""
    argv = params_to_argv(arguments, definition.get("negative_flags"))
    argv.extend(_transcript_args(name, definition, call_counts))
    return _module_command(definition, argv)


def _transcript_args(
    name: str, definition: Mapping[str, Any], call_counts: dict[str, int]
) -> list[str]:
    """A Specialist call's own ``--transcript-dir`` pair; nothing for other endpoints."""
    if not definition.get("is_specialist"):
        return []
    return ["--transcript-dir", str(resolve_transcript_dir(name, call_counts))]


def _module_command(definition: Mapping[str, Any], argv: list[str]) -> list[str]:
    module = definition["module"]
    if definition.get("is_custom") and definition.get("custom_path"):
        return ["python", definition["custom_path"], *argv]
    module_path = definition.get("module_path") or f"booley.mcp.{module}"
    return ["python", "-m", module_path, *argv]


def builtin_input(arguments: Mapping[str, Any], definition: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a built-in call and return the input its child process receives.

    Raises ``ValueError`` (``pydantic.ValidationError`` for the model) when the
    model or the Flow's typed request refuses the call. Omitted values, defaults,
    and empty lists are left out, so equal calls give equal commands.
    """
    work_dir = arguments.get("work_dir")
    validated = definition["input_model"].model_validate(
        {key: value for key, value in arguments.items() if key not in ("work_dir", "wait_seconds")}
    )
    request_type = definition.get("request_type")
    if request_type is not None:
        # Built only for its cross-field rules; the child builds its own.
        builtin_cli.request_from_input(request_type, validated.model_dump(), work_dir)
    values = {
        key: value
        for key, value in validated.model_dump(mode="json", exclude_defaults=True).items()
        if value != []
    }
    if work_dir is not None:
        values["work_dir"] = str(work_dir)
    return values


def _refused_input(exc: ValueError) -> str:
    """Name what was refused without echoing the possibly-sensitive value."""
    if not isinstance(exc, ValidationError):
        return f"Invalid tool arguments: {exc}"
    error = exc.errors(include_input=False, include_url=False)[0]
    path = "$"
    for part in error["loc"]:
        path += f"[{part}]" if isinstance(part, int) else f".{part}"
    return f"Invalid tool arguments at {path}: {error['msg']}"


def builtin_call_command(
    name: str,
    values: Mapping[str, Any],
    definition: Mapping[str, Any],
    call_counts: dict[str, int],
) -> list[str]:
    """Build the command of a built-in call from its validated input."""
    text = json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return [
        "python",
        "-m",
        "booley.mcp.builtin_call",
        name,
        jobrec.MCP_INPUT_OPTION,
        text,
        *_transcript_args(name, definition, call_counts),
    ]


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


def unroutable_endpoint_error(arguments: Mapping[str, Any], checkout: Path | None) -> str | None:
    """Refuse a routed caller's call that still names no ``work_dir`` after routing.

    The endpoint cannot be retargeted at the caller's checkout (it gets one only
    through ``--work-dir``); running it would silently use the server cwd while the
    Session shows the worktree.
    """
    if checkout is None or arguments.get("work_dir"):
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
) -> CallToolResult:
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
    return _subprocess_runner.with_structured_report(content, report, is_error=exit_code != 0)


async def dispatch_booley_mcp_tool(
    name: str,
    arguments: dict[str, Any],
    mcp_tool_def: dict[str, Any],
    mcp_tool_call_counts: dict[str, int],
    jobs: JobManager,
    checkout: Path | None = None,
    caller: Caller | None = None,
) -> CallToolResult:
    """Run a Booley Flow subprocess and return an MCP result.

    Memory-admitted endpoints (``memory_admitted`` in the definition) go through
    the submit/poll job model: admission can queue them past the MCP
    client's call cap, so holding the call open orphans the subprocess and BLOCKs
    the next call. Everything else stays synchronous and returns its full result
    inline.
    """
    work_dir_error = validate_work_dir(arguments.get("work_dir")) or unroutable_endpoint_error(
        arguments, checkout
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
    legacy_cmd = None
    if mcp_tool_def.get("input_model") is None:
        cmd = endpoint_command(name, endpoint_args, mcp_tool_def, mcp_tool_call_counts)
    else:
        try:
            values = builtin_input(arguments, mcp_tool_def)
        except ValueError as exc:
            return _subprocess_runner.error_result(_refused_input(exc))
        cmd = builtin_call_command(name, values, mcp_tool_def, mcp_tool_call_counts)
        # A Job started before built-in calls carried their input recorded this
        # command. It is only compared, so that an equal call still joins it.
        legacy_cmd = _module_command(
            mcp_tool_def, params_to_argv(endpoint_args, mcp_tool_def.get("negative_flags"))
        )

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
            legacy_cmd=legacy_cmd,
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
