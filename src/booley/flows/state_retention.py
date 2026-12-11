"""Delete a checkout's old Flow output when a Flow starts (#7254).

``clean_checkout_state`` is the one entry point: each kind of Build Booley State it
knows is deleted once it is older than its ``[retention]`` age. Today the kinds are
the starting Flow's report run folders (``build/flow-reports/<flow>/<N>``) and every
Flow console transcript (``build/flow-console/invocation-*``).

A run folder is deleted only when its run is shown to be over: a Flow holds
``.invocation-<N>.lock`` beside the folder from reservation until the invocation ends
(:func:`hold_report_run`), and the cleanup must take that lock without waiting. A
folder is first renamed to the tombstone ``.pruned-<N>``, which number allocators
still count, so a number is never reused; the highest tombstone stays as an empty
directory. Nothing below a link or Windows reparse point is followed. Every failure
is logged and left for a later start; a Flow's outcome never depends on the cleanup.
"""

from __future__ import annotations

import errno
import logging
import os
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from booley.config.settings import RetentionConfig
from booley.core import booley_dir_parts
from booley.core.file_lock import acquire_file_lock, release_file_lock

logger = logging.getLogger(__name__)

# One shared budget per Flow start, checked before every removal.
_BUDGET_S = 2.0
_DAY_S = 86_400
_TOMBSTONE = ".pruned-"
_TRANSCRIPT_PREFIX = "invocation-"
_ACTIVE_TRANSCRIPT = "active"
_FINISHED_RUN = "report.json"
_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
# What os.open raises for a directory replaced by a link (O_NOFOLLOW) or a file.
_NOT_A_DIRECTORY = frozenset({errno.ELOOP, errno.EMLINK, errno.ENOTDIR})


def invocation_lock_path(run: Path) -> Path:
    """The lock file beside run folder ``<reports_root>/<flow>/<N>``."""
    return run.with_name(f".invocation-{run.name}.lock")


def hold_report_run(run: Path) -> IO[bytes] | None:
    """Lock *run*'s lock file for the invocation; ``None`` when it cannot.

    A run that cannot lock leaves no lock file it created, so the cleanup keeps its
    folder until a ``report.json`` shows the run finished.
    """
    lock = invocation_lock_path(run)
    if _is_link(lock):
        return None
    created = not os.path.lexists(lock)
    try:
        handle = lock.open("a+b")
    except OSError:
        return None
    try:
        acquire_file_lock(handle)
    except OSError:
        handle.close()
        if created:
            with suppress(OSError):
                lock.unlink()
        return None
    return handle


def release_report_run(handle: IO[bytes] | None) -> None:
    """Release a lock :func:`hold_report_run` took; a released or absent one is ignored."""
    if handle is None:
        return
    try:
        release_file_lock(handle)
    except OSError:
        logger.debug("Could not release a report run lock", exc_info=True)
    finally:
        handle.close()


@dataclass(frozen=True)
class _Sweep:
    """One cleanup's age cut-off and shared deadline."""

    cutoff: float
    deadline: float
    clock: Callable[[], float]

    def spent(self) -> bool:
        return self.clock() >= self.deadline


