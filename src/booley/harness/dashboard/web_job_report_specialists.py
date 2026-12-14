"""Structured server-side HTML section renderers for built-in Specialists."""

from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from typing import Any

from booley.core.boundary import as_dict, as_int, as_str, as_str_list

_MAX_ROWS, _MAX_CELL, _MAX_POINTS, _MAX_SCOPE = 100, 500, 20, 5
_DASH = '<span class="muted">—</span>'
_TONES = frozenset({"success", "warning", "destructive", "neutral"})
_REV_SEV_ORDER = {"CRITICAL": 0, "MAJOR": 1, "MINOR": 2, "NIT": 3}
_REV_SEV_TONE = {"CRITICAL": "destructive", "MAJOR": "warning"}
_REV_STATUS_TONE = {
    "fixed": "success",
    "still_open": "destructive",
    "current": "warning",
    "open": "warning",
    "cant_tell": "warning",
}
_COV_TONES: dict[str, dict[str, str]] = {
    "closure_recommendation": {
        "coverage_ready": "success",
        "coverage_not_ready": "warning",
        "coverage_evidence_blocked": "destructive",
    },
    "eligibility": {"eligible": "success", "eligible_with_limits": "warning"},
    "source_access": {"verified": "success", "report_only": "warning"},
    "screening": {"forbidden": "destructive", "investigate": "warning"},
}


def _esc(v: object) -> str:
    return html.escape(str(v), quote=True)


def _clip_esc(s: str) -> str:
    return _esc(s if len(s) <= _MAX_CELL else s[:_MAX_CELL] + "…")


def _mono(s: str) -> str:
    return f'<span class="mono">{_clip_esc(s)}</span>'


def _s(m: Mapping[str, Any], k: str) -> str:
    return (as_str(m.get(k), "") or "").strip()


def _strs(v: object) -> list[str]:
    return [s.strip() for s in as_str_list(v) if s.strip()]


def _dicts(v: object) -> list[dict[str, Any]]:
    return [dict(r) for r in v if isinstance(r, Mapping)] if isinstance(v, list) else []


def _nint(v: object) -> int | None:
    return n if (n := as_int(v)) is not None and n >= 0 else None


def _pill(label: str, tone: str = "neutral") -> str:
    return f'<span class="pill pill-{tone if tone in _TONES else "neutral"}">{_esc(label)}</span>'


def _card(title: str, body: str) -> str:
    return f'<section class="card"><h2>{_esc(title)}</h2>{body}</section>'


def _cell(m: Mapping[str, Any], k: str, *, mono: bool = False) -> str:
    return (_mono(v) if mono else _clip_esc(v)) if (v := _s(m, k)) else _DASH


def _kv_card(title: str, items: Sequence[tuple[str, str]]) -> str:
    inner = "".join(f"<div><dt>{_esc(k)}</dt><dd>{v}</dd></div>" for k, v in items)
    return _card(title, f'<dl class="overview-grid">{inner}</dl>')


def _table(headers: Sequence[str], rows: Sequence[tuple[str, Sequence[str]]]) -> str:
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body = "".join(
        (f'<tr class="{c}">' if c in {"row-fail", "row-warn"} else "<tr>")
        + "".join(f"<td>{cell}</td>" for cell in cells)
        + "</tr>"
        for c, cells in rows
    )
    return f'<div class="table-wrap"><table class="report-table"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def _loc(fv: object, lv: object) -> str:
    if not (path := (as_str(fv, "") or "").strip()):
        return _DASH
    return _mono(f"{path}:{ln}" if (ln := _nint(lv)) and ln > 0 else path)


def _notes(shown: int, valid_total: int, raw_total: int, noun: str) -> str:
    trunc = (
        f'<p class="muted trunc-note">Showing {shown} of {valid_total} {_esc(noun)}.</p>'
        if valid_total > shown
        else ""
    )
    if (dropped := raw_total - valid_total) <= 0:
        return trunc
    w = "entry" if dropped == 1 else "entries"
    return f'{trunc}<p class="muted trunc-note">Omitted {dropped} malformed {_esc(noun)} {w}; inspect Raw JSON.</p>'


