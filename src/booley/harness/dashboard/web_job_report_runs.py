"""Pure server-side HTML renderers for root-document Measurement and Review Job reports."""

from __future__ import annotations

import contextlib
import html
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from booley.core.boundary import BoundaryError, as_dict, as_str, is_str_list, require_int
from booley.evidence.review_vocabulary import (
    OPEN_STATUSES,
    PERSISTED_REVIEWER_DISPOSITIONS,
    STATUS_FIXED,
    STATUS_WAIVED,
)
from booley.measurement.mcp_job import MEASURE_ENDPOINT, REVIEW_ENDPOINT
from booley.measurement.report import report_sections as measurement_report_sections
from booley.presentation.report_blocks import Block, Code, Rows, Section, Text, Tone
from booley.review.review_report import coverage_lines, since_discovery_lines
from booley.review.review_report import report_sections as review_report_sections
from booley.review.review_run import (
    DISCOVERY_KIND,
    ERROR,
    NOT_NEEDED,
    OPEN,
    PASS,
    VERIFY_KIND,
    unread_reason,
)
from booley.specialists.reviewer import at_or_above

_MAX_ROWS, _MAX_CODE, _MAX_COMMITS, _SHORT = 200, 16 * 1024, 20, 12
_CODE_SPAN = re.compile(r"(`[^`\n]+`)")
_PARSE_ERRORS = (KeyError, TypeError, ValueError, AttributeError, IndexError, OverflowError)
_COUNT_KEYS = (
    "met",
    "unmet",
    "error",
    "tracked",
    "not_evaluated",
    "enforced",
    "enforced_error",
    "tracked_error",
    "enforced_not_evaluated",
    "tracked_not_evaluated",
)
_VERIFY_STATUSES = OPEN_STATUSES | {STATUS_FIXED, STATUS_WAIVED} | PERSISTED_REVIEWER_DISPOSITIONS
_MEAS_TONES: dict[Tone, tuple[str, str]] = {
    "met": ("ACCEPTED", "pass"),
    "warn": ("NEEDS REVIEW", "warn"),
    "fail": ("NOT ACCEPTED", "fail"),
    None: ("MEASUREMENT", "unknown"),
}
_REV_TONES: dict[Tone, tuple[str, str]] = {
    "met": ("REVIEWED", "pass"),
    "warn": ("NOT REVIEWED", "warn"),
    "fail": ("NOT REVIEWED", "fail"),
    None: ("REVIEW", "unknown"),
}
_ROW_TONE = {"fail": ' class="row-fail"', "warn": ' class="row-warn"'}
_LI_TONE = {**_ROW_TONE, "met": ' class="row-pass"'}
_PILL_TONE = {"met": "pill-success", "fail": "pill-destructive", "warn": "pill-warning"}
_WAIVER_MAP: dict[bool | None, tuple[str, Tone]] = {
    True: ("accepted", "warn"),
    False: ("refused", "fail"),
    None: ("not judged", "warn"),
}


@dataclass(frozen=True)
class RootReportView:
    """Rendered banner metadata and structured HTML sections for a root-document Job report."""

    pill_label: str
    tone: str
    state_text: str
    verdict_text: str
    body_html: str


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _s(mapping: Mapping[str, Any], key: str) -> str:
    return (as_str(mapping.get(key), "") or "").strip()


def _strict_int(value: object) -> bool:
    try:
        require_int(value)
    except BoundaryError:
        return False
    return True