def clean_checkout_state(
    project_root: Path,
    booley_dir: Path,
    *,
    flow: str,
    keeps: Callable[[Path], bool],
    report_dir: Path | None = None,
    now: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Delete *flow*'s old report run folders and every old transcript of *booley_dir*.

    The age comes from ``[retention] flow_reports_days`` in *project_root*'s
    ``booley.toml``; ``0`` deletes nothing. *keeps* is the starting Flow's own rule
    for a run folder that must stay. A *report_dir* chosen inside the cleaned roots
    turns the cleanup off for this start. Never raises.
    """
    reports = booley_dir_parts.FLOW_REPORTS.under(booley_dir)
    console = booley_dir_parts.FLOW_CONSOLE.under(booley_dir)
    try:
        days = RetentionConfig.load(project_root).flow_reports_days
        if days == 0 or _custom_root_inside(report_dir, reports, console):
            return
    except Exception as exc:  # noqa: BLE001 — the Flow-start boundary: an invalid key never stops a Flow
        logger.warning("old Flow output was not deleted: %s", exc)
        return
    sweep = _Sweep(
        cutoff=(time.time() if now is None else now) - days * _DAY_S,
        deadline=clock() + _BUDGET_S,
        clock=clock,
    )
    kinds: tuple[Callable[[], None], ...] = (
        lambda: _clean_report_runs(booley_dir, reports, flow, keeps, sweep),
        lambda: _clean_transcripts(booley_dir, console, sweep),
    )
    for kind in kinds:
        try:
            kind()
        except Exception as exc:  # noqa: BLE001 — the Flow-start boundary: cleanup never fails a Flow
            logger.warning("old Flow output was not deleted: %s", exc)


def _custom_root_inside(report_dir: Path | None, reports: Path, console: Path) -> bool:
    """Whether a custom report root lies inside a root the cleanup deletes from."""
    if report_dir is None:
        return False
    chosen = report_dir.resolve()
    return chosen != reports.resolve() and any(
        chosen.is_relative_to(root.resolve()) for root in (reports, console)
    )


def _clean_report_runs(
    booley_dir: Path, reports: Path, flow: str, keeps: Callable[[Path], bool], sweep: _Sweep
) -> None:
    """Empty leftover tombstones, then delete each old run folder that is over."""
    flow_dir = reports / flow
    if (
        flow in {"", ".", ".."}
        or Path(flow).name != flow
        or not _plain_below(booley_dir, flow_dir)
    ):
        return
    names = _names(flow_dir)
    for number in sorted(_numbers(names, prefix=_TOMBSTONE)):
        if sweep.spent():
            return
        _attempt(flow_dir / f"{_TOMBSTONE}{number}", lambda path: _settle(path, sweep))
    for number in sorted(_numbers(names, prefix="")):
        if sweep.spent():
            return
        _attempt(flow_dir / str(number), lambda run: _prune_run(run, keeps, sweep))


def _prune_run(run: Path, keeps: Callable[[Path], bool], sweep: _Sweep) -> None:
    """Claim *run* under its lock when it is old, over and not kept; then remove it."""
    lock = invocation_lock_path(run)
    if _is_link(run) or _is_link(lock) or not run.is_dir() or _newest_mtime(run) >= sweep.cutoff:
        return
    finished = os.path.lexists(run / _FINISHED_RUN)
    tombstone = run.with_name(f"{_TOMBSTONE}{run.name}")
    with _taken(lock, required=not finished) as taken:
        if not taken or keeps(run):
            return
        try:
            run.rename(tombstone)
        except FileNotFoundError:  # a concurrent cleanup claimed it
            return
    _attempt(tombstone, lambda path: _settle(path, sweep))


def _settle(tombstone: Path, sweep: _Sweep) -> None:
    """Drop the lock file and empty *tombstone*; remove it only when a higher number keeps the numbering."""
    if sweep.spent() or _is_link(tombstone):
        return
    number = int(tombstone.name.removeprefix(_TOMBSTONE))
    with suppress(FileNotFoundError):
        invocation_lock_path(tombstone.with_name(str(number))).unlink()
    if not _empty_within(tombstone, sweep) or sweep.spent():
        return
    names = _names(tombstone.parent)
    if (
        max(_numbers(names, prefix=""), default=0) > number
        or max(_numbers(names, prefix=_TOMBSTONE), default=0) > number
    ):
        with suppress(FileNotFoundError):
            tombstone.rmdir()


def _clean_transcripts(booley_dir: Path, console: Path, sweep: _Sweep) -> None:
    """Remove leftover transcript tombstones, then each old finished transcript."""
    if not _plain_below(booley_dir, console):
        return
    names = sorted(_names(console))
    for name in names:
        if name.startswith(_TOMBSTONE) and not sweep.spent():
            _attempt(console / name, lambda path: _drop(path, sweep))
    for name in names:
        if name.startswith(_TRANSCRIPT_PREFIX) and not sweep.spent():
            _attempt(console / name, lambda path: _prune_transcript(path, sweep))


def _prune_transcript(directory: Path, sweep: _Sweep) -> None:
    if (
        _is_link(directory)
        or not directory.is_dir()
        or os.path.lexists(directory / _ACTIVE_TRANSCRIPT)
        or _newest_mtime(directory) >= sweep.cutoff
    ):
        return
    tombstone = directory.with_name(f"{_TOMBSTONE}{directory.name}")
    try:
        directory.rename(tombstone)
    except FileNotFoundError:  # a concurrent cleanup claimed it
        return
    _attempt(tombstone, lambda path: _drop(path, sweep))


def _drop(tombstone: Path, sweep: _Sweep) -> None:
    """Empty and remove a transcript tombstone."""
    if not _is_link(tombstone) and _empty_within(tombstone, sweep) and not sweep.spent():
        with suppress(FileNotFoundError):
            tombstone.rmdir()


def _attempt(path: Path, action: Callable[[Path], None]) -> None:
    """Run one item's deletion; a failure is logged and the item left for a later start."""
    try:
        action(path)
    except (OSError, ValueError) as exc:
        logger.warning("cannot delete %s: %s", path, exc)


@contextmanager
def _taken(lock: Path, *, required: bool) -> Iterator[bool]:
    """Yield whether the run behind *lock* is over: its lock taken, or none needed.

    An absent lock file answers ``not required``. The file is never created, followed
    or written; one that cannot be opened or locked keeps the run.
    """
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(lock, flags)
    except FileNotFoundError:
        fd = None
    except OSError:  # a directory, a link (O_NOFOLLOW) or an unreadable file
        fd = -1
    if fd is None or fd < 0:
        yield fd is None and not required
        return
    with os.fdopen(fd, "r+b") as handle:
        taken = _lock_regular_file(handle)
        try:
            yield taken
        finally:
            if taken:
                release_file_lock(handle)


def _lock_regular_file(handle: IO[bytes]) -> bool:
    """Lock *handle* without waiting or writing; ``False`` when busy or not a regular file."""
    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
        return False
    try:
        acquire_file_lock(handle, preserve_contents=True)
    except OSError:  # busy, or a lock the platform refuses: the run may be live
        return False
    return True


def _empty_within(tree: Path, sweep: _Sweep) -> bool:
    """Remove *tree*'s contents until the deadline; return whether it is empty.

    Links and reparse points are removed, never entered. *tree* itself stays. Where the
    platform can, the walk goes through directory descriptors, so a directory replaced
    by a link during the walk is removed, not followed.
    """
    if {os.open, os.unlink, os.rmdir} <= os.supports_dir_fd and os.scandir in os.supports_fd:
        descriptor = os.open(tree, _DIRECTORY_FLAGS)
        try:
            return _empty_descriptor(descriptor, sweep)
        finally:
            os.close(descriptor)
    return _empty_by_path(tree, sweep)


def _empty_descriptor(directory: int, sweep: _Sweep) -> bool:
    """Remove the contents of open *directory* until the deadline; return whether it is empty."""
    with os.scandir(directory) as scan:
        entries = list(scan)
    for entry in entries:
        if sweep.spent():
            return False
        try:
            child = os.open(entry.name, _DIRECTORY_FLAGS, dir_fd=directory)
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno not in _NOT_A_DIRECTORY:
                raise
            with suppress(FileNotFoundError):
                os.unlink(entry.name, dir_fd=directory)
            continue
        try:
            emptied = _empty_descriptor(child, sweep)
        finally:
            os.close(child)
        if not emptied or sweep.spent():
            return False
        with suppress(FileNotFoundError):
            os.rmdir(entry.name, dir_fd=directory)
    return True


def _empty_by_path(tree: Path, sweep: _Sweep) -> bool:
    """:func:`_empty_within` where the platform has no directory descriptors (Windows)."""
    stack, directories = [tree], list[Path]()
    while stack:
        with os.scandir(stack.pop()) as scan:
            entries = list(scan)
        for entry in entries:
            if sweep.spent():
                return False
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode) and not _link_info(info):
                stack.append(Path(entry.path))
                directories.append(Path(entry.path))
            else:
                _remove_file(Path(entry.path), info)
    for directory in reversed(directories):
        if sweep.spent():
            return False
        with suppress(FileNotFoundError):
            directory.rmdir()
    return True


