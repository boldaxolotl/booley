"""The blocks the built-in Specialists store in ``report.json`` for its human views.

The report page, the result card and the Job notice read ``report_blocks`` instead of
decoding the detail. Each builder reads the detail of a completed run its Specialist has
just built. A re-check's findings and contract come from an evidence file that checks only
the fields it judges by, so the rest are optional here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from booley.core.boundary import as_str_list
from booley.evidence.review_vocabulary import OPEN_STATUSES, STATUS_FIXED, STATUS_WAIVED
from booley.presentation.report_blocks import Block, ReportBlocks, Rows, Section, Text, Tone

_MAX_TEXT, _MAX_POINTS, _MAX_SCOPE = 500, 20, 5
_NONE = "—"
_TONE_ORDER: dict[Tone, int] = {"fail": 0, "warn": 1, None: 2, "met": 3}
_SEVERITY_TONE: dict[str, Tone] = {"CRITICAL": "fail", "MAJOR": "warn", "MINOR": None}
_OUTCOME_TONE: dict[str, Tone] = {"no_findings": "met", "corrective": "warn"}
_COVERAGE_TONE: dict[str, Tone] = {
    "coverage_ready": "met",
    "coverage_not_ready": "warn",
    "coverage_evidence_blocked": "fail",
    "eligible": "met",
    "eligible_with_limits": "warn",
    "verified": "met",
    "report_only": "warn",
}
_SCREENING_TONE: dict[str, Tone] = {"forbidden": "fail", "investigate": "warn"}
_Row = tuple[tuple[str, ...], Tone]


def _cut(value: object) -> str:
    text = str(value).strip()
    return text if len(text) <= _MAX_TEXT else text[:_MAX_TEXT] + "…"


def _cell(value: object) -> str:
    return _cut(value or "") or _NONE


def _table(headers: tuple[str, ...], rows: Sequence[_Row], empty: str) -> list[Block]:
    if not rows:
        return [Text(empty)]
    return [Rows(headers, tuple(row for row, _ in rows), tuple(tone for _, tone in rows))]


def _finding_tone(finding: Mapping[str, Any]) -> Tone:
    status = finding["status"]
    if status in (STATUS_FIXED, STATUS_WAIVED):
        return "met" if status == STATUS_FIXED else None
    return _SEVERITY_TONE[finding["severity"].upper()] or (
        "warn" if status in OPEN_STATUSES else None
    )


def _findings_section(findings: Sequence[Mapping[str, Any]]) -> Section:
    severities = list(_SEVERITY_TONE)
    ordered = sorted(
        findings,
        key=lambda row: (
            severities.index(row["severity"].upper()),
            _TONE_ORDER[_finding_tone(row)],
        ),
    )
    rows: list[_Row] = [
        (
            (
                row["severity"].upper(),
                _cell(f"{row['file']}:{row['line']}" if row["line"] else row["file"]),
                _cell(row.get("category")),
                _cell(row["summary"]),
                _cell(row.get("fix_suggestion")),
                row["status"],
            ),
            _finding_tone(row),
        )
        for row in ordered
    ]
    headers = ("Severity", "Location", "Category", "Summary", "Fix suggestion", "Status")
    return "Findings", _table(headers, rows, "No findings.")


def regrade_move(regrade: Mapping[str, Any]) -> str:
    """``MAJOR → MINOR``, or ``MAJOR → MAJOR (restored)`` back at the original severity."""
    original = str(regrade["original_severity"]).upper()
    severity = str(regrade["severity"]).upper()
    return f"{original} → {severity}" + (" (restored)" if original == severity else "")


def _review_summary(detail: Mapping[str, Any]) -> list[Block]:
    outcome, passed = detail["review_outcome"], detail["gate_passed"]
    return [
        Text(f"Outcome: {outcome}", _OUTCOME_TONE.get(outcome)),
        Text(f"Gate: {'passed' if passed else 'failed'}", "met" if passed else "fail"),
        *(
            Text(f"{severity}: {detail[severity]}", tone if detail[severity] else None)
            for severity, tone in _SEVERITY_TONE.items()
        ),
        Text(f"Pending issues: {detail['issues']}"),
        Text(f"Observations: {detail['observation_count']}"),
    ]


def _review_contract(detail: Mapping[str, Any]) -> list[Block]:
    contract = detail["contract"]
    scope = contract["scope"]
    more = f" (+{len(scope) - _MAX_SCOPE} more)" if len(scope) > _MAX_SCOPE else ""
    facts = (
        ("Mode", contract.get("mode")),
        ("Category", contract["category"]),
        ("Focus", contract["focus"]),
        ("Scope", ", ".join(scope[:_MAX_SCOPE])),
        ("Spec", contract.get("spec_source") or contract.get("spec_text")),
        ("Guides", ", ".join(as_str_list(contract.get("declared_guides")))),
        ("Re-check of", detail.get("recheck_of")),
    )
    return [
        Text(f"{label}: {_cut(value)}" + (more if label == "Scope" else ""))
        for label, value in facts
        if value
    ]


def reviewer_report_blocks(detail: Mapping[str, Any]) -> ReportBlocks:
    """The blocks of a completed review or re-check, from its report ``detail`` alone."""
    findings = detail["issue_list"]
    sections: list[Section] = [
        ("Review Summary", _review_summary(detail)),
        _findings_section(findings),
    ]
    if regraded := [row for row in findings if row.get("regrade")]:
        rows: list[_Row] = [
            (
                (row["finding_id"], _cell(row["regrade"]["reason"]), regrade_move(row["regrade"])),
                "warn",
            )
            for row in regraded
        ]
        sections.append(("Re-grades", _table(("Finding ID", "Reason", "Severity"), rows, "")))
    if refused := detail.get("refused_waivers"):
        lines: list[Block] = [
            Text(f"{row['finding_id']}: {_cell(row['ruling'])}", "warn") for row in refused
        ]
        sections.append(("Refused Waivers", lines))
    sections.append(("Review Contract", _review_contract(detail)))
    outcome, passed = detail["review_outcome"], detail["gate_passed"]
    gate: Tone = "met" if passed else "fail"
    highlights: list[tuple[str, str, Tone]] = [
        ("Verdict", outcome, gate),
        ("Gate", "passed" if passed else "failed", gate),
        *(
            (severity.capitalize(), str(detail[severity]), tone)
            for severity, tone in _SEVERITY_TONE.items()
            if detail[severity]
        ),
    ]
    return ReportBlocks(f"Review: {outcome}", tuple(highlights), tuple(sections))


def _points(point_ids: Sequence[str]) -> str:
    more = len(point_ids) - _MAX_POINTS
    shown = ", ".join(map(_cut, point_ids[:_MAX_POINTS]))
    return (shown or _NONE) + (f" … and {more} more" if more > 0 else "")


def _advice_section(
    title: str, header: str, key: str, items: Sequence[Mapping[str, Any]]
) -> Section:
    rows: list[_Row] = [((_cell(item[key]), _points(item["point_ids"])), None) for item in items]
    return title, _table((header, "Point IDs"), rows, f"No {title.lower()}.")


def _candidates_section(candidates: Sequence[Mapping[str, Any]]) -> Section:
    rows: list[_Row] = [
        (
            (
                _cell(item["reason"]),
                _cell(item["evidence"]),
                item["screening_reason"],
                _cell(item["point_id"]),
                item["source_lines_sha256"] or _NONE,
                item["screening"],
            ),
            _SCREENING_TONE.get(item["screening"]),
        )
        for item in candidates
    ]
    rows.sort(key=lambda row: _TONE_ORDER[row[1]])
    headers = (
        "Reason",
        "Evidence",
        "Screening reason",
        "Point ID",
        "Source-line digest",
        "Screening",
    )
    return "Waiver Candidates", _table(headers, rows, "No Waiver Candidates.")


def coverage_analyst_report_blocks(detail: Mapping[str, Any]) -> ReportBlocks:
    """The blocks of a completed analysis, from its report ``detail`` alone."""
    outcome, eligibility = detail["closure_recommendation"], detail["eligibility"]
    access, target = detail["source_access"], detail["target"]
    summary: list[Block] = [
        Text(f"{label}: {value}", _COVERAGE_TONE.get(value))
        for label, value in (
            ("Closure recommendation", outcome),
            ("Eligibility", eligibility),
            ("Source access", access),
        )
    ]
    summary.append(Text(f"Target: {target['selector']} ({target['identity']})"))
    summary.append(Text(f"Coverage Record: {detail['coverage_record_id']}"))
    sections: list[Section] = [("Coverage Analysis", summary)]
    if limitations := detail["limitations"]:
        sections.append(("Limitations", [Text(_cut(item)) for item in limitations]))
    recommendations = detail["recommendations"]
    sections += [
        _advice_section("Recommendations", "Action", "action", recommendations),
        _advice_section("Hypotheses", "Explanation", "explanation", detail["hypotheses"]),
        _candidates_section(detail["waiver_candidates"]),
    ]
    highlights: tuple[tuple[str, str, Tone], ...] = (
        ("Verdict", outcome, None),
        ("Eligibility", eligibility, None),
        ("Recommendations", str(len(recommendations)), None),
    )
    return ReportBlocks(f"Coverage analysis: {outcome}", highlights, tuple(sections))