def _malformed_card(title: str, noun: str) -> str:
    return _card(
        title, f'<p class="muted">Malformed {_esc(noun)} entries omitted; inspect Raw JSON.</p>'
    )


def _reviewer_contract_items(contract: Mapping[str, Any]) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for k, lbl in (("category", "Category"), ("focus", "Focus")):
        if v := _s(contract, k):
            items.append((lbl, _clip_esc(v)))
    if scope := _strs(contract.get("scope")):
        extra = (
            f' <span class="muted">(+{len(scope) - _MAX_SCOPE} more)</span>'
            if len(scope) > _MAX_SCOPE
            else ""
        )
        items.append(("Scope", _mono(", ".join(scope[:_MAX_SCOPE])) + extra))
    if spec_src := _s(contract, "spec_source"):
        items.append(("Spec", _mono(spec_src)))
    elif spec_txt := _s(contract, "spec_text"):
        items.append(("Spec", _clip_esc(spec_txt)))
    guides = _strs(contract.get("declared_guides")) or list(
        dict.fromkeys(n for g in _dicts(contract.get("guides")) if (n := _s(g, "name")))
    )
    if guides:
        items.append(("Guides", _clip_esc(", ".join(guides))))
    return items


def _reviewer_summary_items(
    detail: Mapping[str, Any], contract: Mapping[str, Any], *, mode: str
) -> tuple[list[tuple[str, str]], bool]:
    items: list[tuple[str, str]] = []
    gate = detail.get("gate_passed")
    if outcome := _s(detail, "review_outcome"):
        tone = (
            "success"
            if outcome == "no_findings"
            else ("destructive" if gate is False else "warning")
            if outcome == "corrective"
            else "neutral"
        )
        items.append(("Outcome", _pill(outcome, tone)))
    if isinstance(gate, bool):
        items.append(
            ("Gate", _pill("passed" if gate else "failed", "success" if gate else "destructive"))
        )
    contract_items = _reviewer_contract_items(contract)
    has_signal = bool(items or contract_items)
    if resolved_mode := _s(detail, "mode") or _s(contract, "mode") or mode.strip():
        items.append(("Mode", _clip_esc(resolved_mode)))
    items.extend(contract_items)
    if recheck_of := _s(detail, "recheck_of"):
        items.append(("Re-check of", _mono(recheck_of)))
        has_signal = True
    for key, label, tone in (
        ("CRITICAL", "CRITICAL", "destructive"),
        ("MAJOR", "MAJOR", "warning"),
        ("MINOR", "MINOR", ""),
        ("NIT", "NIT", ""),
        ("issues", "Pending issues", ""),
        ("observation_count", "Observations", ""),
    ):
        if (n := _nint(detail.get(key))) is not None:
            items.append((label, _pill(str(n), tone) if tone and n > 0 else _mono(str(n))))
            has_signal = True
    return items, has_signal


def _render_reviewer_findings(raw_list: Sequence[object]) -> str:
    if not raw_list:
        return _card("Findings", '<p class="muted">No findings.</p>')
    if not (findings := _dicts(raw_list)):
        return _malformed_card("Findings", "findings")
    ordered = sorted(findings, key=lambda r: _REV_SEV_ORDER.get(_s(r, "severity").upper(), 4))
    shown = ordered[:_MAX_ROWS]
    rows: list[tuple[str, Sequence[str]]] = []
    for r in shown:
        sev = _s(r, "severity").upper()
        status = _s(r, "status") or _s(r, "disposition")
        row_cls = (
            ""
            if status in {"fixed", "waived"}
            else ("row-fail" if sev == "CRITICAL" else ("row-warn" if sev == "MAJOR" else ""))
        )
        cells = (
            _pill(sev or "unknown", _REV_SEV_TONE.get(sev, "neutral")),
            _pill(status, _REV_STATUS_TONE.get(status, "neutral")) if status else _DASH,
            _cell(r, "category"),
            _loc(r.get("file"), r.get("line")),
            _cell(r, "summary"),
            _cell(r, "fix_suggestion"),
        )
        rows.append((row_cls, cells))
    hdrs = ("Severity", "Status", "Category", "Location", "Summary", "Fix suggestion")
    return _card(
        "Findings",
        _table(hdrs, rows) + _notes(len(shown), len(findings), len(raw_list), "findings"),
    )