def _remove_file(path: Path, info: os.stat_result) -> None:
    """Unlink *path*; a read-only file (Windows refuses those) gets write permission and one retry."""
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except PermissionError:
        if _link_info(info) or info.st_mode & stat.S_IWRITE:
            raise
        path.chmod(stat.S_IMODE(info.st_mode) | stat.S_IWRITE)
        path.unlink()


def _plain_below(booley_dir: Path, path: Path) -> bool:
    """Whether every directory from *booley_dir* down to *path* is a real directory."""
    for candidate in (path, *path.parents):
        if candidate == booley_dir:
            return True
        try:
            info = candidate.lstat()
        except OSError:
            return False
        if not stat.S_ISDIR(info.st_mode) or _link_info(info):
            return False
    return False


def _names(directory: Path) -> list[str]:
    with os.scandir(directory) as scan:
        return [entry.name for entry in scan]


def _numbers(names: list[str], *, prefix: str) -> list[int]:
    """The run numbers among *names* that carry exactly *prefix*."""
    return [
        int(name.removeprefix(prefix))
        for name in names
        if name.startswith(prefix)
        and name.removeprefix(prefix).isdigit()
        and name.removeprefix(prefix).isascii()
    ]


def _newest_mtime(directory: Path) -> float:
    """The newest modification time of *directory* and its direct entries."""
    newest = directory.lstat().st_mtime
    with os.scandir(directory) as scan:
        for entry in scan:
            newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
    return newest


def _is_link(path: Path) -> bool:
    """Whether *path* is a link or reparse point; an unreadable entry counts as one."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return _link_info(info)


def _link_info(info: os.stat_result) -> bool:
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & reparse)
