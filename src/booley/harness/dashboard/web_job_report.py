"""Pure server-side HTML renderer for the Dashboard Job report page (``GET /report/job``)."""

from __future__ import annotations

import html
import json
from collections.abc import Mapping, Sequence
from time import time as wall_clock
from typing import Any

from booley.core.boundary import as_dict, as_float, as_int, as_str_list, require_dict
from booley.core.timefmt import format_duration, format_human_datetime_safe
from booley.harness.dashboard.jobs import JobView, job_elapsed_seconds
from booley.harness.dashboard.web_job_report_flows import render_flow_sections
from booley.harness.dashboard.web_job_report_runs import RootReportView, render_root_report
from booley.harness.dashboard.web_job_report_specialists import render_specialist_sections
from booley.harness.dashboard.web_snapshot import job_label
from booley.presentation.report_results import present_job_report
from booley.runtime import job_records

_MAX_RAW_CHARS, _MAX_DEPTH, _MAX_ITEMS = 64 * 1024, 4, 100
_MAX_NODES, _MAX_SCALAR_CHARS, _MAX_TABLE_COLS = 1000, 2000, 8
_ENVELOPE_KEYS = frozenset(
    {
        "$schema",
        "flow",
        "mcp_tool",
        "slug",
        "target",
        "targets",
        "exit_code",
        "timestamp",
        "elapsed_s",
        "passed",
        "mode",
        "eda_tool",
        "eda_tools",
        "resources",
        "run_id",
        "argv",
        "usage",
        "detail",
        "report_text",
    }
)
_TONE = {
    "pass": ("pill-success", "report-banner-pass"),
    "warn": ("pill-warning", "report-banner-warn"),
    "fail": ("pill-destructive", "report-banner-fail"),
    "attention": ("pill-destructive", "report-banner-fail"),
    "unknown": ("pill-neutral", "report-banner-neutral"),
}


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _clip(text: str, limit: int) -> tuple[str, bool]:
    return (text, False) if len(text) <= limit else (text[:limit], True)


def _pretty_json_prefix(report: Mapping[str, Any], decoded: str) -> tuple[str, bool]:
    chunks: list[str] = []
    total = 0
    try:
        for chunk in json.JSONEncoder(indent=2, ensure_ascii=False).iterencode(report):
            chunks.append(chunk)
            total += len(chunk)
            if total > _MAX_RAW_CHARS:
                return "".join(chunks)[:_MAX_RAW_CHARS], True
    except (TypeError, ValueError, RecursionError):
        return _clip(decoded, _MAX_RAW_CHARS)
    return "".join(chunks), False


def _parse_report_bytes(raw: bytes) -> tuple[dict[str, Any] | None, str | None, str]:
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return None, f"Report is not valid UTF-8 ({exc.reason}).", raw.decode("utf-8", "replace")
    try:
        parsed: object = json.loads(decoded)
    except (ValueError, RecursionError) as exc:
        return None, f"Report is not valid JSON ({exc}).", decoded
    if not isinstance(parsed, dict):
        return None, f"Report root must be a JSON object (got {type(parsed).__name__}).", decoded
    return require_dict(parsed, field="report"), None, decoded


def _str_items(value: object) -> list[str]:
    return [s.strip() for s in as_str_list(value) if s.strip()]


def _target_items(value: object) -> list[str]:
    if isinstance(value, Mapping):
        return list(dict.fromkeys(s for k in value if isinstance(k, str) and (s := k.strip())))
    if isinstance(value, list):
        found: list[str] = []
        for item in value:
            cand = (
                item
                if isinstance(item, str)
                else (item.get("target") if isinstance(item, Mapping) else None)
            )
            if isinstance(cand, str) and (s := cand.strip()):
                found.append(s)
        return list(dict.fromkeys(found))
    return list(dict.fromkeys(_str_items(value)))


def _eda_tool_items(value: object) -> list[str]:
    if isinstance(value, Mapping):
        return list(
            dict.fromkeys(s for v in value.values() if isinstance(v, str) and (s := v.strip()))
        )
    return list(dict.fromkeys(_str_items(value)))


