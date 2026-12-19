"""Packaged autoescaping Jinja2 template rendering for Booley Dashboard HTML pages."""

from __future__ import annotations

from functools import cache
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from booley.core.resources import package_data_dir

TEMPLATE_DIR_NAME = "dashboard_templates"
DASHBOARD_TEMPLATES = (
    "base.html",
    "picker.html",
    "markdown_report.html",
    "file_viewer.html",
    "file_index.html",
    "job_report.html",
)


@cache
def _environment(template_dir: Path) -> Environment:
    return Environment(
        loader=FileSystemLoader(str(template_dir)),
        autoescape=select_autoescape(
            enabled_extensions=("html", "htm", "xml"), default_for_string=True, default=True
        ),
        undefined=StrictUndefined,
        keep_trailing_newline=True,
    )


def render_template(name: str, **context: object) -> bytes:
    """Render packaged Dashboard template *name* with autoescaping as UTF-8 bytes."""
    env = _environment(package_data_dir() / TEMPLATE_DIR_NAME)
    return env.get_template(name).render(**context).encode("utf-8", errors="replace")
