"""The blocks a lint run stores in ``report.json`` for its human views.

The report page, the result card and the Job notice read ``report_blocks`` instead of
decoding the lint detail. The builder runs only for an outcome whose linter ran: it reads
the dict ``LintFlow`` has just built, and coerces only the keys that may be absent.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from booley.core.boundary import as_int
from booley.presentation.report_blocks import Block, ReportBlocks, Rows, Section, Text, Tone

_MAX_TOOLS = 5
_MAX_MESSAGE = 500
_HIGHLIGHTED_ERRORS = 2
_NONE = "—"
_STATUS: dict[str, tuple[str, Tone]] = {
    "errors": ("errors", "fail"),
    "warnings": ("warnings", "warn"),
    "clean": ("clean", "met"),
}
_TONE_ORDER: dict[Tone, int] = {"fail": 0, "warn": 1, "met": 2, None: 3}


def _dict(value: object) -> Mapping[str, Any]:
    return cast(Mapping[str, Any], value) if isinstance(value, Mapping) else {}


def _count(value: object) -> int:
    return as_int(value) or 0


def _cut(message: str) -> str:
    return message if len(message) <= _MAX_MESSAGE else message[:_MAX_MESSAGE] + "…"


def _target_counts(detail: Mapping[str, Any], target: str) -> tuple[int, int]:
    """Warnings and errors of one Target: the larger error count of run and linter."""
    by_target = _dict(detail.get("findings_by_target"))
    if by_target:
        counts = _dict(by_target.get(target))
        warnings, errored = _count(counts.get("warnings")), _count(counts.get("errors"))
    else:
        warnings = _count(detail.get("total_warnings"))
        errored = max(_count(detail.get("findings_total")) - warnings, 0)
    plain = _dict(_dict(_dict(detail.get("metrics")).get(target)).get("plain"))
    return warnings, max(errored, _count(plain.get("errors")))


def _error_message(detail: Mapping[str, Any], target: str) -> str:
    """Why a Target errored, when no error finding of it is listed."""
    metrics = _dict(_dict(detail.get("metrics")).get(target))
    listed = _dict(metrics.get("counted_items")).get("errors") or [""]
    return str(metrics.get("unavailable") or listed[0])


def _location(finding: Mapping[str, Any]) -> str:
    path = finding.get("file")
    if not path:
        return _NONE
    return f"{path}:{finding['line']}" if finding.get("line") is not None else str(path)


def _target_section(detail: Mapping[str, Any]) -> tuple[Section, list[str]]:
    """The "Lint Targets" table, and the Targets that errored."""
    tools = _dict(detail.get("eda_tools"))
    rows: list[tuple[tuple[str, ...], Tone]] = []
    errored: list[str] = []
    for target in detail["targets"]:
        warnings, errors = _target_counts(detail, target)
        status, tone = _STATUS["errors" if errors else "warnings" if warnings else "clean"]
        if errors:
            errored.append(target)
        rows.append(
            ((target, tools.get(target) or _NONE, str(warnings), str(errors), status), tone)
        )
    rows.sort(key=lambda row: _TONE_ORDER[row[1]])
    headers = ("Target", "Linter", "Warnings", "Errors", "Status")
    table = Rows(headers, tuple(row for row, _ in rows), tuple(tone for _, tone in rows))
    return ("Lint Targets", [table]), errored


def _errors(detail: Mapping[str, Any], errored: list[str]) -> list[tuple[str, str]]:
    """Target and message of each error: the listed ones, then any the preview cut."""
    listed = [
        (str(finding["target"]), str(finding["message"]))
        for finding in detail["findings"]
        if finding["severity"] == "error"
    ]
    seen = {target for target, _ in listed}
    return [*listed, *((t, _error_message(detail, t)) for t in errored if t not in seen)]


def _findings_section(detail: Mapping[str, Any], errors: list[tuple[str, str]]) -> Section:
    rows: list[tuple[tuple[str, ...], Tone]] = [
        ((target, _NONE, _NONE, _cut(message), "error"), "fail") for target, message in errors
    ]
    rows.extend(
        (
            (
                str(finding["target"]),
                str(finding["rule"] or _NONE),
                _location(finding),
                _cut(str(finding["message"])),
                "warning",
            ),
            "warn",
        )
        for finding in detail["findings"]
        if finding["severity"] != "error"
    )
    if not rows:
        return "Lint Findings", [Text("No lint findings.")]
    headers = ("Target", "Rule", "Location", "Message", "Severity")
    blocks: list[Block] = [
        Rows(headers, tuple(row for row, _ in rows), tuple(tone for _, tone in rows))
    ]
    total = _count(detail.get("findings_total"))
    if total > len(rows):
        blocks.append(Text(f"Showing {len(rows)} of {total} findings."))
    return "Lint Findings", blocks


def _headline(detail: Mapping[str, Any]) -> str:
    tools = list(dict.fromkeys(tool for tool in _dict(detail.get("eda_tools")).values() if tool))
    return f"Lint: {_count(detail.get('total_warnings'))} warnings" + (
        " · " + ", ".join(tools[:_MAX_TOOLS]) if tools else ""
    )


def _run_blocks(detail: Mapping[str, Any]) -> ReportBlocks:
    targets, errored = _target_section(detail)
    errors = _errors(detail, errored)
    warnings = _count(detail.get("total_warnings"))
    tone: Tone = "warn" if warnings else None if errors else "met"
    highlights: list[tuple[str, str, Tone]] = [("Warnings", str(warnings), tone)]
    single = len(detail["targets"]) == 1
    highlights.extend(
        ("Error" if single else f"{target} · Error", message, "fail")
        for target, message in errors[:_HIGHLIGHTED_ERRORS]
    )
    sections = (targets, _findings_section(detail, errors))
    return ReportBlocks(_headline(detail), tuple(highlights), sections)


def _unmatched_blocks(detail: Mapping[str, Any]) -> ReportBlocks:
    quoted = ", ".join(f"'{entry}'" for entry in detail["scope_unmatched"])
    examples = detail["linted_file_examples"]
    unmatched: list[Block] = [
        Text(f"--scope entry '{entry}' matches no linted file", "fail")
        for entry in detail["scope_unmatched"]
    ]
    more = _count(detail.get("linted_files_more"))
    unmatched.append(
        Text(
            "Linted files include: "
            + ", ".join(examples)
            + (f" (and {more} more)" if more else "")
        )
        if examples
        else Text("No files were linted")
    )
    names: list[Block] = [Text(target) for target in detail["targets"]]
    sections = (("Unmatched scope", unmatched), ("Lint Targets", names))
    return ReportBlocks(
        "Lint: warning count unavailable", (("Unmatched scope", quoted, "fail"),), sections
    )


def lint_report_blocks(detail: Mapping[str, Any]) -> ReportBlocks:
    """The blocks of a lint run whose linter ran, from its report ``detail`` alone."""
    if "scope_unmatched" in detail:
        return _unmatched_blocks(detail)
    return _run_blocks(detail)