def _render_reviewer_regrades(raw_list: Sequence[object]) -> str | None:
    rows: list[tuple[str, Sequence[str]]] = []
    for item in _dicts(raw_list):
        rg = as_dict(item.get("regrade"))
        if rg is None:
            continue
        orig, sev, reason = (
            _s(rg, "original_severity").upper(),
            _s(rg, "severity").upper(),
            _s(rg, "reason"),
        )
        if not (orig and sev and reason):
            continue
        move = f"{orig} → {sev} (restored)" if orig == sev else f"{orig} → {sev}"
        rows.append(
            (
                "row-warn",
                (_cell(item, "finding_id", mono=True), _clip_esc(move), _clip_esc(reason)),
            )
        )
    if not rows:
        return None
    shown = rows[:_MAX_ROWS]
    note = _notes(len(shown), len(rows), len(rows), "re-grades")
    return _card("Re-grades", _table(("Finding ID", "Severity", "Reason"), shown) + note)


def _render_reviewer_refused_waivers(raw: Sequence[object]) -> str:
    if not (refused := _dicts(raw)):
        return _malformed_card("Refused Waivers", "refused waivers")
    shown = refused[:_MAX_ROWS]
    rows: list[tuple[str, Sequence[str]]] = [
        ("row-warn", (_cell(r, "finding_id", mono=True), _cell(r, "ruling"))) for r in shown
    ]
    note = _notes(len(shown), len(refused), len(raw), "refused waivers")
    return _card("Refused Waivers", _table(("Finding ID", "Ruling"), rows) + note)


def _render_reviewer(detail: Mapping[str, Any], *, mode: str = "") -> str | None:
    if _s(detail, "mode") == "dry_run" or mode.strip() == "dry_run":
        return None
    contract = as_dict(detail.get("contract")) or {}
    summary, has_signal = _reviewer_summary_items(detail, contract, mode=mode)
    raw_list = detail.get("issue_list")
    has_list_signal = isinstance(raw_list, list) and (not raw_list or bool(_dicts(raw_list)))
    if not has_signal and not has_list_signal:
        return None
    parts = [_kv_card("Review Summary", summary)] if summary else []
    if isinstance(raw_list, list):
        parts.append(_render_reviewer_findings(raw_list))
        if regrades_card := _render_reviewer_regrades(raw_list):
            parts.append(regrades_card)
    if isinstance(raw_refused := detail.get("refused_waivers"), list) and raw_refused:
        parts.append(_render_reviewer_refused_waivers(raw_refused))
    return "".join(parts)


def _format_target(value: object) -> str:
    if d := as_dict(value):
        sel, ident = _s(d, "selector"), _s(d, "identity")
        if sel and ident and sel != ident:
            return f'{_mono(sel)} <span class="muted">({_clip_esc(ident)})</span>'
        return _mono(sel or ident) if (sel or ident) else ""
    return _mono(t) if isinstance(value, str) and (t := value.strip()) else ""


def _format_point_ids(value: object) -> str:
    if not (pts := _strs(value)):
        return _DASH
    divs = [f"<div>{_mono(p)}</div>" for p in pts[:_MAX_POINTS]]
    if len(pts) > _MAX_POINTS:
        divs.append(f'<div class="muted">… and {len(pts) - _MAX_POINTS} more</div>')
    return f'<div class="cell-stack">{"".join(divs)}</div>'


def _render_cov_limitations(raw_lims: Sequence[object]) -> str:
    if not raw_lims:
        return ""
    if not (valid := _strs(raw_lims)):
        return _malformed_card("Limitations", "limitations")
    shown = valid[:_MAX_ROWS]
    lis = "".join(f"<li>{_clip_esc(item)}</li>" for item in shown)
    note = _notes(len(shown), len(valid), len(raw_lims), "limitations")
    return _card("Limitations", f'<ul class="report-list">{lis}</ul>' + note)


