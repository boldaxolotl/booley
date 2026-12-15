"""Safe Markdown report viewer URLs, scoped path resolution, and Booley UI-themed HTML rendering."""

from __future__ import annotations

import html
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlencode

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markdown_it.token import Token
from markdown_it.utils import EnvType, OptionsDict

from booley.config.feature_flags import feature_enabled, readable_features
from booley.harness.dashboard.measurement import stored_measurement_status
from booley.harness.dashboard.reviewed_commit import FLAG as REVIEW_FLAG
from booley.harness.dashboard.reviewed_commit import read_review_status

REPORT_KINDS: dict[str, str] = {"measurement": "Measurement Report", "review": "Review Report"}


def _table_open(
    renderer: RendererHTML, tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType
) -> str:
    return '<div class="table-wrap" tabindex="0">' + renderer.renderToken(
        tokens, idx, options, env
    )


def _table_close(
    renderer: RendererHTML, tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType
) -> str:
    return renderer.renderToken(tokens, idx, options, env).rstrip("\n") + "</div>\n"


def _markdown_renderer(*, allow_images: bool) -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    if not allow_images:
        md.disable("image")
    md.add_render_rule("table_open", _table_open)
    md.add_render_rule("table_close", _table_close)
    return md


_MARKDOWN = _markdown_renderer(allow_images=True)
_MARKDOWN_NO_IMAGES = _markdown_renderer(allow_images=False)


def render_markdown(markdown_text: str, *, allow_images: bool = True) -> str:
    """Render *markdown_text* to safe HTML with scrollable wrappers around tables."""
    renderer = _MARKDOWN if allow_images else _MARKDOWN_NO_IMAGES
    return renderer.render(markdown_text)


def kind_error_detail(worktree: Path) -> tuple[str, str]:
    """Allowed ``kind`` hint and refusal text for *worktree*, omitting gated ``review`` when off."""
    if feature_enabled(REVIEW_FLAG, readable_features(worktree)):
        return "measurement or review", "kind must be 'measurement' or 'review'"
    return "measurement", "kind must be 'measurement'"


def report_viewer_url(worktree: Path, kind: str, report: Path | None) -> str | None:
    """Viewer URL for *report* of *kind* in *worktree*, or ``None`` when no report exists."""
    if report is None:
        return None
    query = urlencode({"worktree": str(worktree), "kind": kind, "report": str(report)})
    return f"/report?{query}"


def resolve_markdown_report(
    worktree: Path, kind: str, wanted: str, *, main_booley_dir: Path
) -> Path | None:
    """The authoritative Markdown report for *worktree* and *kind* when it matches *wanted*."""
    if kind == "measurement":
        status = stored_measurement_status(worktree, main_booley_dir=main_booley_dir)
        resolved = None if status is None else status.report
    else:
        review = read_review_status(worktree, main_booley_dir=main_booley_dir)
        resolved = None if review is None else review.report
    return resolved if resolved is not None and str(resolved) == wanted else None


def render_report_page(worktree: Path, branch: str | None, kind: str, markdown_text: str) -> bytes:
    """Render *markdown_text* into a Booley UI-themed HTML page with a link back to *worktree*."""
    title = REPORT_KINDS[kind]
    rendered = render_markdown(markdown_text)
    branch_cls = "wt-branch" if branch is not None else "wt-branch muted"
    branch_text = html.escape(branch or "detached HEAD")
    path_text = html.escape(str(worktree))
    back_href = html.escape("/?" + urlencode({"worktree": str(worktree)}, errors="replace"))
    page = (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{html.escape(title)} — Booley Dashboard</title>\n"
        '<link rel="stylesheet" href="/assets/dashboard.css">\n'
        '<script src="/assets/theme.js"></script>\n</head>\n<body>\n'
        '<header class="topbar"><div class="topbar-inner"><div class="topbar-row">'
        f'<div class="wt-identity"><span class="brand">{html.escape(title)}</span>'
        f'<span class="wt-path mono" title="{path_text}">'
        f'<span class="{branch_cls}">{branch_text}</span> · {path_text}</span></div>'
        '<div class="topbar-actions">'
        '<button id="theme-toggle" type="button" data-theme-toggle'
        ' aria-label="Switch to light theme" title="Switch to light theme">Light</button>'
        f'<a class="btn" href="{back_href}">Back to Dashboard</a>'
        "</div></div></div></header>\n"
        f'<main class="report-page"><article class="card markdown-body">{rendered}'
        "</article></main>\n</body>\n</html>\n"
    )
    return page.encode("utf-8", errors="replace")
