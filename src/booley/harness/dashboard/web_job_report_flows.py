"""Structured server-side HTML section renderers for built-in Booley Flows."""

from __future__ import annotations

import html
import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from booley.core.boundary import as_dict, as_float, as_int, as_str, as_str_list

_MAX_ROWS, _MAX_CELL = 100, 500
_DASH = '<span class="muted">—</span>'
_TONES = frozenset({"success", "warning", "destructive", "neutral"})
_BAD_FUNC = frozenset({"fail", "inconclusive", "not_observed"})
_BAD_EXEC = frozenset(
    {
        "error",
        "timeout",
        "cancelled",
        "crash",
        "aborted",
        "setup_error",
        "blocked_by_build",
        "not_run",
    }
)
_BAD_ASRT = frozenset({"fail", "dirty"})
_BAD_COL = frozenset({"collector_error", "incomplete", "incompatible"})
_GRADE_TONE = {
    "pass": "success",
    "warn": "warning",
    "fail": "destructive",
    "error": "destructive",
    "inconclusive": "destructive",
    "blocked": "destructive",
}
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


def _strs(v: object) -> list[str]:
    return [s.strip() for s in as_str_list(v) if s.strip()]


def _dicts(v: object) -> list[dict[str, Any]]:
    return [dict(r) for r in v if isinstance(r, Mapping)] if isinstance(v, list) else []


def _nint(v: object) -> int | None:
    n = as_int(v)
    return n if n is not None and n >= 0 else None


def _fmt(v: object, unit: str = "") -> str | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        t = str(v)
    else:
        num = as_float(v)
        if num is None:
            return None
        t = (
            "0"
            if num == 0
            else (
                format(Decimal(str(num)).normalize(), "f") if 1e-6 <= abs(num) < 1e9 else str(num)
            )
        )
    return f"{t}{unit}" if unit else t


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


def _detail_cell(v: object) -> str:
    if isinstance(v, str):
        return _esc(_clip(t)) if (t := v.strip()) else _DASH
    if isinstance(v, (dict, list)) and v:
        return f'<code class="mono">{_esc(_clip(json.dumps(v, ensure_ascii=False)))}</code>'
    return _DASH


def _named_targets(v: object) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    if isinstance(v, Mapping):
        for k, x in v.items():
            if isinstance(k, str) and (n := k.strip()) and isinstance(x, Mapping):
                out.append((n, dict(x)))
    elif isinstance(v, list):
        for x in v:
            if isinstance(x, Mapping) and (n := _s(x, "target") or _s(x, "name")):
                out.append((n, dict(x)))
            elif isinstance(x, str) and (n := x.strip()):
                out.append((n, {}))
    return out


def _trunc(shown: int, total: int, flag: bool, noun: str) -> str:
    if total > shown:
        return f'<p class="muted trunc-note">Showing {shown} of {total} {_esc(noun)}.</p>'
    return (
        f'<p class="muted trunc-note">Showing first {shown} {_esc(noun)} (truncated).</p>'
        if flag
        else ""
    )


def _obs_failed(o: Mapping[str, Any]) -> bool:
    return (
        _s(o, "functional") in _BAD_FUNC
        or _s(o, "execution") in _BAD_EXEC
        or _s(o, "assertions") in _BAD_ASRT
    )


def _sum_nint(m: Mapping[str, Any], keys: frozenset[str] | None = None) -> int:
    total = 0
    for k, v in m.items():
        if isinstance(k, str) and (keys is None or k in keys):
            n = _nint(v)
            if n is not None:
                total += n
    return total