def _render_cov_point_table(
    title: str, noun: str, header: str, key: str, raw: Sequence[object]
) -> str:
    if not raw:
        return _card(title, f'<p class="muted">No {_esc(noun)}.</p>')
    if not (items := _dicts(raw)):
        return _malformed_card(title, noun)
    shown = items[:_MAX_ROWS]
    rows: list[tuple[str, Sequence[str]]] = [
        ("", (_cell(r, key), _format_point_ids(r.get("point_ids")))) for r in shown
    ]
    return _card(
        title, _table((header, "Point IDs"), rows) + _notes(len(shown), len(items), len(raw), noun)
    )


def _render_cov_waivers(raw: Sequence[object]) -> str:
    if not raw:
        return _card("Waiver Candidates", '<p class="muted">No Waiver Candidates.</p>')
    if not (items := _dicts(raw)):
        return _malformed_card("Waiver Candidates", "Waiver Candidates")
    shown = items[:_MAX_ROWS]
    has_screen = any(_s(r, "screening") or _s(r, "screening_reason") for r in shown)
    headers: tuple[str, ...] = ("Point ID", "Reason", "Evidence", "Source-line digest")
    headers = (*headers, "Screening") if has_screen else headers
    rows: list[tuple[str, Sequence[str]]] = []
    for r in shown:
        screen, s_reason = _s(r, "screening"), _s(r, "screening_reason")
        row_cls = (
            "row-fail"
            if screen == "forbidden"
            else ("row-warn" if screen == "investigate" else "")
        )
        cells = [
            _cell(r, "point_id", mono=True),
            _cell(r, "reason"),
            _cell(r, "evidence"),
            _cell(r, "source_lines_sha256", mono=True),
        ]
        if has_screen:
            tone = _COV_TONES["screening"].get(screen, "neutral")
            segs = [
                f"<div>{_pill(screen, tone)}</div>" if screen else "",
                f"<div>{_clip_esc(s_reason)}</div>" if s_reason else "",
            ]
            inner = "".join(segs)
            cells.append(f'<div class="cell-stack">{inner}</div>' if inner else _DASH)
        rows.append((row_cls, cells))
    note = _notes(len(shown), len(items), len(raw), "Waiver Candidates")
    return _card("Waiver Candidates", _table(headers, rows) + note)


def _render_coverage_analyst(detail: Mapping[str, Any]) -> str | None:
    summary: list[tuple[str, str]] = []
    for key, label in (
        ("closure_recommendation", "Closure recommendation"),
        ("eligibility", "Eligibility"),
        ("source_access", "Source access"),
    ):
        if val := _s(detail, key):
            summary.append((label, _pill(val, _COV_TONES[key].get(val, "neutral"))))
    if target_html := _format_target(detail.get("target")):
        summary.append(("Target", target_html))
    if rec_id := _s(detail, "coverage_record_id"):
        summary.append(("Coverage Record", _mono(rec_id)))
    raw_lims, raw_recs = detail.get("limitations"), detail.get("recommendations")
    raw_hyps, raw_waivers = detail.get("hypotheses"), detail.get("waiver_candidates")
    has_list = (isinstance(raw_lims, list) and bool(_strs(raw_lims))) or any(
        isinstance(x, list) and (not x or bool(_dicts(x)))
        for x in (raw_recs, raw_hyps, raw_waivers)
    )
    if not summary and not has_list:
        return None
    parts = [_kv_card("Coverage Analysis", summary)] if summary else []
    if isinstance(raw_lims, list) and (lims_html := _render_cov_limitations(raw_lims)):
        parts.append(lims_html)
    for title, noun, hdr, key, raw in (
        ("Recommendations", "recommendations", "Action", "action", raw_recs),
        ("Hypotheses", "hypotheses", "Explanation", "explanation", raw_hyps),
    ):
        if isinstance(raw, list):
            parts.append(_render_cov_point_table(title, noun, hdr, key, raw))
    if isinstance(raw_waivers, list):
        parts.append(_render_cov_waivers(raw_waivers))
    return "".join(parts) or None


def render_specialist_sections(
    endpoint: str, detail: Mapping[str, Any], *, mode: str = ""
) -> str | None:
    """Return structured HTML sections for built-in Specialists, or None for generic fallback."""
    if endpoint == "reviewer":
        return _render_reviewer(detail, mode=mode)
    if endpoint == "coverage_analyst":
        return _render_coverage_analyst(detail)
    return None
