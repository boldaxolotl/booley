"""The unread-Job notice every Booley MCP tool response ends with (#2539).

An agent that starts a background Job and moves on can forget to poll it. The
notice names each of the caller's finished Jobs whose result it has not read yet,
until a poll returns that result. Building the notice only reads: it never marks
a Job read.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from mcp.types import CallToolResult, TextContent

from booley.mcp import catalog
from booley.mcp.job_lifecycle import JobLifecycle
from booley.mcp.job_ownership import Caller
from booley.presentation.report_results import present_job_report
from booley.runtime import job_records as jobrec

logger = logging.getLogger(__name__)

# Job lines in one notice; the rest are counted on a closing line.
_MAX_NOTICE_LINES = 10
_LINE_PREFIX = "UNREAD JOB RESULT:"


def requested_targets(argv: Sequence[str]) -> str | None:
    """The Targets supplied on *argv*, stopping at ``--``; ``None`` when none were named."""
    targets: list[str] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            break
        if arg == "--target" and index + 1 < len(argv):
            value = argv[index + 1].strip()
            if value:
                targets.append(value)
            index += 2
            continue
        if arg.startswith("--target="):
            value = arg.partition("=")[2].strip()
            if value:
                targets.append(value)
        index += 1
    if not targets:
        value = jobrec.call_input(list(argv)).get("target")
        if isinstance(value, str) and value.strip():
            targets.append(value.strip())
    return ", ".join(targets) or None


def target_label(argv: list[str]) -> str:
    """The Targets a Job was started with, for listings; ``default`` when none were named."""
    return requested_targets(argv) or "default"


class UnreadNotice:
    """Appends the caller's unread finished Jobs to a tool response."""

    def __init__(self, jobs: JobLifecycle) -> None:
        self._jobs = jobs

    def append(self, result: CallToolResult, caller: Caller) -> CallToolResult:
        """Return *result* with a closing notice block, or unchanged when nothing is unread.

        The tool call has already finished and may have had side effects, so a
        failure here is logged and the result is returned as it was.
        """
        try:
            text = self._notice(caller)
        except Exception:
            logger.warning("Unread Job notice unavailable", exc_info=True)
            return result
        if not text:
            return result
        return result.model_copy(
            update={"content": [*result.content, TextContent(type="text", text=text)]}
        )

    def _notice(self, caller: Caller) -> str:
        """The notice text for *caller*; empty when it has no unread Job."""
        unread = self._jobs.unread_owned(caller)
        shown = unread[:_MAX_NOTICE_LINES]
        text = [self._line(rec) for rec in shown]
        hidden = len(unread) - len(shown)
        if hidden > 0:
            text.append(
                f"… and {hidden} more finished Jobs you have not read; call "
                f"'{catalog.POLL_MCP_TOOL_NAME}' with no run_id to get them one by one."
            )
        return "\n".join(text)

    def _line(self, rec: jobrec.JobRecord) -> str:
        """One Job: id, Flow, Target, verdict with its key metric, and how to read it."""
        poll = catalog.POLL_MCP_TOOL_NAME
        return (
            f"{_LINE_PREFIX} {rec.run_id} · {rec.endpoint} · Target {target_label(rec.argv)}"
            f" · {self._verdict(rec)}"
            f" · call '{poll}' with run_id={rec.run_id} for the full result."
        )

    def _verdict(self, rec: jobrec.JobRecord) -> str:
        """``WORD`` or ``WORD · metric``."""
        result = self._jobs.terminal_result(rec.run_id)
        report = result.report if result.report_fresh and result.report is not None else {}
        flow_result = present_job_report(
            report, endpoint=rec.endpoint, exit_code=result.exit_code, argv=rec.argv
        ).flow_result.value
        if flow_result.startswith("unavailable"):
            # An exit code outside the known set: fall back to the recorded status.
            return rec.status.upper()
        return flow_result