def _sim_counts(
    rec: Mapping[str, Any], obs: Sequence[Mapping[str, Any]]
) -> tuple[str, str, str, int]:
    cnt = as_dict(rec.get("observation_counts")) or {}
    fn = as_dict(cnt.get("functional")) or {}
    ft, fb = _sum_nint(fn), _sum_nint(fn, _BAD_FUNC)
    eb = _sum_nint(as_dict(cnt.get("execution")) or {}, _BAD_EXEC)
    ab = _sum_nint(as_dict(cnt.get("assertions")) or {}, _BAD_ASRT)
    obs_f = sum(1 for r in obs if _obs_failed(r))
    obs_tot = _nint(rec.get("observation_total")) or 0
    total = max(ft, fb, eb, ab, obs_tot, len(obs))
    if (rec.get("observations_truncated") is not True and len(obs) == total and obs) or (
        ft == 0 and eb == 0 and ab == 0
    ):
        return str(max(0, len(obs) - obs_f)), str(obs_f), str(len(obs)), obs_f
    f_lo, f_hi = min(total, max(fb, eb, ab, obs_f)), min(total, fb + eb + ab)
    p_raw = _nint(fn.get("pass"))
    p_hi = min(p_raw, max(0, total - f_lo)) if p_raw is not None else max(0, total - f_lo)
    if f_lo < f_hi:
        return f"≤{p_hi}", f"≥{f_lo}", str(total), f_lo
    return str(p_hi), str(f_lo), str(total), f_lo


def _render_coverage(targets: Sequence[tuple[str, dict[str, Any]]]) -> str:
    built: list[tuple[int, str, Sequence[str]]] = []
    for name, d in targets:
        ev, col, err, parts, unmet = (
            _s(d, "evaluation"),
            _s(d, "collection"),
            _s(d, "error"),
            [],
            False,
        )
        for mn, mv in (as_dict(d.get("coverage_metrics")) or {}).items():
            if not isinstance(mn, str) or not (m := as_dict(mv)):
                continue
            pct, thr = _fmt(m.get("percent"), "%") or "n/a", _fmt(m.get("threshold"), "%")
            met = m.get("met") if isinstance(m.get("met"), bool) else None
            unmet = unmet or (met is False)
            ln = f"{_esc(mn)}: {_esc(pct)}" + (f" vs {_esc(thr)}" if thr else "")
            if met is not None:
                ln += " " + _pill("met" if met else "unmet", "success" if met else "destructive")
            parts.append(f"<div>{ln}</div>")
        if err:
            parts.append(f'<div class="cell-fail">{_esc(_clip(err))}</div>')
        cell = f'<div class="cell-stack">{"".join(parts)}</div>' if parts else _DASH
        bad_col = col in _BAD_COL
        bad = ev in {"fail", "blocked", "error"} or bad_col or bool(err) or unmet
        sim_c = _esc(_s(d, "simulation") or "—")
        col_c = _pill(col, "destructive") if bad_col else _esc(col or "—")
        ev_p = _pill(ev or "unknown", _GRADE_TONE.get(ev, "neutral"))
        built.append(
            (0 if bad else 1, "row-fail" if bad else "", (_mono(name), sim_c, col_c, ev_p, cell))
        )
    shown = sorted(built, key=lambda x: x[0])[:_MAX_ROWS]
    rows = [(cls, cells) for _, cls, cells in shown]
    return _card(
        "Coverage",
        _table(("Target", "Simulation", "Collection", "Evaluation", "Metrics"), rows)
        + _trunc(len(shown), len(targets), False, "targets"),
    )


def _render_obs_card(
    title: str, rec: Mapping[str, Any], obs_rows: Sequence[Mapping[str, Any]]
) -> str:
    shown = sorted(obs_rows, key=lambda r: 0 if _obs_failed(r) else 1)[:_MAX_ROWS]
    rows: list[tuple[str, Sequence[str]]] = []
    for o in shown:
        fn, ex, a = _s(o, "functional"), _s(o, "execution"), _s(o, "assertions")
        fn_h = _pill(fn or "unknown", _GRADE_TONE.get(fn, "neutral"))
        if ex in _BAD_EXEC:
            fn_h += " " + _pill(ex, "destructive")
        a_t = "success" if a == "clean" else ("destructive" if a in _BAD_ASRT else "neutral")
        fails = list(
            dict.fromkeys(v for k in ("failure_class", "failure_kind") if (v := _s(o, k)))
        )
        cyc = _nint(o.get("cycle_count"))
        c_test, c_asrt = _mono(_s(o, "test") or "—"), _pill(a, a_t) if a else _DASH
        c_fail = _esc(" · ".join(fails)) if fails else _DASH
        c_cyc = _mono(str(cyc)) if cyc is not None else _DASH
        rows.append(
            (
                "row-fail" if _obs_failed(o) else "",
                (c_test, fn_h, c_asrt, c_fail, c_cyc, _detail_cell(o.get("detail"))),
            )
        )
    total = max(_nint(rec.get("observation_total")) or 0, len(obs_rows))
    note = _trunc(len(shown), total, rec.get("observations_truncated") is True, "observations")
    return _card(
        title,
        _table(("Test", "Functional", "Assertions", "Failure", "Cycles", "Detail"), rows) + note,
    )


