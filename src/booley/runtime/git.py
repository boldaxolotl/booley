"""Git helper utilities for Booley Flows and Specialists."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Iterable
from pathlib import Path

from booley.runtime import platform_paths
from booley.runtime.git_environment import inherited_git_environment
from booley.runtime.git_facts import run_remembered
from booley.runtime.guarded_write import SymlinkTargetError, replace_regular_file

logger = logging.getLogger(__name__)

# Header that groups Booley-generated entries inside ``.git/info/exclude``.
BOOLEY_EXCLUDE_HEADER = "# Booley (generated; local, uncommitted)"


def find_git_common_dir(wt: Path) -> Path | None:
    """Resolve the *shared* git dir, where the honored ``info/exclude`` lives.

    Git treats ``info/`` as a path shared across all worktrees: it reads
    ``info/exclude`` from ``$GIT_COMMON_DIR`` even inside a linked worktree, and
    the per-worktree ``.git/worktrees/<id>/info/exclude`` is silently ignored
    (verified on git 2.53; ``info`` is in git's common-path list). So resolve
    the common dir via ``git rev-parse --git-common-dir`` to write excludes that
    are actually honored from every worktree.
    """
    try:
        environment = inherited_git_environment()
        result = run_remembered(
            ["git", "rev-parse", "--git-common-dir"],
            wt,
            environment,
            text=True,
            decoding="replace",
            run=lambda: platform_paths.run_captured_bounded(
                ["git", "rev-parse", "--git-common-dir"], timeout=10, cwd=str(wt), env=environment
            ),
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        result = None
    if result is not None and result.returncode == 0 and result.stdout.strip():
        common = Path(result.stdout.strip())
        if not common.is_absolute():
            common = wt / common
        try:
            return common.resolve()
        except OSError:
            return common
    # Fallback: inspect the filesystem when git is unavailable or the dir is
    # not a fully-initialised repo (resolves linked worktrees via ``commondir``).
    return _git_common_dir_fs(wt)


def is_linked_worktree(path: Path) -> bool:
    """Return whether *path* is a linked-worktree root.

    A linked worktree's ``.git`` is a regular pointer file (``gitdir: ...``)
    rather than the repository directory. This is a filesystem check only: the
    pointer's target is not read or validated.
    """
    return (path / ".git").is_file()


def _git_common_dir_fs(wt: Path) -> Path | None:  # noqa: PLR0911 — ordered resolution ladder; each early return is a distinct .git layout case
    """Filesystem-only resolution of the shared git dir (no ``git`` invocation)."""
    git = wt / ".git"
    if git.is_dir():
        return git
    if not git.is_file():
        return None
    # Worktree/submodule: the ".git" file holds "gitdir: <per-worktree dir>".
    try:
        text = git.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    prefix = "gitdir:"
    if not text.startswith(prefix):
        return None
    gitdir = Path(text[len(prefix) :].strip())
    if not gitdir.is_absolute():
        gitdir = (wt / gitdir).resolve()
    # ``<gitdir>/commondir`` points (relatively) at the shared dir for worktrees.
    commondir_file = gitdir / "commondir"
    if commondir_file.is_file():
        try:
            rel = commondir_file.read_text(encoding="utf-8").strip()
        except OSError:
            return gitdir
        common = Path(rel)
        if not common.is_absolute():
            common = (gitdir / common).resolve()
        return common
    return gitdir


def _git_exclude_update(
    wt: Path, names: Iterable[str], *, header: str
) -> tuple[Path | None, list[str] | None]:
    """Prepare the exact shared-info exclude update, if one is needed."""
    common = find_git_common_dir(wt)
    if common is None:
        logger.debug("no git common dir for %s; skipping exclude update", wt)
        return None, None
    exclude = common / "info" / "exclude"
    existing = exclude.read_text(encoding="utf-8").splitlines() if exclude.is_file() else []
    missing = [f"/{n}" for n in names if f"/{n}" not in existing]
    duplicate_headers = existing.count(header) > 1
    if not missing and not duplicate_headers:
        return exclude, None
    lines: list[str] = []
    header_kept = False
    for line in existing:
        if line == header:
            if header_kept:
                continue
            header_kept = True
        lines.append(line)
    if header_kept:
        insert_at = lines.index(header) + 1
        while insert_at < len(lines) and lines[insert_at].startswith("/"):
            insert_at += 1
        lines[insert_at:insert_at] = missing
    else:
        if lines and lines[-1].strip() != "":
            lines.append("")
        lines.extend([header, *missing])
    return exclude, lines


def git_excludes_pending(
    wt: Path, names: Iterable[str], *, header: str = BOOLEY_EXCLUDE_HEADER
) -> bool:
    """Return whether the honored Git exclude needs reconciliation, without writing."""
    _path, lines = _git_exclude_update(wt, names, header=header)
    return lines is not None


def add_git_excludes(
    wt: Path, names: Iterable[str], *, header: str = BOOLEY_EXCLUDE_HEADER
) -> bool:
    """Idempotently add ``/<name>`` entries to the repo's honored ``info/exclude``.

    Worktree-aware: writes to ``$GIT_COMMON_DIR/info/exclude`` (the file git
    actually consults), not the per-worktree ``info`` dir, so the exclusions
    take effect from linked worktrees too. Entries are anchored with a leading
    ``/`` (repo-root relative) and grouped under *header*.

    Best-effort: an absent or unusual ``.git`` is logged and skipped, not fatal,
    and so is a symlinked ``exclude`` file (never written through; it stays
    pending, so ``git_excludes_pending`` keeps reporting it).
    Returns ``True`` if the exclude file was modified.
    """
    exclude, lines = _git_exclude_update(wt, names, header=header)
    if exclude is None or lines is None:
        return False
    try:
        replace_regular_file(exclude, ("\n".join(lines) + "\n").encode("utf-8"))
    except SymlinkTargetError:
        logger.warning("Refusing to write through symlinked git exclude %s", exclude)
        return False
    return True


def git_exclude_entries(wt: Path, names: Iterable[str]) -> tuple[str, ...]:
    """Return the ``/<name>`` lines of *names* present in the honored ``info/exclude``."""
    common = find_git_common_dir(wt)
    if common is None:
        return ()
    exclude = common / "info" / "exclude"
    if not exclude.is_file():
        return ()
    try:
        present = set(exclude.read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeDecodeError):
        return ()  # an unreadable exclude file cannot hold a footprint to remove
    return tuple(f"/{name}" for name in names if f"/{name}" in present)


def remove_git_excludes(wt: Path, entries: Iterable[str]) -> None:
    """Drop exactly the *entries* lines from the honored ``info/exclude``.

    Unlike the best-effort :func:`add_git_excludes`, a symlinked exclude file
    raises :class:`SymlinkTargetError` (an ``OSError``): a silent no-op would
    leave the caller's promise (the path is no longer excluded) unmet. The
    header and every other entry stay untouched.
    """
    common = find_git_common_dir(wt)
    if common is None:
        return
    exclude = common / "info" / "exclude"
    if not exclude.is_file():
        return
    doomed = set(entries)
    lines = exclude.read_text(encoding="utf-8").splitlines()
    kept = [line for line in lines if line not in doomed]
    if kept != lines:
        replace_regular_file(exclude, ("\n".join(kept) + "\n").encode("utf-8"))
