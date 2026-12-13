"""Choose and copy what a Snapshot holds of the Main Booley Directory (ADR 0082).

The Snapshot is an allowlist read from folder classification in
:mod:`booley.core.booley_dir_parts`: only paths classified as
Checkout state versioned with the RTL are copied. Common state, state tied to
one checkout's sources, and paths no row covers stay in the Main Booley
Directory. An unclassified path is named so a missing row is noticed, unless Git
tracks or ignores every file below it. Doctor applies a stricter rule, in
:func:`unclassified_paths`. A ``[coverage.waivers]`` directory anchored to
``project_data_repository`` lives under ``config/`` and is copied via
:data:`booley.core.booley_dir_parts.CONFIG_FOLDER`.
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path, PurePosixPath

from booley.core.booley_dir_parts import BooleyDirClass, iter_booley_dir
from booley.runtime.project_repositories import git_ls_files
from booley.runtime.worktrees._errors import WorktreeError

SKIPPED_PREFIX = "Snapshot skipped "

# Nested repositories and tool caches inside copied configuration stay behind.
_LEFT_OUT_NAMES = frozenset({".git", ".venv", "__pycache__"})


def _covered(paths: list[str], listed: list[str]) -> list[str]:
    """Return the *paths* that are a *listed* name or hold one below them."""
    return [
        path
        for path in paths
        if any(name == path or name.startswith(f"{path}/") for name in listed)
    ]


def _left_behind(source: Path, unclassified: list[str]) -> list[str]:
    """Return the *unclassified* paths with a file Git neither tracks nor ignores.

    Every path comes back when Git cannot answer.
    """
    if not unclassified:
        return []
    listed = git_ls_files(source, ["--others", "--exclude-standard"], unclassified)
    return unclassified if listed is None else _covered(unclassified, listed)


def _tracked(source: Path, paths: list[str]) -> list[str]:
    """Return the *paths* with a file below them that Git tracks; none when Git cannot answer."""
    if not paths:
        return []
    return _covered(paths, git_ls_files(source, ["--cached"], paths) or [])


def unclassified_paths(source: Path) -> list[str]:
    """Return the paths of the Booley Directory *source* that no Snapshot row covers.

    A path is left out when Git tracks a file below it and lists none below it
    as neither tracked nor ignored. Its files then reach other checkouts through
    Git, in the RTL repository, so it needs no row. Unlike
    the Snapshot's own notice, a path holding only ignored files is returned: a
    Stealth Booley Directory and the ``runtime/`` container are ignored, and an
    unclassified path there must still be noticed. Every unclassified path comes
    back when Git cannot answer.

    Raises:
        OSError: *source* or a directory below it cannot be listed.
    """
    unclassified = [path for path, booley_class in iter_booley_dir(source) if booley_class is None]
    versioned = set(_tracked(source, unclassified)) - set(_left_behind(source, unclassified))
    return [path for path in unclassified if path not in versioned]


def snapshot_entries(source: Path) -> tuple[list[str], list[str]]:
    """Return ``(copied, named)`` paths of the Booley Directory *source*.

    *named* holds the unclassified paths Git neither tracks nor ignores.

    Raises:
        OSError: *source* or a directory below it cannot be listed.
    """
    copied: list[str] = []
    unclassified: list[str] = []
    for path, booley_class in iter_booley_dir(source):
        if booley_class is BooleyDirClass.VERSIONED:
            copied.append(path)
        elif booley_class is None:
            unclassified.append(path)
    return copied, _left_behind(source, unclassified)


def skipped_line(path: str) -> str:
    """Return the line naming an unclassified *path* the Snapshot did not copy."""
    return (
        f"{SKIPPED_PREFIX}{path}: no Booley Directory classification covers it; "
        "it stays in the Main Booley Directory"
    )


class SnapshotError(WorktreeError):
    """The Snapshot could not be listed or copied."""


def _unlink_existing(path: Path) -> None:
    """Remove a symlink or non-directory at *path* without following it."""
    if os.path.lexists(path):
        path.unlink()


def _place(source: Path, destination: Path) -> None:
    """Copy one entry, replacing what stands at *destination* as an archive extraction does."""
    mode = source.lstat().st_mode
    if stat.S_ISSOCK(mode):
        return
    if stat.S_ISDIR(mode):
        if destination.is_symlink() or not destination.is_dir():
            _unlink_existing(destination)
        destination.mkdir(parents=True, exist_ok=True)
        for entry in sorted(source.iterdir()):
            if entry.name not in _LEFT_OUT_NAMES:
                _place(entry, destination / entry.name)
        shutil.copystat(source, destination, follow_symlinks=False)
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    _unlink_existing(destination)
    if stat.S_ISLNK(mode):
        destination.symlink_to(source.readlink())
    elif stat.S_ISREG(mode):
        shutil.copy2(source, destination, follow_symlinks=False)
    elif stat.S_ISFIFO(mode):
        os.mkfifo(destination, stat.S_IMODE(mode))
    else:
        raise OSError(f"cannot copy special file {source}")


def copy_snapshot(source: Path, destination: Path) -> list[str]:
    """Copy the Snapshot of the Booley Directory *source* into *destination*.

    Returns the unclassified paths it left behind; the caller names them.

    Raises:
        SnapshotError: *source* cannot be listed or an entry cannot be copied.
    """
    try:
        copied, unclassified = snapshot_entries(source)
    except OSError as exc:
        raise SnapshotError(f"cannot list the Booley Directory for the Snapshot: {exc}") from exc
    try:
        destination.mkdir(parents=True, exist_ok=True)
        for path in copied:
            if _LEFT_OUT_NAMES.isdisjoint(PurePosixPath(path).parts):
                _place(source / path, destination / path)
    except OSError as exc:
        raise SnapshotError(f"copying the Snapshot failed: {exc}") from exc
    return unclassified
