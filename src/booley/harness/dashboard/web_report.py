"""Safe Markdown report viewer URLs, scoped path resolution, and Booley UI-themed HTML rendering."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlencode

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markdown_it.token import Token
from markdown_it.utils import EnvType, OptionsDict
from markupsafe import Markup

from booley.config.feature_flags import feature_enabled, readable_features
from booley.harness.dashboard import web_templates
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
    heading = REPORT_KINDS[kind]
    back_href = "/?" + urlencode({"worktree": str(worktree)}, errors="replace")
    return web_templates.render_template(
        "markdown_report.html",
        title=f"{heading} — Booley Dashboard",
        heading=heading,
        branch_class="wt-branch" if branch is not None else "wt-branch muted",
        branch_text=branch or "detached HEAD",
        worktree_path=str(worktree),
        actions=(("Back to Dashboard", back_href),),
        main_class="report-page",
        rendered_html=Markup(render_markdown(markdown_text)),
    )