def _argv_flag(argv: Sequence[str], flag: str) -> str | None:
    prefix = f"{flag}="
    for idx, arg in enumerate(argv):
        if arg == flag and idx + 1 < len(argv):
            return argv[idx + 1]
        if arg.startswith(prefix):
            return arg.removeprefix(prefix)
    return None


def _metrics_items(report: Mapping[str, Any]) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    if res := as_dict(report.get("resources")):
        cpu = [
            f"{v:.1f}s {lbl}"
            for k, lbl in (("cpu_user_s", "user"), ("cpu_sys_s", "sys"))
            if (v := as_float(res.get(k))) is not None and v >= 0
        ]
        if cpu:
            items.append(("CPU", ", ".join(cpu)))
        rss = as_float(res.get("peak_rss_mb"))
        if rss is not None and rss >= 0:
            items.append(
                ("Peak RSS", f"{rss / 1024:.2f} GiB" if rss >= 1024 else f"{rss:.1f} MiB")
            )
    if usage := as_dict(report.get("usage")):
        parts = [
            f"{c:,} {lbl}"
            for k, lbl in (
                ("input_tokens", "in"),
                ("output_tokens", "out"),
                ("cached_tokens", "cached"),
                ("cache_create_tokens", "cache write"),
            )
            if (c := as_int(usage.get(k))) is not None and c >= 0
        ]
        cost = as_float(usage.get("cost_usd"))
        if cost is not None and cost >= 0:
            parts.append(f"${cost:.4f}")
        if parts:
            items.append(("Token usage", " · ".join(parts)))
    return items


def _resolved_mode(job: JobView, report: Mapping[str, Any]) -> str:
    detail = as_dict(report.get("detail")) or {}
    contract = as_dict(detail.get("contract")) or {}
    modes = (
        _str_items(report.get("mode"))
        or _str_items(detail.get("mode"))
        or _str_items(contract.get("mode"))
        or _str_items(_argv_flag(job.record.argv, "--mode"))
        or _str_items(_argv_flag(as_str_list(report.get("argv")), "--mode"))
    )
    return modes[0] if modes else ""


def _overview_items(
    job: JobView, report: Mapping[str, Any], duration_s: float | None
) -> list[tuple[str, str]]:
    detail = as_dict(report.get("detail")) or {}
    records = as_dict(detail.get("records"))
    targets = (
        _target_items(report.get("target"))
        or _target_items(report.get("targets"))
        or _target_items(detail.get("targets"))
        or _target_items(records)
        or _str_items(job_records.target_arg(job.record.argv))
    )
    eda_tools = (
        _eda_tool_items(report.get("eda_tools"))
        or _eda_tool_items(report.get("eda_tool"))
        or _eda_tool_items(detail.get("eda_tools"))
        or _eda_tool_items(detail.get("eda_tool"))
    )
    mode = _resolved_mode(job, report)
    items: list[tuple[str, str]] = []
    if targets:
        items.append(("Target" if len(targets) == 1 else "Targets", ", ".join(targets)))
    if eda_tools:
        items.append(("EDA tool" if len(eda_tools) == 1 else "EDA tools", ", ".join(eda_tools)))
    if mode:
        items.append(("Mode", mode))
    if duration_s is not None:
        items.append(("Duration", format_duration(duration_s)))
    return items + _metrics_items(report)


def _failure_reason(report: Mapping[str, Any], semantic: str) -> str | None:
    detail = as_dict(report.get("detail")) or {}
    cands: list[object] = [
        detail.get("error"),
        detail.get("failure_reason"),
        report.get("error"),
        report.get("failure_reason"),
    ]
    if semantic in {"fail", "attention"}:
        cands.extend((detail.get("reason"), report.get("reason"), report.get("report_text")))
    for item in cands:
        if isinstance(item, str) and item.strip():
            shown, clipped = _clip(item.strip(), _MAX_SCALAR_CHARS)
            return shown + ("…" if clipped else "")
    return None


def _compact_json(value: object) -> str:
    try:
        raw = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        raw = str(value)
    shown, clipped = _clip(raw, _MAX_SCALAR_CHARS)
    return f'<code class="mono">{_esc(shown + ("…" if clipped else ""))}</code>'