def _render_sim_records(targets: Sequence[tuple[str, dict[str, Any]]]) -> str:
    prepared: list[
        tuple[int, str, dict[str, Any], list[dict[str, Any]], tuple[str, str, str, int], str]
    ] = []
    for name, rec in targets:
        obs = _dicts(rec.get("observations"))
        counts = _sim_counts(rec, obs)
        g = _s(rec, "grade")
        rank = (
            0
            if g in {"fail", "error", "inconclusive"} or counts[3] > 0
            else (1 if g == "warn" else 2)
        )
        prepared.append((rank, name, rec, obs, counts, g))
    shown = sorted(prepared, key=lambda x: x[0])[:_MAX_ROWS]
    t_rows: list[tuple[str, Sequence[str]]] = []
    cards: list[str] = []
    for rank, name, rec, obs, (p_s, f_s, tot_s, _), g in shown:
        ws = _strs(rec.get("warnings"))
        wc = f"{len(ws)}: {_esc(_clip('; '.join(ws[:3])))}" if ws else "0"
        if rec.get("complete") is False:
            wc += " " + _pill("incomplete", "warning")
        cls = "row-fail" if rank == 0 else ("row-warn" if rank == 1 else "")
        gp = _pill(g or "unknown", _GRADE_TONE.get(g, "neutral"))
        t_rows.append((cls, (_mono(name), gp, _mono(p_s), _mono(f_s), _mono(tot_s), wc)))
        if obs:
            cards.append(
                _render_obs_card(
                    f"Test Runs · {name}" if len(targets) > 1 else "Test Runs", rec, obs
                )
            )
    return _card(
        "Simulation Targets",
        _table(("Target", "Grade", "Passed", "Failed", "Total", "Warnings"), t_rows)
        + _trunc(len(shown), len(targets), False, "targets"),
    ) + "".join(cards)


def _render_elab(targets: Sequence[tuple[str, dict[str, Any]]]) -> str:
    rows: list[tuple[str, Sequence[str]]] = []
    for name, d in sorted(targets, key=lambda t: 0 if t[1].get("passed") is False else 1)[
        :_MAX_ROWS
    ]:
        p = d.get("passed")
        st = "pass" if p is True else ("fail" if p is False else _s(d, "verdict") or "unknown")
        sp = _pill(st, _GRADE_TONE.get(st, "neutral"))
        rows.append(
            (
                "row-fail" if p is False else "",
                (
                    _mono(name),
                    sp,
                    _esc(_s(d, "eda_tool") or "—"),
                    _esc(_s(d, "failure_class") or "—"),
                    _detail_cell(d.get("reason")),
                ),
            )
        )
    return _card(
        "Elaboration Check",
        _table(("Target", "Status", "EDA tool", "Failure class", "Reason"), rows),
    )


def _render_legacy_sim(detail: Mapping[str, Any]) -> str:
    tot, p = _nint(detail.get("targets")), _nint(detail.get("targets_passed"))
    items = [("Targets passed", f"{p if p is not None else '?'} / {tot}")]
    if (ef := _nint(detail.get("elab_failed"))) is not None:
        items.append(("Elaboration failed", str(ef)))
    body = (
        '<dl class="overview-grid">'
        + "".join(f"<div><dt>{_esc(k)}</dt><dd>{_esc(v)}</dd></div>" for k, v in items)
        + "</dl>"
    )
    if cycs := _dicts(detail.get("cycle_counts")):
        rows: list[tuple[str, Sequence[str]]] = []
        for r in sorted(cycs, key=lambda x: 0 if _s(x, "verdict").upper() != "PASS" else 1)[
            :_MAX_ROWS
        ]:
            v = _s(r, "verdict") or "unknown"
            bad, c = v.upper() != "PASS", _nint(r.get("cycles"))
            vp = _pill(v, "destructive" if bad else "success")
            rows.append(
                (
                    "row-fail" if bad else "",
                    (
                        _mono(_s(r, "target") or "—"),
                        _mono(_s(r, "test") or "—"),
                        vp,
                        _mono(str(c)) if c is not None else _DASH,
                    ),
                )
            )
        body += _table(("Target", "Test", "Verdict", "Cycles"), rows)
    return _card("Simulation (Legacy)", body)


