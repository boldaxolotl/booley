"""Safe directory creation and tree removal helpers."""

from __future__ import annotations

import errno
import logging
import os
import shutil
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from booley.core.booley_layout import BOOLEY_DIR_NAME
from booley.core.path_links import is_link_or_junction

logger = logging.getLogger(__name__)

# Directories the running endpoint must not recreate (its checkout and Booley Directory).
_run_roots: tuple[Path, ...] = ()


class RemovedDirectoryError(FileNotFoundError):
    """Creating a directory would recreate a checkout or Booley Directory someone removed."""

    def __init__(self, directory: Path) -> None:
        super().__init__(
            errno.ENOENT, f"{directory} was removed; not recreating it", str(directory)
        )
        self.directory = directory


@contextmanager
def run_roots(*roots: Path) -> Iterator[None]:
    """Refuse recreating *roots* in :func:`make_directories` while the block runs.

    The roots are process-wide, not per thread: Flows write from worker threads. A
    process runs one endpoint invocation at a time, so nested blocks only add roots.
    """
    global _run_roots
    previous = _run_roots
    _run_roots = (*previous, *(root.absolute() for root in roots))
    try:
        yield
    finally:
        _run_roots = previous


def missing_directories(path: Path) -> list[Path]:
    """The directories ``mkdir -p path`` would create, outermost first.

    Raises :class:`RemovedDirectoryError` when that would recreate a run root, or a
    ``.booley`` whose parent is gone: someone removed it, so recreating it would
    leave an orphan that no worktree owns.
    """
    missing: list[Path] = []
    current = path.absolute()
    while not current.is_dir():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    missing.reverse()
    for index, directory in enumerate(missing):
        if directory in _run_roots:
            raise RemovedDirectoryError(directory)
        # Outside a run (a child process has no run roots) the name is the only signal.
        if directory.name == BOOLEY_DIR_NAME and index > 0:
            raise RemovedDirectoryError(missing[index - 1])
    return missing


def make_directories(path: Path) -> None:
    """``mkdir -p`` that never recreates a run root or a removed checkout.

    Directories are created one level at a time, so a root removed meanwhile fails
    the next ``mkdir`` instead of coming back.
    """
    for directory in missing_directories(path):
        directory.mkdir(exist_ok=True)


def _strip_windows_reparse_points(root: Path) -> None:
    """Remove NTFS junctions/reparse points under root before rmtree."""
    try:
        for dirpath, dirnames, _ in os.walk(str(root), topdown=True):
            for dirname in list(dirnames):
                path = Path(dirpath) / dirname
                try:
                    if is_link_or_junction(path.lstat(), any_reparse_point=True):
                        path.rmdir()
                        dirnames.remove(dirname)
                except OSError as e:
                    logger.debug("Failed to remove reparse point %s: %s", path, e)
    except OSError as e:
        logger.debug("Failed to walk %s for reparse points: %s", root, e)


_NOT_RETRIED = (os.open, os.scandir, os.lstat, os.listdir)


def safe_rmtree(path: str | Path, *, protect_git_root: bool = True) -> None:
    """Remove a tree while handling Windows read-only files and junctions.

    Git object files and Docker-created artifacts can be read-only on Windows.
    Worktrees can also contain NTFS junctions that `shutil.rmtree` may follow
    or fail to stat. This helper centralizes the retry behavior so cleanup
    paths do not each grow their own slightly different version. A read-only
    folder inside the tree is made writable by its owner so its entries can go.
    """
    root = Path(path)
    if not root.exists():
        return
    if protect_git_root and (root / ".git" / "HEAD").exists():
        raise ValueError(f"refusing to remove git root: {root}")

    if sys.platform == "win32":
        _strip_windows_reparse_points(root)

    def _on_error(func: Callable[[str], Any], failed_path: str, exc_info: Any) -> None:
        # chmod follows links: never alter the target of a symlink or junction we remove.
        failed = Path(failed_path)
        if not is_link_or_junction(failed):
            if failed.is_dir():
                failed.chmod(stat.S_IMODE(failed.stat().st_mode) | stat.S_IRWXU)
            else:
                failed.chmod(stat.S_IWRITE)
            if failed != root:
                # A read-only parent folder refuses the removal of its entries.
                parent_mode = failed.parent.stat().st_mode
                failed.parent.chmod(parent_mode | stat.S_IWUSR | stat.S_IXUSR)
        if func in _NOT_RETRIED and exc_info is not None:
            raise exc_info[1]  # a folder that could not be opened or listed cannot be retried
        func(failed_path)

    shutil.rmtree(root, onerror=_on_error)