def _table_columns(items: Sequence[object]) -> list[str] | None:
    if not items or not all(isinstance(row, dict) and row for row in items):
        return None
    cols: list[str] = []
    for row in items:
        assert isinstance(row, dict)
        for key in row:
            if not isinstance(key, str) or not key:
                return None
            if key not in cols:
                cols.append(key)
                if len(cols) > _MAX_TABLE_COLS:
                    return None
    return cols


def _render_value(value: object, depth: int, budget: list[int]) -> str:
    if budget[0] <= 0:
        return _compact_json(value)
    budget[0] -= 1
    if value is None:
        out = '<span class="muted">null</span>'
    elif isinstance(value, bool):
        out = f'<span class="mono">{"true" if value else "false"}</span>'
    elif isinstance(value, (int, float)):
        out = f'<span class="mono">{_esc(value)}</span>'
    elif isinstance(value, str):
        shown, clipped = _clip(value, _MAX_SCALAR_CHARS)
        out = _esc(shown + ("…" if clipped else ""))
    elif depth >= _MAX_DEPTH:
        out = _compact_json(value)
    elif isinstance(value, dict):
        out = _render_mapping(value, depth + 1, budget)
    elif isinstance(value, list):
        out = _render_list(value, depth + 1, budget)
    else:
        out = _esc(value)
    return out


def _render_mapping(mapping: Mapping[Any, Any], depth: int, budget: list[int]) -> str:
    if not mapping:
        return '<span class="muted">{}</span>'
    entries = list(mapping.items())
    rows = "".join(
        f'<div class="kv-row"><dt>{_esc(k)}</dt><dd>{_render_value(v, depth, budget)}</dd></div>'
        for k, v in entries[:_MAX_ITEMS]
    )
    more = (
        f'<p class="muted">… and {len(entries) - _MAX_ITEMS} more</p>'
        if len(entries) > _MAX_ITEMS
        else ""
    )
    return f'<dl class="kv-list">{rows}</dl>{more}'


def _render_list(items: Sequence[object], depth: int, budget: list[int]) -> str:
    if not items:
        return '<span class="muted">[]</span>'
    shown = items[:_MAX_ITEMS]
    more = (
        f'<p class="muted">… and {len(items) - _MAX_ITEMS} more</p>'
        if len(items) > _MAX_ITEMS
        else ""
    )
    if cols := _table_columns(shown):
        head = "".join(f"<th>{_esc(c)}</th>" for c in cols)
        rows = "".join(
            "<tr>"
            + "".join(f"<td>{_render_value(r.get(c), depth, budget)}</td>" for c in cols)
            + "</tr>"
            for r in shown
            if isinstance(r, dict)
        )
        return (
            f'<div class="table-wrap"><table class="report-table"><thead><tr>{head}</tr></thead>'
            f"<tbody>{rows}</tbody></table></div>{more}"
        )
    lis = "".join(f"<li>{_render_value(item, depth, budget)}</li>" for item in shown)
    return f'<ul class="report-list">{lis}</ul>{more}'


def _raw_preview(text: str, raw_report_url: str, *, clipped: bool | None = None) -> str:
    shown, is_clipped = (text, clipped) if clipped is not None else _clip(text, _MAX_RAW_CHARS)
    notice = (
        '<p class="muted">Output truncated to 64 KiB; open /api/report for the full report.</p>'
        if is_clipped
        else ""
    )
    return (
        '<div class="raw-json-actions"><button id="copy-json-btn" type="button">Copy JSON</button>'
        f'<a class="btn" href="{_esc(raw_report_url)}">Open /api/report</a>'
        '<span id="copy-status" class="muted" role="status" aria-live="polite"></span></div>'
        f'{notice}<pre id="raw-json-text" class="report-pre mono">{_esc(shown)}</pre>'
    )