def _render_sim(detail: Mapping[str, Any]) -> str | None:
    if not as_dict(detail.get("records")) and as_dict(detail.get("campaigns")):
        return '<section class="card report-warning" role="alert"><strong>Older simulation report</strong><p>Written by an older Booley and no longer supported; delete its Simulation invocation directory and start a fresh run.</p></section>'
    parts: list[str] = []
    if detail.get("coverage") is True and (ct := _named_targets(detail.get("targets"))):
        parts.append(_render_coverage(ct))
    if rt := _named_targets(detail.get("records")):
        parts.append(_render_sim_records(rt))
    if parts:
        return "".join(parts)
    if _s(detail, "mode").replace("_", "-").startswith("elab-only") and (
        et := _named_targets(detail.get("targets"))
    ):
        return _render_elab(et)
    return _render_legacy_sim(detail) if _nint(detail.get("targets")) is not None else None


def _lint_counts(
    t: str, n_t: int, detail: Mapping[str, Any], findings: Sequence[Mapping[str, Any]]
) -> tuple[int | None, int | None]:
    if by_t := as_dict((as_dict(detail.get("findings_by_target")) or {}).get(t)):
        return _nint(by_t.get("warnings")), _nint(by_t.get("errors"))
    tm = as_dict((as_dict(detail.get("metrics")) or {}).get(t)) or {}
    pl = as_dict(tm.get("plain")) or {}
    tw = _nint(detail.get("total_warnings"))
    if n_t == 1 and (tw is not None or isinstance(detail.get("findings"), list)):
        err_rows = sum(1 for f in findings if _s(f, "severity") == "error")
        ft = _nint(detail.get("findings_total"))
        rem = max(0, ft - tw) if ft is not None and tw is not None else 0
        unavail = 1 if tm.get("unavailable") is not None else 0
        m_err = _nint(pl.get("errors")) or 0
        return (tw if tw is not None else _nint(pl.get("warnings"))), max(
            err_rows, rem, unavail, m_err
        )
    return _nint(pl.get("warnings")), _nint(pl.get("errors"))


def _render_lint_findings(detail: Mapping[str, Any], findings: Sequence[Mapping[str, Any]]) -> str:
    if not findings:
        return _card("Lint Findings", '<p class="muted">No lint findings.</p>')
    shown = sorted(findings, key=lambda f: 0 if _s(f, "severity") == "error" else 1)[:_MAX_ROWS]
    rows: list[tuple[str, Sequence[str]]] = []
    for r in shown:
        sev = _s(r, "severity") or "info"
        tone = "destructive" if sev == "error" else ("warning" if sev == "warning" else "neutral")
        c_rule, c_loc, c_tgt = (
            _mono(_s(r, "rule") or "—"),
            _loc(r.get("file"), r.get("line")),
            _mono(_s(r, "target") or "—"),
        )
        rows.append(
            (
                "row-fail" if sev == "error" else "",
                (_pill(sev, tone), c_rule, c_loc, c_tgt, _detail_cell(r.get("message"))),
            )
        )
    total = max(_nint(detail.get("findings_total")) or 0, len(findings))
    note = _trunc(len(shown), total, detail.get("findings_truncated") is True, "findings")
    return _card(
        "Lint Findings", _table(("Severity", "Rule", "Location", "Target", "Message"), rows) + note
    )


