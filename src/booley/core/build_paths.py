"""Checkout-local build-directory identity shared by Target inspection and Flows."""

from __future__ import annotations

import re
from contextlib import suppress
from pathlib import Path

from booley.core.booley_dir import BOOLEY_DIR_NAME, create_build_folder
from booley.core.booley_dir_parts import EDALIZE_BUILDS
from booley.core.checkout_role import require_project_checkout

_NAME_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_]+")


def work_root_for(work_dir: Path | str, flow: str, config: str, *, variant: str = "") -> Path:
    """Return the canonical per-(Flow, config[, variant]) build directory.

    Live under the checkout's own Booley Directory (``.booley``), independently
    of ambient Booley Directory overrides, so different worktrees cannot share mutable build caches. This only
    calculates a path; callers own directory creation, leasing and execution.
    """
    root = require_project_checkout(Path(work_dir))
    safe = _NAME_SANITIZE_RE.sub("_", config).strip("_") or "config"
    leaf = f"{safe}-{variant}" if variant else safe
    return EDALIZE_BUILDS.under(root / BOOLEY_DIR_NAME) / flow / leaf


def prepare_work_roots(work_dir: Path | str) -> None:
    """Create ``build/`` in the checkout's own Booley Directory before a build tree is written.

    ``build/`` holds its ``.gitignore`` of ``*`` (ADR 0111). A checkout without its
    own Booley Directory, or one removed meanwhile, is left to the writer's own
    ``make_directories`` refusal.
    """
    booley_dir = require_project_checkout(Path(work_dir)) / BOOLEY_DIR_NAME
    if booley_dir.is_dir():
        with suppress(FileNotFoundError):
            create_build_folder(booley_dir)