def _body_sections(endpoint: str, report: Mapping[str, Any], *, mode: str = "") -> str:
    budget, sections = [_MAX_NODES], []
    if detail := as_dict(report.get("detail")):
        if flow_html := render_flow_sections(endpoint, detail) or render_specialist_sections(
            endpoint, detail, mode=mode
        ):
            sections.append(flow_html)
        else:
            sections.append(
                f'<section class="card"><h2>Details</h2>{_render_mapping(detail, 0, budget)}</section>'
            )
    if extras := {k: v for k, v in report.items() if k not in _ENVELOPE_KEYS}:
        sections.append(
            f'<section class="card"><h2>Additional fields</h2>'
            f"{_render_mapping(extras, 0, budget)}</section>"
        )
    report_text = report.get("report_text")
    if not sections and isinstance(report_text, str) and report_text.strip():
        shown, clipped = _clip(report_text, _MAX_RAW_CHARS)
        notice = (
            '<p class="muted">Output truncated to 64 KiB; open /api/report for the full text.</p>'
            if clipped
            else ""
        )
        sections.append(
            f'<section class="card"><h2>Report output</h2>{notice}'
            f'<pre class="report-pre mono">{_esc(shown)}</pre></section>'
        )
    return "".join(sections)


def _root_banner(job: JobView, root_view: RootReportView) -> str:
    pill_cls, banner_cls = _TONE.get(root_view.tone, _TONE["unknown"])
    verdict_html = (
        f'<p class="report-verdict">{_esc(root_view.verdict_text)}</p>'
        if root_view.verdict_text
        else ""
    )
    exit_note = (
        f'<p class="muted report-reason">Job exited with code {job.record.exit_code}</p>'
        if root_view.tone == "pass" and job.record.exit_code not in (None, 0)
        else ""
    )
    return (
        f'<section class="card report-banner {banner_cls}"><div class="card-hd">'
        f'<span class="pill {pill_cls}">{_esc(root_view.pill_label)}</span>'
        f"<strong>{_esc(root_view.state_text)}</strong></div>{verdict_html}{exit_note}</section>"
    )


def _valid_body(
    job: JobView,
    report: Mapping[str, Any],
    decoded: str,
    word: str,
    semantic: str,
    headline: str,
    duration_s: float | None,
    raw_report_url: str,
    root_view: RootReportView | None = None,
) -> str:
    pill_cls, banner_cls = _TONE.get(semantic, _TONE["unknown"])
    reason = _failure_reason(report, semantic) if root_view is None else None
    reason_html = f'<p class="report-reason">{_esc(reason)}</p>' if reason else ""
    prefix = f"{word} · "
    sub = (
        headline.removeprefix(prefix)
        if headline.startswith(prefix)
        else ("" if headline == word else headline)
    )
    headline_html = f"<strong>{_esc(sub)}</strong>" if sub else ""
    banner = (
        _root_banner(job, root_view)
        if root_view is not None
        else (
            f'<section class="card report-banner {banner_cls}"><div class="card-hd">'
            f'<span class="pill {pill_cls}">{_esc(word)}</span>'
            f"{headline_html}</div>{reason_html}</section>"
        )
    )
    ov = _overview_items(job, report, duration_s)
    overview = (
        '<section class="card"><h2>Overview</h2><dl class="overview-grid">'
        + "".join(f"<div><dt>{_esc(k)}</dt><dd>{_esc(v)}</dd></div>" for k, v in ov)
        + "</dl></section>"
        if ov
        else ""
    )
    pretty, pretty_clipped = _pretty_json_prefix(report, decoded)
    raw_section = (
        '<details id="raw-json-section" class="card raw-json"><summary class="results-summary">'
        '<span class="chev">&#9656;</span><span>Raw JSON</span></summary>'
        f'<div class="raw-json-body">{_raw_preview(pretty, raw_report_url, clipped=pretty_clipped)}</div></details>'
    )
    content = (
        root_view.body_html
        if root_view is not None
        else _body_sections(job.record.endpoint, report, mode=_resolved_mode(job, report))
    )
    return banner + overview + content + raw_section