def _render_lint_targets(
    names: Sequence[str],
    tools: Mapping[str, Any],
    detail: Mapping[str, Any],
    findings: Sequence[Mapping[str, Any]],
) -> str:
    rows: list[tuple[str, Sequence[str]]] = []
    for n in names[:_MAX_ROWS]:
        w, e = _lint_counts(n, len(names), detail, findings)
        cls = "row-fail" if (e or 0) > 0 else ("row-warn" if (w or 0) > 0 else "")
        c_tool = _esc(as_str(tools.get(n), "") or "—")
        cw, ce = str(w) if w is not None else _DASH, str(e) if e is not None else _DASH
        rows.append((cls, (_mono(n), c_tool, cw, ce)))
    return _card(
        "Lint Targets",
        _table(("Target", "Linter", "Warnings", "Errors"), rows)
        + _trunc(len(rows), len(names), False, "targets"),
    )


def _render_lint(detail: Mapping[str, Any]) -> str | None:
    if "plan" in detail:
        return None
    tw = _nint(detail.get("total_warnings"))
    tools = as_dict(detail.get("eda_tools")) or {}
    by_t = as_dict(detail.get("findings_by_target")) or {}
    has_f, findings, t_list = (
        isinstance(detail.get("findings"), list),
        _dicts(detail.get("findings")),
        _strs(detail.get("targets")),
    )
    if tw is None and not (tools or by_t or has_f or t_list):
        return None
    names = list(
        dict.fromkeys(
            [
                *[k.strip() for k in (*by_t, *tools) if isinstance(k, str) and k.strip()],
                *t_list,
                *[t for f in findings if (t := _s(f, "target"))],
            ]
        )
    )
    sections: list[str] = []
    if names:
        sections.append(_render_lint_targets(names, tools, detail, findings))
    elif tw is not None:
        sections.append(
            _card(
                "Lint Targets",
                f'<dl class="overview-grid"><div><dt>Total warnings</dt><dd>{tw}</dd></div></dl>',
            )
        )
    if has_f:
        sections.append(_render_lint_findings(detail, findings))
    return "".join(sections)


def _impl_area(ep: str, m: Mapping[str, Any], conds: Mapping[str, Any]) -> str:
    specs = (
        (
            ("area_kge", " kGE"),
            ("area_um2", " µm²"),
            ("cell_count", " cells"),
            ("cells", " cells"),
            ("wire_count", " wires"),
        )
        if ep == "synth"
        else (
            ("lut_count", " LUTs"),
            ("ff_count", " FFs"),
            ("bram_count", " BRAMs"),
            ("dsp_count", " DSPs"),
        )
    )
    parts: list[str] = []
    for k, u in specs:
        if k == "cells" and any(p.endswith(" cells") for p in parts):
            continue
        if (val := _fmt(m.get(k), u)) is not None:
            parts.append(val)
    for ck in ("latches", "comb_loops", "multi_driven"):
        v = _nint(conds.get(ck)) if _nint(conds.get(ck)) is not None else _nint(m.get(ck))
        if v is not None and v > 0:
            parts.append(f"{v} {ck}")
    return _esc(" · ".join(parts)) if parts else _DASH


def _impl_timing(m: Mapping[str, Any]) -> str:
    specs = (
        ("wns_ns", "WNS", " ns"),
        ("tns_ns", "TNS", " ns"),
        ("whs_ns", "WHS", " ns"),
        ("fmax_mhz", "Fmax", " MHz"),
        ("reg2reg_fmax_mhz", "Fmax", " MHz"),
        ("estimated_fmax_mhz", "Est Fmax", " MHz"),
        ("critical_path_ps", "Crit", " ps"),
    )
    parts: list[str] = []
    for k, lbl, u in specs:
        if k == "reg2reg_fmax_mhz" and any(p.startswith("Fmax ") for p in parts):
            continue
        if (val := _fmt(m.get(k), u)) is not None:
            parts.append(f"{lbl} {val}")
    return _esc(" · ".join(parts)) if parts else _DASH


