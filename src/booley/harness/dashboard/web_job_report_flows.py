"""Structured server-side HTML section renderers for built-in Booley Flows."""

from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from typing import Any

from booley.core.boundary import as_int, as_str

_MAX_ROWS, _MAX_CELL = 100, 500
_DASH = '<span class="muted">—</span>'
_TONES = frozenset({"success", "warning", "destructive", "neutral"})
_MUT_ORDER = {"not_detected": 0, "inconclusive": 1, "untested": 2, "detected": 3}
_MUT_TONE = {"not_detected": "destructive", "detected": "success", "inconclusive": "warning"}


def _esc(v: object) -> str:
    return html.escape(str(v), quote=True)


def _clip(s: str) -> str:
    return s if len(s) <= _MAX_CELL else s[:_MAX_CELL] + "…"


def _mono(s: str) -> str:
    return f'<span class="mono">{_esc(_clip(s))}</span>'


def _s(m: Mapping[str, Any], k: str) -> str:
    return (as_str(m.get(k), "") or "").strip()


def _dicts(v: object) -> list[dict[str, Any]]:
    return [dict(r) for r in v if isinstance(r, Mapping)] if isinstance(v, list) else []


def _nint(v: object) -> int | None:
    n = as_int(v)
    return n if n is not None and n >= 0 else None


def _pill(label: str, tone: str = "neutral") -> str:
    cls = tone if tone in _TONES else "neutral"
    return f'<span class="pill pill-{cls}">{_esc(label)}</span>'


def _card(title: str, body: str) -> str:
    return f'<section class="card"><h2>{_esc(title)}</h2>{body}</section>'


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
    path = (as_str(fv, "") or "").strip()
    if not path:
        return _DASH
    ln = _nint(lv)
    return _mono(f"{path}:{ln}" if ln is not None else path)


def _trunc(shown: int, total: int, flag: bool, noun: str) -> str:
    if total > shown:
        return f'<p class="muted trunc-note">Showing {shown} of {total} {_esc(noun)}.</p>'
    return (
        f'<p class="muted trunc-note">Showing first {shown} {_esc(noun)} (truncated).</p>'
        if flag
        else ""
    )


def _render_mutants_table(classified: Sequence[Mapping[str, Any]]) -> str:
    shown = sorted(classified, key=lambda m: _MUT_ORDER.get(_s(m, "status"), 2))[:_MAX_ROWS]
    rows: list[tuple[str, Sequence[str]]] = []
    for m in shown:
        st, mid, idx = _s(m, "status") or "untested", _s(m, "id"), _nint(m.get("index"))
        lbl = mid or (f"#{idx}" if idx is not None else "—")
        bits: list[str] = []
        if killer := _s(m, "first_killing_test"):
            bits.append(f"Killed by {_esc(_clip(killer))}")
        if m.get("timed_out") is True:
            bits.append(_pill("timed out", "warning"))
        if sn := _s(m, "sim_output_snippet"):
            bits.append(f'<code class="mono">{_esc(_clip(sn))}</code>')
        cls = "row-fail" if st == "not_detected" else ("row-warn" if st == "inconclusive" else "")
        d_cell = (
            f'<div class="cell-stack">{"".join(f"<div>{b}</div>" for b in bits)}</div>'
            if bits
            else _DASH
        )
        sp, cat = _pill(st, _MUT_TONE.get(st, "neutral")), _esc(_s(m, "category") or "—")
        rows.append((cls, (_mono(lbl), sp, cat, _loc(m.get("file"), m.get("line")), d_cell)))
    return _card(
        "Mutants",
        _table(("Mutant", "Status", "Category", "Location", "Detail"), rows)
        + _trunc(len(shown), len(classified), False, "mutants"),
    )


def _mutation_summary(detail: Mapping[str, Any]) -> list[tuple[str, str]]:
    det, ndet, mdet, val, sc, req = (
        _nint(detail.get(k))
        for k in (
            "detected",
            "not_detected",
            "min_detected",
            "total_valid",
            "total_scored",
            "total_requested",
        )
    )
    items: list[tuple[str, str]] = []
    if det is not None or val is not None:
        items.append(
            ("Detected", f"{det if det is not None else '?'} / {val if val is not None else '?'}")
        )
    for lbl, v in (("Minimum detected", mdet), ("Not detected", ndet), ("Requested", req)):
        if v is not None:
            items.append((lbl, str(v)))
    if sc is not None and sc != val:
        items.append(("Scored", str(sc)))
    if detail.get("failed") is True:
        if ph := _s(detail, "phase"):
            items.append(("Failure phase", ph))
        if rsn := _s(detail, "reason"):
            items.append(("Failure reason", _clip(rsn)))
    return items


def _render_mutation(detail: Mapping[str, Any]) -> str | None:
    if _s(detail, "mode") == "dry_run":
        return None
    has_run = any(
        _nint(detail.get(k)) is not None
        for k in ("detected", "not_detected", "total_valid", "total_scored", "total_requested")
    )
    has_fail = detail.get("failed") is True and bool(_s(detail, "phase") or _s(detail, "reason"))
    classified = _dicts(detail.get("classified"))
    raw_surv = detail.get("survivors")
    survivors = (
        [s.strip() for s in raw_surv if isinstance(s, str) and s.strip()]
        if isinstance(raw_surv, list)
        else []
    )
    if not has_run and not has_fail and not classified and not survivors:
        return None
    items = _mutation_summary(detail)
    kv = (
        '<dl class="overview-grid">'
        + "".join(f"<div><dt>{_esc(k)}</dt><dd>{_esc(v)}</dd></div>" for k, v in items)
        + "</dl>"
    )
    sections = [_card("Mutation Summary", kv)] if items else []
    if classified:
        sections.append(_render_mutants_table(classified))
    elif survivors:
        shown = survivors[:_MAX_ROWS]
        lis = "".join(f'<li class="row-fail">{_esc(_clip(s))}</li>' for s in shown)
        sections.append(
            _card(
                "Surviving Mutants",
                f'<ul class="report-list">{lis}</ul>'
                + _trunc(len(shown), len(survivors), False, "survivors"),
            )
        )
    return "".join(sections)


def render_flow_sections(endpoint: str, detail: Mapping[str, Any]) -> str | None:
    """Render structured HTML cards for a built-in Booley Flow, or ``None`` for generic fallback."""
    if endpoint == "mutation":
        return _render_mutation(detail)
    return None