def _inline(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError(f"expected str, got {type(text).__name__}")
    flat = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    return "".join(
        f'<code class="mono">{_esc(p[1:-1])}</code>' if i % 2 else _esc(p)
        for i, p in enumerate(_CODE_SPAN.split(flat))
    )


def _render_rows(block: Rows) -> str:
    head = "".join(f"<th>{_esc(h)}</th>" for h in block.headers)
    toned = any(t is not None for t in block.tones)
    rows: list[str] = []
    for row, tone in zip(block.rows[:_MAX_ROWS], block.tones[:_MAX_ROWS], strict=True):
        last = len(row) - 1
        cells = "".join(
            f'<td><span class="pill {_PILL_TONE.get(tone or "", "pill-neutral")}">{_esc(c)}</span></td>'
            if toned and i == last
            else f"<td>{_inline(c)}</td>"
            for i, c in enumerate(row)
        )
        rows.append(f"<tr{_ROW_TONE.get(tone or '', '')}>{cells}</tr>")
    trunc = (
        f'<p class="muted trunc-note">Showing {_MAX_ROWS} of {len(block.rows)} rows.</p>'
        if len(block.rows) > _MAX_ROWS
        else ""
    )
    return f'<div class="table-wrap"><table class="report-table"><thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>{trunc}'


def _render_blocks(blocks: Sequence[Block]) -> str:
    chunks: list[str] = []
    items: list[str] = []
    for b in blocks:
        if isinstance(b, Text):
            items.append(f"<li{_LI_TONE.get(b.tone or '', '')}>{_inline(b.text)}</li>")
            continue
        if items:
            chunks.append(f'<ul class="report-list">{"".join(items)}</ul>')
            items.clear()
        if isinstance(b, Rows):
            chunks.append(_render_rows(b))
        else:
            if not isinstance(b.text, str):
                raise TypeError(f"expected str, got {type(b.text).__name__}")
            note = (
                '<p class="muted trunc-note">Output truncated to 16 KiB; inspect Raw JSON for full text.</p>'
                if len(b.text) > _MAX_CODE
                else ""
            )
            chunks.append(f'{note}<pre class="report-pre mono">{_esc(b.text[:_MAX_CODE])}</pre>')
    if items:
        chunks.append(f'<ul class="report-list">{"".join(items)}</ul>')
    return "".join(chunks)


def _render_sections(sections: Sequence[Section]) -> str:
    return "".join(
        f'<section class="card"><h2>{_esc(t)}</h2>{_render_blocks(b)}</section>'
        for t, b in sections
        if b
    )


def _measure_shape_ok(report: Mapping[str, Any]) -> bool:
    view = as_dict(report.get("view"))
    counts = as_dict(view.get("counts")) if view else None
    base_run = as_dict(view.get("base_run")) if view else None
    edits = as_dict(view.get("protected_edits")) if view else None
    return (
        view is not None
        and counts is not None
        and base_run is not None
        and edits is not None
        and isinstance(report.get("run_id"), str)
        and isinstance(report.get("status"), str)
        and isinstance(report.get("rules"), list)
        and isinstance(report.get("tables"), list)
        and all(_strict_int(counts.get(k)) for k in _COUNT_KEYS)
        and is_str_list(view.get("amber"))
        and is_str_list(view.get("targets_without_table"))
        and is_str_list(base_run.get("toolchain_changes"))
        and is_str_list(edits.get("repository"))
        and is_str_list(edits.get("booley_directory"))
    )


def _render_measure(report: Mapping[str, Any]) -> RootReportView | None:
    if not _measure_shape_ok(report):
        return None
    try:
        built = measurement_report_sections(report)
        body_html = _render_sections(built.sections)
    except _PARSE_ERRORS:
        return None
    pill, tone = _MEAS_TONES.get(built.state.tone, ("MEASUREMENT", "unknown"))
    return RootReportView(pill, tone, built.state.text, built.verdict.text, body_html)


def _has_target_option(argv: Sequence[str]) -> bool:
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--":
            return False
        if arg == "--waive":
            idx += 3
            continue
        if (arg == "--target" and idx + 1 < len(argv)) or arg.startswith("--target="):
            return True
        idx += 1
    return False


def _review_label(review: Mapping[str, Any]) -> str:
    return f"{_s(review, 'role') or 'review'} {_s(review, 'focus')}".strip()


def _review_errored(review: Mapping[str, Any]) -> bool:
    err = review.get("error")
    return (
        review.get("outcome") == ERROR
        or (err is not None and not isinstance(err, str))
        or bool(_s(review, "error"))
    )


def _valid_discovery_findings(rows: object) -> bool:
    return isinstance(rows, list) and all(
        isinstance(f, Mapping)
        and isinstance(f.get("status"), str)
        and f.get("status") in _VERIFY_STATUSES
        for f in rows
    )


def _discovery_shape_ok(report: Mapping[str, Any]) -> bool:
    base, reviews = as_dict(report.get("base")), report.get("reviews")
    if base is None or not isinstance(base.get("commit"), str) or not isinstance(reviews, list):
        return False
    return (
        isinstance(report.get("run_id"), str)
        and isinstance(report.get("commit"), str)
        and isinstance(report.get("message"), str)
        and is_str_list(report.get("rules_changed"))
        and all(
            isinstance(r, Mapping)
            and _valid_discovery_findings(r.get("introduced"))
            and _valid_discovery_findings(r.get("pre_existing"))
            and (r.get("error") is None or isinstance(r.get("error"), str))
            for r in reviews
        )
    )


def _render_review_discovery(report: Mapping[str, Any], *, stored: bool) -> RootReportView | None:
    if not _discovery_shape_ok(report):
        return None
    try:
        built = review_report_sections([report], stored=stored)
        errored: list[Block] = [
            Text(f"{_review_label(r)}: {_s(r, 'error') or 'review failed'}", "fail")
            for r in report["reviews"]
            if _review_errored(r)
        ]
        sections = list(built.sections)
        if errored:
            sections.insert(
                1 if sections and sections[0][0] == "Run" else 0, ("Errored reviews", errored)
            )
        if report.get("lost_coverage"):
            pill, tone, state_text = (
                "NOT REVIEWED",
                "fail",
                "Not Reviewed: review coverage reduced",
            )
        elif errored:
            pill, tone, state_text = "NOT REVIEWED", "fail", "Not Reviewed: a review failed"
        elif built.state.tone == "met" and (
            report.get("outcome") == OPEN
            or any(r.get("outcome") == OPEN for r in report["reviews"])
        ):
            pill, tone, state_text = "NOT REVIEWED", "fail", "Not Reviewed: open findings remain"
        else:
            pill, tone = _REV_TONES.get(built.state.tone, ("REVIEW", "unknown"))
            state_text = built.state.text
        body_html = _render_sections(sections)
    except _PARSE_ERRORS:
        return None
    return RootReportView(pill, tone, state_text, "", body_html)


def _is_blocking(raw_severity: object, raw_resolve: object) -> tuple[bool, bool]:
    sev, res = (as_str(raw_severity, "") or "").strip(), (as_str(raw_resolve, "") or "").strip()
    if not sev or not res:
        return True, False
    try:
        return at_or_above(sev, res), True
    except KeyError:
        return True, False


def _where_verify(row: Mapping[str, Any]) -> str:
    fid, path, line, sev = (
        _s(row, "finding_id") or "?",
        _s(row, "file"),
        row.get("line"),
        _s(row, "severity"),
    )
    loc = f" {path}:{line}" if path and _strict_int(line) else (f" {path}" if path else "")
    return f"`{fid}`{loc}{f' {sev}' if sev else ''}"


def _verify_run_section(report: Mapping[str, Any]) -> Section:
    run_id, commit = _s(report, "run_id"), _s(report, "commit")
    blocks: list[Block] = [
        Text(
            (
                f"verify Review Run {run_id}" + (f" of `{commit[:_SHORT]}`" if commit else "")
            ).strip()
        )
    ]
    if outcome := _s(report, "outcome"):
        blocks.append(Text(f"Overall outcome: {outcome}"))
    if disc := as_dict(report.get("discovery")):
        d_run, d_commit = _s(disc, "run_id"), _s(disc, "commit")
        if d_run or d_commit:
            ref = f"verifies discovery Review Run {d_run}".strip()
            blocks.append(Text(f"{ref} of `{d_commit[:_SHORT]}`" if d_commit else ref))
    with contextlib.suppress(*_PARSE_ERRORS):  # another release's shape: see Raw JSON
        blocks.extend(since_discovery_lines(report))
    if isinstance(raw_commits := report.get("commits"), list):
        shas = [c.strip() for c in raw_commits if isinstance(c, str) and c.strip()]
        if shas:
            more = f" (+{len(shas) - _MAX_COMMITS} more)" if len(shas) > _MAX_COMMITS else ""
            blocks.append(
                Text(
                    f"Commits verified: {', '.join(f'`{c[:_SHORT]}`' for c in shas[:_MAX_COMMITS])}{more}"
                )
            )
    if (base := as_dict(report.get("base"))) and (b_commit := _s(base, "commit")):
        choice = _s(base, "choice")
        blocks.append(Text(f"Base `{b_commit[:_SHORT]}`" + (f" ({choice})" if choice else "")))
    if is_str_list(report.get("rules_changed")) and report["rules_changed"]:
        blocks.append(
            Text(f"rules changed since the Base: {', '.join(report['rules_changed'])}", "warn")
        )
    if msg := _s(report, "message"):
        subject, _, body = msg.partition("\n")
        blocks.append(Text(f"Commit message: {subject}"))
        if body.strip():
            blocks.append(Code(body.strip()))
    return ("Run", blocks)


@dataclass
class _VerifyBuckets:
    errored: list[Block]
    waivers: list[Block]
    regrades: list[Block]
    needs_you: list[Block]
    fixed: list[Block]
    non_blocking: list[Block]
    not_needed: list[Block]
    blocking_count: int = 0
    bad_findings: int = 0
    bad_waivers: int = 0
    has_open_review: bool = False
    had_malformed: bool = False


def _collect_regrade(row: Mapping[str, Any], buckets: _VerifyBuckets) -> None:
    raw = row.get("regrade")
    if raw is None:
        return
    if not isinstance(raw, Mapping):
        buckets.had_malformed = True
        return
    orig, sev, reason = (
        _s(raw, "original_severity").upper(),
        _s(raw, "severity").upper(),
        _s(raw, "reason"),
    )
    if not (orig and sev and reason):
        buckets.had_malformed = True
        return
    move = f"{orig} → {sev} (restored)" if orig == sev else f"{orig} → {sev}"
    fid, path, line = _s(row, "finding_id") or "?", _s(row, "file"), row.get("line")
    loc = f" {path}:{line}" if path and _strict_int(line) else (f" {path}" if path else "")
    summary = _s(row, "summary")
    tail = f": {summary}" if summary else ""
    buckets.regrades.append(Text(f"`{fid}`{loc} {move} re-graded{tail}; reason: {reason}", "warn"))


def _classify_finding(
    row: Mapping[str, Any], review: Mapping[str, Any], errored: bool, buckets: _VerifyBuckets
) -> None:
    raw_st = row.get("status")
    status = raw_st if isinstance(raw_st, str) and raw_st in _VERIFY_STATUSES else None
    blocking, sev_ok = _is_blocking(row.get("severity"), review.get("resolve"))
    if status is None or not sev_ok:
        buckets.had_malformed = True
    if not errored and "regrade" in row:
        _collect_regrade(row, buckets)
    if status == STATUS_WAIVED:
        return
    where, summary = _where_verify(row), _s(row, "summary")
    tail = f": {summary}" if summary else ""
    if errored or status is None:
        lbl = "unverified (review errored)" if errored else "unknown status"
        if blocking:
            buckets.blocking_count += 1
            buckets.needs_you.append(
                Text(f"{where} {lbl}{tail} ({_review_label(review)})", "fail")
            )
        else:
            buckets.non_blocking.append(Text(f"{where} {lbl}{tail}", "warn"))
    elif status == STATUS_FIXED:
        buckets.fixed.append(Text(f"{where} fixed{tail}", "met"))
    elif status in OPEN_STATUSES and blocking:
        buckets.blocking_count += 1
        buckets.needs_you.append(
            Text(
                f"{where} blocking{tail} ({_review_label(review)}, resolve {_s(review, 'resolve')})",
                "fail",
            )
        )
    else:
        word = "non-blocking" if status in OPEN_STATUSES else f"non-blocking, {status}"
        buckets.non_blocking.append(Text(f"{where} {word}{tail}", "warn"))


def _classify_waiver(
    waiver: Mapping[str, Any], by_id: Mapping[str, Mapping[str, Any]], buckets: _VerifyBuckets
) -> None:
    fid, acc = _s(waiver, "finding_id"), waiver.get("accepted")
    acc_ok = acc is True or acc is False or acc is None
    if not fid or not acc_ok:
        buckets.had_malformed = True
    word, tone = _WAIVER_MAP[acc] if acc_ok else ("unknown", "warn")
    row = by_id.get(fid)
    prefix = _where_verify(row) if row is not None else f"`{fid or '?'}`"
    summary = _s(row, "summary") if row is not None else ""
    parts = [f"{prefix} waiver {word}" + (f": {summary}" if summary else "")]
    if just := _s(waiver, "justification"):
        parts.append(f"justification: {just}")
    if ruling := _s(waiver, "ruling"):
        parts.append(f"ruling: {ruling}")
    buckets.waivers.append(Text("; ".join(parts), tone))


def _collect_review_entries(
    review: Mapping[str, Any],
    errored: bool,
    by_id: dict[str, Mapping[str, Any]],
    buckets: _VerifyBuckets,
) -> None:
    for key, is_waiver in (("introduced", False), ("waivers", True)):
        raw = review.get(key)
        if not is_waiver and review.get("outcome") != NOT_NEEDED and raw is None:
            buckets.had_malformed = True
            continue
        if raw is not None and not isinstance(raw, list):
            buckets.had_malformed = True
            continue
        for item in raw or ():
            if not isinstance(item, Mapping):
                buckets.had_malformed = True
                if is_waiver:
                    buckets.bad_waivers += 1
                else:
                    buckets.bad_findings += 1
                continue
            if is_waiver:
                _classify_waiver(item, by_id, buckets)
            else:
                if fid := _s(item, "finding_id"):
                    by_id[fid] = item
                _classify_finding(item, review, errored, buckets)


def _collect_verify_buckets(reviews: Sequence[Mapping[str, Any]]) -> _VerifyBuckets:
    buckets, by_id = _VerifyBuckets([], [], [], [], [], [], []), {}
    for review in reviews:
        err = review.get("error")
        bad_err = err is not None and not isinstance(err, str)
        if bad_err:
            buckets.had_malformed = True
        errored = _review_errored(review)
        if errored:
            detail = (
                "malformed error field"
                if bad_err
                else (_s(review, "error") or "verification failed")
            )
            buckets.errored.append(Text(f"{_review_label(review)}: {detail}", "fail"))
        if review.get("outcome") == OPEN:
            buckets.has_open_review = True
        if review.get("outcome") == NOT_NEEDED:
            buckets.not_needed.append(Text(f"{_review_label(review)}: no changed file"))
        _collect_review_entries(review, errored, by_id, buckets)
    if buckets.bad_findings:
        buckets.needs_you.append(
            Text(
                f"Omitted {buckets.bad_findings} malformed finding entries; inspect Raw JSON.",
                "warn",
            )
        )
    if buckets.bad_waivers:
        buckets.waivers.append(
            Text(
                f"Omitted {buckets.bad_waivers} malformed waiver entries; inspect Raw JSON.",
                "warn",
            )
        )
    return buckets


def _verify_state(
    report: Mapping[str, Any], buckets: _VerifyBuckets, *, stored: bool, requested: str
) -> tuple[str, str, str]:
    if report.get("lost_coverage"):  # it holds whatever else the run found
        return ("NOT REVIEWED", "fail", "Not Reviewed: review coverage reduced")
    return _verify_outcome_state(report, buckets, stored=stored, requested=requested)


def _verify_outcome_state(
    report: Mapping[str, Any], buckets: _VerifyBuckets, *, stored: bool, requested: str
) -> tuple[str, str, str]:
    outcome, unread = _s(report, "outcome"), ""
    try:
        unread = unread_reason(report)
    except _PARSE_ERRORS:
        buckets.had_malformed = True
    if buckets.errored or outcome == ERROR:
        state = ("NOT REVIEWED", "fail", "Not Reviewed: a verification failed")
    elif unread and outcome != PASS:
        state = ("NOT REVIEWED", "fail", f"Not Reviewed: {unread}")
    elif buckets.blocking_count:
        n = buckets.blocking_count
        state = (
            "NOT REVIEWED",
            "fail",
            f"Not Reviewed: {n} finding{'s' if n != 1 else ''} {'need' if n != 1 else 'needs'} you",
        )
    elif outcome == OPEN or buckets.has_open_review:
        state = ("NOT REVIEWED", "fail", "Not Reviewed: open findings remain")
    elif buckets.had_malformed:
        state = ("NEEDS REVIEW", "warn", "Needs Review: report contains malformed entries")
    elif not stored:
        state = ("NOT REVIEWED", "warn", "Not Reviewed: not stored (--target)")
    elif requested:
        state = ("NOT REVIEWED", "warn", f"Not Reviewed: requested Base {requested[:_SHORT]}")
    elif unread:
        state = ("NOT REVIEWED", "warn", f"Not Reviewed: {unread}")
    elif outcome == PASS:
        state = ("REVIEWED", "pass", "Reviewed")
    elif not outcome:
        state = ("NEEDS REVIEW", "warn", "Needs Review: missing overall outcome")
    else:
        state = ("NOT REVIEWED", "warn", f"Not Reviewed: outcome {outcome}")
    return state


def _render_review_verify(report: Mapping[str, Any], *, stored: bool) -> RootReportView | None:
    reviews = report.get("reviews")
    if (
        (not _s(report, "run_id") and not _s(report, "commit"))
        or not isinstance(reviews, list)
        or not all(isinstance(r, Mapping) for r in reviews)
    ):
        return None
    buckets = _collect_verify_buckets(reviews)
    base = as_dict(report.get("base")) or {}
    requested = "" if base.get("requested") is None else _s(base, "commit")
    pill, tone, state_text = _verify_state(report, buckets, stored=stored, requested=requested)
    coverage: list[Block] = []
    with contextlib.suppress(*_PARSE_ERRORS):  # another release's shape: see Raw JSON
        coverage = list(coverage_lines(report))
    sections: list[Section] = [
        _verify_run_section(report),
        ("Review coverage", coverage),
        ("Errored verifications", buckets.errored),
        ("Waivers", buckets.waivers),
        ("Re-grades", buckets.regrades),
        ("Needs you", buckets.needs_you),
        ("Fixed", buckets.fixed),
        ("Non-blocking: introduced", buckets.non_blocking),
        ("Reviews not needed", buckets.not_needed),
    ]
    return RootReportView(
        pill, tone, state_text, "", _render_sections([s for s in sections if s[1]])
    )


def render_root_report(
    endpoint: str, report: Mapping[str, Any], *, argv: Sequence[str] = ()
) -> RootReportView | None:
    """Render structured HTML for root-document Measurement and Review Job reports."""
    if endpoint == MEASURE_ENDPOINT:
        return _render_measure(report)
    if endpoint == REVIEW_ENDPOINT:
        stored, kind = not _has_target_option(argv), report.get("kind")
        if kind == DISCOVERY_KIND:
            return _render_review_discovery(report, stored=stored)
        if kind == VERIFY_KIND:
            return _render_review_verify(report, stored=stored)
    return None
