"""Server-side HTML for the sections of a report: text lists, tables and code.

The one renderer of ``report_blocks``-shaped sections: the Measurement and Review report
pages, those of the built-in Flows, and those of the Reviewer and Coverage Analyst all
render theirs here, inside the Jinja2 base shell.
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence

from booley.presentation.report_blocks import Block, Rows, Section, Text

_MAX_ROWS, _MAX_CODE = 200, 16 * 1024
_CODE_SPAN = re.compile(r"(`[^`\n]+`)")
_ROW_TONE = {"fail": ' class="row-fail"', "warn": ' class="row-warn"'}
_LI_TONE = {**_ROW_TONE, "met": ' class="row-pass"'}
_PILL_TONE = {"met": "pill-success", "fail": "pill-destructive", "warn": "pill-warning"}


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _flat(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError(f"expected str, got {type(text).__name__}")
    return text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _inline(text: str) -> str:
    flat = _flat(text)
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
            else f"<td>{_esc(_flat(c))}</td>"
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


def render_sections(sections: Sequence[Section]) -> str:
    return "".join(
        f'<section class="card"><h2>{_esc(t)}</h2>{_render_blocks(b)}</section>'
        for t, b in sections
        if b
    )
