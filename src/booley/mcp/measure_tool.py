"""The ``booley_measure`` MCP tool: ``booley measure`` as a submit, poll and cancel Job (#4134).

The tool starts ``booley measure`` as an MCP Job and returns its ``run_id`` at once;
``booley_poll`` shows Flows finished of the total, then the verdict line, the failing rows,
the report paths and the exit status; ``booley_cancel`` stops the Job and its children. The
rules in its description are :data:`booley.measurement.measuring_rules.MEASURING_RULES`.
"""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path
from typing import Any

from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.exit_codes import EXIT_CANCELLED
from booley.mcp.report_encoding import ReportEncoder
from booley.measurement.mcp_job import MEASURE_ENDPOINT
from booley.measurement.measuring_rules import MEASURING_RULES

MEASURE_TOOL_NAME = "booley_measure"

_DESCRIPTION = (
    "Measure a commit against the Target Metrics rules in metrics.toml, as `booley measure` "
    "does: one child Flow per rules table in a clean checkout (a Target's sim and coverage "
    "tables share one coverage run), and the Measurement Run stored. "
    "Returns a 'run_id' at once, not the result. Poll it with booley_poll: a running poll shows "
    "Flows finished of the total and the Flows running; the final result carries the exit "
    "status (EXIT_CODE), the verdict line, the failing rows, the Markdown and JSON report "
    "paths and, after exit 1 or 2, the rule to follow next. booley_cancel stops the "
    "measurement and its Flows (up to 45 s). A commit already Measured shows its stored run "
    "unless 'again' or 'target' is set.\n\nRules:\n"
)


def measure_tool_def() -> dict[str, Any]:
    """The tool definition; its description ends with every measuring rule, verbatim."""
    flag = "boolean"
    return {
        "name": MEASURE_TOOL_NAME,
        "description": _DESCRIPTION + "\n".join(f"- {rule}" for rule in MEASURING_RULES),
        "schema": {
            "type": "object",
            "properties": {
                "revision": {
                    "type": "string",
                    "description": "The commit to measure (default: HEAD); uncommitted work "
                    "is never measured.",
                },
                "base": {"type": "string", "description": "Compare with this commit."},
                "target": {
                    "type": "string",
                    "description": "Measure only this Target's tables; the run is never "
                    "stored or Measured.",
                },
                "all": {
                    "type": flag,
                    "description": "Evaluate every table even after an unmet or error verdict.",
                },
                "again": {
                    "type": flag,
                    "description": "Measure again even when the commit is already Measured.",
                },
                "validate": {
                    "type": flag,
                    "description": "Check metrics.toml against the Flows, Targets and tests; "
                    "measure nothing. Takes no other option.",
                },
                "work_dir": {
                    "type": "string",
                    "description": "Linked worktree root whose HEAD and Project are measured "
                    "(same validation as the Booley Flows' work_dir).",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    }


def measure_argv(arguments: dict[str, Any]) -> list[str]:
    """The ``booley measure`` command line for *arguments*; the CLI refuses a bad mix itself."""
    argv = [sys.executable, "-m", "booley.harness.booley"]
    if arguments.get("work_dir"):
        argv += ["--project", str(arguments["work_dir"])]
    argv.append("measure")
    for option in ("base", "target"):
        if arguments.get(option):
            argv.append(f"--{option}={arguments[option]}")
    argv += [f"--{flag}" for flag in ("all", "again", "validate") if arguments.get(flag) is True]
    if arguments.get("revision"):
        argv += ["--", str(arguments["revision"])]  # after "--": never read as an option
    return argv


def _scan_store_root(root: Path, run_id: str) -> tuple[bool, Path | None]:
    try:
        try:
            root_st = root.stat()
        except FileNotFoundError:
            return True, None
        if not stat.S_ISDIR(root_st.st_mode):
            return False, None
        for tree in list(root.iterdir()):
            candidate = tree / f"{run_id}.json"
            try:
                cand_st = candidate.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if stat.S_ISREG(cand_st.st_mode):
                return True, candidate
        return True, None
    except OSError:
        return False, None


def _find_stored_run(run_id: str | None, work_dir: str | None) -> tuple[bool, Path | None]:
    """Read-only lookup of a cancelled run document in the Project and ``--target`` stores.

    Returns ``(checked, path)``: ``checked`` is ``True`` only when every store root was
    cleanly absent or scanned without error, so callers never claim nothing was stored on an
    unreadable or unresolvable store.
    """
    if not run_id or not work_dir:
        return False, None
    try:
        main = BooleyPaths.for_checkout(Path(work_dir)).common_dir
    except (OSError, ValueError, RuntimeError):
        return False, None
    roots = (
        booley_dir_parts.MEASUREMENTS.under(main),
        booley_dir_parts.MEASUREMENTS.under(
            booley_dir_parts.JOB_LOGS.under(main) / "standalone" / run_id
        ),
    )
    for root in roots:
        checked, found = _scan_store_root(root, run_id)
        if not checked or found is not None:
            return checked, found
    return True, None


def _stored_run_status(stored_path: Path) -> str:
    try:
        raw: Any = json.loads(stored_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "stored"
    status = raw.get("status") if isinstance(raw, dict) else None
    return status if isinstance(status, str) and status else "stored"


def cancelled_summary(
    report: dict[str, Any] | None, *, run_id: str | None = None, work_dir: str | None = None
) -> str | None:
    """Bounded storage-outcome summary for a cancelled ``measure`` Job, or ``None``."""
    if report is not None:
        summary = report.get("summary")
        if (
            report.get("endpoint") == MEASURE_ENDPOINT
            and report.get("exit_code") == EXIT_CANCELLED
            and isinstance(summary, str)
        ):
            return summary
        return None
    checked, stored_path = _find_stored_run(run_id, work_dir)
    if stored_path is not None:
        lines = [f"Run {run_id}: {_stored_run_status(stored_path)}"]
        markdown = stored_path.with_suffix(".md")
        try:
            has_markdown = markdown.is_file()
        except OSError:
            has_markdown = False
        if has_markdown:
            lines.append(f"Markdown: {markdown}")
        lines.append(f"JSON: {stored_path}")
        return "\n".join(lines)
    if checked:
        return "cancelled; nothing stored"
    return "cancelled; storage outcome unknown (measurement result unavailable)"


def result_text(
    exit_code: int,
    stdout: str,
    stderr: str,
    report: dict[str, Any] | None,
    *,
    run_id: str | None = None,
    work_dir: str | None = None,
) -> str:
    """The final result: the exit status, the whole summary, then the notes and exit rule.

    The summary is the bounded text the process published; it sits outside the truncated
    stdout section. Any other result, such as a refusal or ``validate`` that published none,
    renders as any other tool result.
    """
    summary = None if report is None else report.get("summary")
    if (
        report is not None
        and report.get("endpoint") == MEASURE_ENDPOINT
        and isinstance(summary, str)
        and report.get("exit_code") == exit_code
    ):
        rendered: str | None = summary
    elif report is None and exit_code == EXIT_CANCELLED:
        rendered = cancelled_summary(None, run_id=run_id, work_dir=work_dir)
    else:
        rendered = None
    if rendered is None:
        return ReportEncoder.text_result(exit_code, stdout, stderr, report)
    head, _, notes = ReportEncoder.text_result(exit_code, "", stderr, None).partition("\n")
    return "\n".join([head, rendered, *([notes] if notes else [])])


__all__ = [
    "MEASURE_ENDPOINT",
    "MEASURE_TOOL_NAME",
    "cancelled_summary",
    "measure_argv",
    "measure_tool_def",
    "result_text",
]