def _topbar_html(
    job: JobView,
    report: Mapping[str, Any] | None,
    *,
    word: str,
    pill_cls: str,
    handle: str,
    duration_s: float | None,
    dashboard_url: str,
    raw_report_url: str,
) -> str:
    raw_ts = (
        job.record.ended_at
        or (report.get("timestamp") if report else None)
        or job.record.started_at
    )
    ts_text = format_human_datetime_safe(raw_ts) if isinstance(raw_ts, str) and raw_ts else None
    meta = [
        p for p in (ts_text, format_duration(duration_s) if duration_s is not None else None) if p
    ]
    meta_html = (
        f'<div class="report-meta muted">{" · ".join(_esc(p) for p in meta)}</div>' if meta else ""
    )
    return (
        '<header class="topbar"><div class="topbar-inner"><div class="topbar-row">'
        f'<a class="btn back-link" href="{_esc(dashboard_url)}">Back to Dashboard</a>'
        f'<div class="report-identity"><div class="card-hd"><span class="pill {pill_cls}">{_esc(word)}</span>'
        f'<span class="flow-name">{_esc(job.record.endpoint)}</span>'
        f'<span class="mono handle">{_esc(handle)}</span></div>{meta_html}</div>'
        '<div class="topbar-actions">'
        '<button id="theme-toggle" type="button" data-theme-toggle'
        ' aria-label="Switch to light theme" title="Switch to light theme">Light</button>'
        f'<a class="btn" href="{_esc(raw_report_url)}">Raw JSON</a></div>'
        "</div></div></header>"
    )


def _page_shell(title: str, topbar: str, body: str) -> bytes:
    page = (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{_esc(title)}</title>\n"
        '<link rel="stylesheet" href="/assets/dashboard.css">\n'
        '<link rel="stylesheet" href="/assets/report.css">\n'
        '<script src="/assets/theme.js"></script>\n'
        '<script src="/assets/report.js" defer></script>\n'
        f"</head>\n<body>\n{topbar}\n<main>\n{body}\n</main>\n</body>\n</html>\n"
    )
    return page.encode("utf-8", errors="replace")


def _report_summary_fields(
    job: JobView, report: Mapping[str, Any] | None, root_view: RootReportView | None
) -> tuple[str, str, str]:
    if root_view is not None:
        return root_view.pill_label, root_view.tone, ""
    pres = present_job_report(
        report or {},
        endpoint=job.record.endpoint,
        exit_code=job.record.exit_code,
        argv=job.record.argv,
    )
    return pres.flow_word.value, pres.flow_word.semantic, pres.flow_result.value


def render_report_page(
    job: JobView,
    raw_bytes: bytes,
    *,
    dashboard_url: str,
    raw_report_url: str,
    now: float | None = None,
) -> bytes:
    """Render one Job report as a self-contained T3 Code-themed HTML document."""
    report, parse_error, decoded = _parse_report_bytes(raw_bytes)
    root_view = (
        render_root_report(job.record.endpoint, report, argv=job.record.argv)
        if report is not None
        else None
    )
    word, semantic, headline = _report_summary_fields(job, report, root_view)
    pill_cls = _TONE.get(semantic, _TONE["unknown"])[0]
    handle = job_label(job.handle, job.record.endpoint)
    duration_s = job_elapsed_seconds(job, wall_clock() if now is None else now)
    if duration_s is None and report is not None:
        cand = as_float(report.get("elapsed_s"))
        duration_s = cand if cand is not None and cand >= 0 else None
    topbar = _topbar_html(
        job,
        report,
        word=word,
        pill_cls=pill_cls,
        handle=handle,
        duration_s=duration_s,
        dashboard_url=dashboard_url,
        raw_report_url=raw_report_url,
    )
    body = (
        f'<section class="card report-warning" role="alert"><strong>Unreadable report</strong>'
        f"<p>{_esc(parse_error)}</p></section>"
        f'<section class="card"><h2>Raw report text</h2>{_raw_preview(decoded, raw_report_url)}</section>'
        if report is None
        else _valid_body(
            job,
            report,
            decoded,
            word,
            semantic,
            headline,
            duration_s,
            raw_report_url,
            root_view=root_view,
        )
    )
    return _page_shell(f"{job.record.endpoint} · {handle} · Booley Report", topbar, body)
