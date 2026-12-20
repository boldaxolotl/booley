"""Project Initialization ownership of root guidance links.

The canonical project guidance file (``AGENTS.md``) lives in the Booley
Directory (``.booley/``), so it is versioned alongside the rest of the
Project configuration. The Project Root normally carries generated links —
``AGENTS.md`` (for Codex / Booley) and ``CLAUDE.md`` (for Claude Code) — that
point at the canonical file, or copies of it where the host refuses links.
A root guidance file that Git tracks is never written.

This module inspects, creates and repairs those root entries.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.runtime.git import add_git_excludes
from booley.runtime.git_environment import inherited_git_environment

logger = logging.getLogger(__name__)

# Canonical guidance file name, stored in the Booley Directory.
CANON_NAME = "AGENTS.md"
# Generated link names at the Project Root. AGENTS.md is read by Codex and
# Booley; CLAUDE.md is read by Claude Code — both resolve to the same canon.
LINK_NAMES = ("AGENTS.md", "CLAUDE.md")

_EXCLUDE_HEADER = "# Booley guidance links (generated; canonical file in project dir)"

#: ``current``: Booley's untracked link or copy. ``tracked``: Git's file, already
#: matching the canon. ``pending``: safe to (re)create. ``conflict``: kept as is.
GuidanceState = Literal["current", "tracked", "pending", "conflict"]


@dataclass(frozen=True)
class GuidanceEntry:
    """One root guidance name and what Booley may do with it."""

    path: Path
    state: GuidanceState


def inspect_guidance_links(project_root: Path, booley_dir: Path) -> tuple[GuidanceEntry, ...]:
    """Classify every root guidance entry without changing any of them.

    Raises ``FileNotFoundError`` when the canonical guidance file is missing.
    """
    canon = _canonical_file(booley_dir)
    content = canon.read_bytes()
    return tuple(
        GuidanceEntry(path, _entry_state(project_root, path, canon, content))
        for path in (project_root / name for name in LINK_NAMES)
    )


def ensure_guidance_links(project_root: Path, booley_dir: Path) -> tuple[GuidanceEntry, ...]:
    """Point ``<project_root>/{AGENTS,CLAUDE}.md`` at ``<booley_dir>/AGENTS.md``.

    Replaces each ``pending`` entry with a relative symlink, or a copy where a
    link cannot be made, and adds Booley's untracked entries to the RTL repo's
    ``.git/info/exclude``. Returns the entries in their resulting states.
    Raises ``FileNotFoundError`` when the canonical guidance file is missing.
    """
    canon = _canonical_file(booley_dir)
    target = _portable_target(project_root, canon)
    entries: list[GuidanceEntry] = []
    for entry in inspect_guidance_links(project_root, booley_dir):
        state = entry.state
        if state == "pending":
            _link_or_copy(entry.path, canon, target)
            state = "current"
        entries.append(GuidanceEntry(entry.path, state))
    add_git_excludes(
        project_root,
        [entry.path.name for entry in entries if entry.state == "current"],
        header=_EXCLUDE_HEADER,
    )
    return tuple(entries)


def guidance_links_current(project_root: Path, booley_dir: Path) -> bool:
    """True when every root entry is a link to, or a copy of, the canonical file."""
    try:
        entries = inspect_guidance_links(project_root, booley_dir)
    except OSError:
        return False
    return all(entry.state in ("current", "tracked") for entry in entries)


def _canonical_file(booley_dir: Path) -> Path:
    canon = booley_dir_parts.AGENTS_MD.under(booley_dir).resolve()
    if not canon.is_file():
        raise FileNotFoundError(f"canonical guidance file not found: {canon}")
    return canon


def _entry_state(project_root: Path, path: Path, canon: Path, content: bytes) -> GuidanceState:
    tracked = _read_tracking_status(project_root, path)
    if _holds_canon(path, canon, content):
        return "tracked" if tracked else "current"
    if tracked:
        return "conflict"
    # Replacing a link loses no content. A regular file is replaced only when Git
    # says it is untracked: it may otherwise hold a tracked file's uncommitted edits.
    if path.is_symlink() or not os.path.lexists(path):
        return "pending"
    return "pending" if tracked is False and path.is_file() else "conflict"


def _holds_canon(path: Path, canon: Path, content: bytes) -> bool:
    """Whether *path* is the canonical file (by link) or a copy of its bytes."""
    try:
        if path.samefile(canon):
            return True
        return not path.is_symlink() and path.is_file() and path.read_bytes() == content
    except OSError:
        return False


def _link_or_copy(link: Path, canon: Path, target: Path) -> None:
    """Replace *link* with a relative symlink to *target*, else a copy of *canon*."""
    link.unlink(missing_ok=True)
    try:
        link.symlink_to(os.path.relpath(target, link.parent))
    except (OSError, ValueError):  # no symlink privilege, or another Windows drive
        shutil.copy2(canon, link)
        logger.warning(
            "guidance link %s copied (symlink unavailable); edits to the canonical "
            "file will not propagate",
            link,
        )


def _read_tracking_status(project_root: Path, entry: Path) -> bool | None:
    """Distinguish untracked entries from an unavailable tracking inspection."""
    try:
        rel = entry.relative_to(project_root).as_posix()
    except ValueError:
        return False
    try:
        result = subprocess.run(
            # Any spelling: a case-insensitive filesystem gives them one file.
            ["git", "ls-files", "-z", "--", f":(icase){rel}"],
            cwd=project_root,
            env={**inherited_git_environment(), "GIT_LITERAL_PATHSPECS": "0"},
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return any(
        name == rel or _same_entry(project_root / name, entry)
        for name in result.stdout.split("\0")
        if name
    )


def _same_entry(first: Path, second: Path) -> bool:
    """Whether two spellings name one directory entry, without following links."""
    try:
        return os.path.samestat(first.lstat(), second.lstat())
    except OSError:
        return False


def _portable_target(project_root: Path, canon: Path) -> Path:
    """The path a symlink should point at, valid in both launch contexts (F-13).

    Inside the Sandbox the Booley Directory is bind-mounted at
    ``/work/.booley``, so a link to that absolute path dangles on the host.
    The host then sees two dangling links and an editor or host-side agent reads
    no guidance at all.

    ``<project_root>/.booley/config/AGENTS.md`` names the same file in both
    contexts (the container reaches it through the workspace mount), so prefer it
    whenever it exists, and fall back to *canon* otherwise.
    """
    repo_local = booley_dir_parts.AGENTS_MD.under(project_root / BOOLEY_DIR_NAME)
    return repo_local if repo_local.is_file() else canon
