"""Canonical booley.toml path resolution and reading.

One home for the two path-resolution shapes that were previously copy-pasted
across ``project_config``, ``shared_infra``, ``harness.config`` and
``harness._backend_config`` (Issue #4/#7: ~4 loaders, two functions both named
``_resolve_booley_toml``). It imports only the stdlib-only Booley Directory
table, so it sits at the bottom of the import graph with no cycle risk.
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Any

from booley.core.booley_dir_parts import BOOLEY_TOML, PIPELINE_TOML


class BooleyTomlError(ValueError):
    """A ``booley.toml`` read or validation failure.

    ``path`` names the file when the reader knows which one it read; ``line`` is
    the parser's line when it reported one.
    """

    def __init__(self, message: str, *, path: Path | None = None, line: int | None = None) -> None:
        super().__init__(message)
        self.path = path
        self.line = line


_LOCATION_SUFFIX = re.compile(r"\(at line (\d+), column \d+\)$")


def toml_error_line(exc: tomllib.TOMLDecodeError) -> int | None:
    lineno: int | None = getattr(exc, "lineno", None)
    if lineno is not None:
        return lineno
    match = _LOCATION_SUFFIX.search(str(exc))
    return int(match.group(1)) if match else None


def read_booley_toml(path: Path) -> dict[str, Any] | None:
    """The parsed booley.toml (or legacy pipeline.toml) at *path*; ``None`` when not a file.

    An unreadable file raises its ``OSError``; a document that is not UTF-8 TOML
    raises ``BooleyTomlError`` carrying *path* and the parser's line.
    """
    if not path.is_file():
        return None
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    except ValueError as exc:  # TOMLDecodeError, UnicodeDecodeError, an oversized integer
        line = toml_error_line(exc) if isinstance(exc, tomllib.TOMLDecodeError) else None
        raise BooleyTomlError(str(exc), path=path, line=line) from exc


def resolve_toml(directory: Path) -> Path:
    """Resolve ``booley.toml`` in *directory*, falling back to ``pipeline.toml``.

    Returns the ``booley.toml`` path when it exists, otherwise the legacy
    ``pipeline.toml`` path (which may or may not exist — callers check).
    """
    new = BOOLEY_TOML.under(directory)
    if new.exists():
        return new
    return PIPELINE_TOML.under(directory)


def resolve_booley_toml(project_root: Path) -> Path:
    """Resolve configuration from the current checkout's Booley Directory."""
    from booley.core.booley_layout import BOOLEY_DIR_NAME, require_current_layout

    require_current_layout(project_root)
    return resolve_toml(Path(os.path.normpath(project_root.absolute())) / BOOLEY_DIR_NAME)


def main_repository_root(work_dir: Path) -> Path | None:
    """Follow a linked worktree's ``.git`` file to its main repository root.

    In a linked worktree ``.git`` is a *file* holding ``gitdir: <path>`` that
    points into the main repository's ``.git/worktrees/`` directory. Returns the
    main repository root, or ``None`` when *work_dir* is the main repository
    itself or has no recognisable ``.git`` file.
    """
    marker = work_dir / ".git"
    if not marker.is_file():
        return None
    try:
        content = marker.read_text(encoding="utf-8").strip()
        if not content.startswith("gitdir:"):
            return None
        git_dir = Path(content.split(":", 1)[1].strip())
        if not git_dir.is_absolute():
            git_dir = (work_dir / git_dir).resolve()
        for parent in git_dir.parents:
            if parent.name == ".git":
                return parent.parent
    except (OSError, ValueError):
        pass
    return None