def _render_per_clock(targets: Sequence[tuple[str, dict[str, Any]]]) -> str:
    entries: list[tuple[str, str, dict[str, Any]]] = []
    for tn, d in targets:
        for ck, cv in (as_dict((as_dict(d.get("metrics")) or {}).get("per_clock")) or {}).items():
            if isinstance(ck, str) and ck.strip() and isinstance(cv, Mapping):
                entries.append((tn, ck.strip(), dict(cv)))
    if not entries:
        return ""
    has_tns = any(_fmt(c.get("tns_ns")) is not None for _, _, c in entries)
    has_whs = any(_fmt(c.get("whs_ns")) is not None for _, _, c in entries)
    has_crit = any(_fmt(c.get("critical_path_ps")) is not None for _, _, c in entries)
    hdrs = [
        "Target",
        "Clock",
        "WNS",
        *(["TNS"] if has_tns else []),
        *(["WHS"] if has_whs else []),
        "Fmax",
        "Target / Period",
        *(["Critical path"] if has_crit else []),
    ]
    rows: list[tuple[str, Sequence[str]]] = []
    for tn, clk, c in entries[:_MAX_ROWS]:
        neg = any(
            (v := as_float(c.get(k))) is not None and v < 0 for k in ("wns_ns", "tns_ns", "whs_ns")
        )
        tp = [p for p in (_fmt(c.get("target_mhz"), " MHz"), _fmt(c.get("period_ns"), " ns")) if p]
        cells = [_mono(tn), _mono(clk), _esc(_fmt(c.get("wns_ns"), " ns") or "—")]
        if has_tns:
            cells.append(_esc(_fmt(c.get("tns_ns"), " ns") or "—"))
        if has_whs:
            cells.append(_esc(_fmt(c.get("whs_ns"), " ns") or "—"))
        cells.extend(
            (_esc(_fmt(c.get("fmax_mhz"), " MHz") or "—"), _esc(" / ".join(tp)) if tp else _DASH)
        )
        if has_crit:
            cells.append(_esc(_fmt(c.get("critical_path_ps"), " ps") or "—"))
        rows.append(("row-fail" if neg else "", cells))
    return _card("Per-Clock Timing", _table(hdrs, rows))


def _render_implementation(ep: str, detail: Mapping[str, Any]) -> str | None:
    targets = _named_targets((as_dict(detail.get("implementation")) or {}).get("results"))
    if not targets:
        return None
    rows: list[tuple[str, Sequence[str]]] = []
    for name, data in targets[:_MAX_ROWS]:
        st, m = as_dict(data.get("status")) or {}, as_dict(data.get("metrics")) or {}
        conds, comp = as_dict(data.get("conditions")) or {}, as_dict(data.get("comparison")) or {}
        g, infra = _s(st, "grade"), _s(st, "infra_error")
        fails, basis, warns = (
            _strs(st.get("failure_reasons")),
            _strs(comp.get("basis_errors")),
            _strs(st.get("warning_reasons")),
        )
        reasons = (
            [f'<div class="cell-fail">Infra error: {_esc(_clip(infra))}</div>'] if infra else []
        )
        reasons.extend(f'<div class="cell-fail">{_esc(_clip(r))}</div>' for r in (*fails, *basis))
        reasons.extend(f'<div class="cell-warn">{_esc(_clip(r))}</div>' for r in warns)
        cls = (
            "row-fail"
            if g in {"fail", "error"} or infra or fails or basis
            else ("row-warn" if g == "warn" or warns else "")
        )
        r_cell = f'<div class="cell-stack">{"".join(reasons)}</div>' if reasons else _DASH
        gp = _pill(g or "unknown", _GRADE_TONE.get(g, "neutral"))
        rows.append((cls, (_mono(name), gp, _impl_area(ep, m, conds), _impl_timing(m), r_cell)))
    title, col = (
        ("ASIC Synthesis Targets", "Area") if ep == "synth" else ("FPGA Targets", "Utilization")
    )
    return _card(
        title,
        _table(("Target", "Grade", col, "Timing", "Failure reasons"), rows)
        + _trunc(len(rows), len(targets), False, "targets"),
    ) + _render_per_clock(targets)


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
    if endpoint == "sim":
        return _render_sim(detail)
    if endpoint == "lint":
        return _render_lint(detail)
    if endpoint in {"synth", "fpga"}:
        return _render_implementation(endpoint, detail)
    if endpoint == "mutation":
        return _render_mutation(detail)
    return None
