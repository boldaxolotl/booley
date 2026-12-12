"""Delete a Project's old Flow output when a Flow starts (#7254, #7248).

``clean_flow_start_state`` is the one entry point: each kind of Build or Common Booley
State it knows is deleted once it is older than its ``[retention]`` age. The kinds are
the starting Flow's report run folders (``build/flow-reports/<flow>/<N>``), every Flow console
transcript (``build/flow-console/invocation-*``) and, in Common Booley State, the
session folders ``job_logs/<session>`` whose newest file is old and that hold no
running or queued Job and no ``measure --target`` run's measurements. Only the last kind is shared by every checkout, so it runs
under ``JOB_LOGS_RETENTION_LOCK``, taken without waiting: a start that finds it held
skips that kind.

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
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import IO, Protocol

from booley.config.settings import RetentionConfig
from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.directories import make_directories
from booley.core.file_lock import acquire_file_lock, release_file_lock, try_file_lock
from booley.core.process_identity import ProcessIdentity
from booley.runtime.job_records import STATUS_RUNNING, JobRecord, derive_status, parse_record
from booley.runtime.pid import DEAD_PROCESS_STATES, observe_process
from booley.runtime.regular_file import pin_directory_windows, windows_directory_path

logger = logging.getLogger(__name__)

# One shared budget per Flow start, checked before every removal.
_BUDGET_S = 2.0
_DAY_S = 86_400
_TOMBSTONE = ".pruned-"
_TRANSCRIPT_PREFIX = "invocation-"
_ACTIVE_TRANSCRIPT = "active"
_RECORD_LIMIT = 1 << 20
_FINISHED_RUN = "report.json"
_ROOT_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
_DIRECTORY_FLAGS = _ROOT_FLAGS | getattr(os, "O_NOFOLLOW", 0)
# What os.open raises for a directory replaced by a link (O_NOFOLLOW) or a file.
_NOT_A_DIRECTORY = frozenset({errno.ELOOP, errno.EMLINK, errno.ENOTDIR})
# Work through directory descriptors where the platform has them (every POSIX host).
_BY_DESCRIPTOR = {
    os.open,
    os.stat,
    os.unlink,
    os.rmdir,
    os.rename,
} <= os.supports_dir_fd and os.scandir in os.supports_fd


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


def _pin(path: Path, *, follow: bool = False) -> int:
    """Open directory *path* by path and keep it open; a link is refused unless *follow*."""
    if sys.platform == "win32":  # pragma: no cover - runs on native Windows only
        return pin_directory_windows(path, follow=follow)
    return os.open(path, _ROOT_FLAGS if follow else _DIRECTORY_FLAGS)


def _final_path(fd: int, path: Path) -> Path:
    """The path directory *fd* really is, every link resolved; a descriptor walk needs none."""
    return path if _BY_DESCRIPTOR else windows_directory_path(fd)


class HeldRun(Protocol):
    """A run folder the cleanup holds open: a keep rule reads it only through this.

    Every read goes through the descriptor or handle the cleanup holds on the folder,
    so a path replaced or a link retargeted meanwhile changes nothing it reads. A link,
    a reparse point or a file where a directory is expected is never entered.
    """

    @property
    def path(self) -> Path: ...

    def exists(self, name: str) -> bool: ...

    def is_link(self, name: str) -> bool: ...

    def names(self) -> list[str]: ...

    def child(self, name: str) -> AbstractContextManager[HeldRun]: ...

    def read_file(self, name: str, limit: int) -> bytes: ...


class _Directory:
    """A directory the cleanup holds open: every deletion goes through it.

    Where the platform has directory descriptors, entries are reached relative to the
    descriptor, so a path replaced meanwhile changes nothing. Otherwise (Windows) entries
    are reached by the root's final path, read from its handle once it is held (so a
    link at or above the Booley Directory is never resolved again), below handles that
    deny renaming or replacing each directory. A child is opened without following links.
    """

    def __init__(self, path: Path, fd: int) -> None:
        self.path = path
        self._fd = fd

    @classmethod
    def open_root(cls, path: Path) -> _Directory:
        """Open the checkout's Booley Directory itself; it is the owner's, so a link to it is followed."""
        fd = _pin(path, follow=True)
        try:
            return cls(_final_path(fd, path), fd)
        except BaseException:
            os.close(fd)
            raise

    def __enter__(self) -> _Directory:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        os.close(self._fd)

    def child(self, name: str) -> _Directory:
        """Open directory *name*; ``NotADirectoryError`` for a link, reparse point or file."""
        try:
            fd = (
                os.open(name, _DIRECTORY_FLAGS, dir_fd=self._fd)
                if _BY_DESCRIPTOR
                else _pin(self.path / name)
            )
        except OSError as exc:
            if exc.errno in _NOT_A_DIRECTORY:
                raise NotADirectoryError(exc.errno, exc.strerror, name) from exc
            raise
        try:
            info = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode) or _link_info(info):
                raise NotADirectoryError(errno.ENOTDIR, "not a plain directory", name)
        except BaseException:
            os.close(fd)
            raise
        return _Directory(self.path / name, fd)

    def names(self) -> list[str]:
        with self._scan() as scan:
            return [entry.name for entry in scan]

    def holds(self, name: str, child: _Directory) -> bool:
        """Whether entry *name* is still the directory *child* holds.

        Without directory descriptors (Windows) the handle denies replacing the entry.
        """
        if not _BY_DESCRIPTOR:
            return True
        entry, held = self.lstat(name), os.fstat(child._fd)
        return (entry.st_dev, entry.st_ino) == (held.st_dev, held.st_ino)

    def lstat(self, name: str) -> os.stat_result:
        if _BY_DESCRIPTOR:
            return os.stat(name, dir_fd=self._fd, follow_symlinks=False)
        return (self.path / name).lstat()

    def exists(self, name: str) -> bool:
        try:
            self.lstat(name)
        except FileNotFoundError:
            return False
        return True

    def is_link(self, name: str) -> bool:
        """Whether *name* is a link or reparse point; an unreadable entry counts as one."""
        try:
            return _link_info(self.lstat(name))
        except FileNotFoundError:
            return False
        except OSError:
            return True

    def open_file(self, name: str, flags: int) -> int:
        if _BY_DESCRIPTOR:
            return os.open(name, flags, dir_fd=self._fd)
        return os.open(self.path / name, flags)

    def read_file(self, name: str, limit: int) -> bytes:
        """Read regular file *name* of at most *limit* bytes; ``OSError`` for a link, another kind or more."""
        if self.is_link(name):
            raise OSError(errno.ELOOP, "a link is never read", name)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(self.open_file(name, flags | getattr(os, "O_BINARY", 0)), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise OSError(errno.EINVAL, "not a regular file", name)
            raw = handle.read(limit + 1)
        if len(raw) > limit:
            raise OSError(errno.EFBIG, "file exceeds its size limit", name)
        return raw

    def rename(self, name: str, new_name: str) -> None:
        if _BY_DESCRIPTOR:
            os.rename(name, new_name, src_dir_fd=self._fd, dst_dir_fd=self._fd)
        else:
            (self.path / name).rename(self.path / new_name)

    def rmdir(self, name: str) -> None:
        if _BY_DESCRIPTOR:
            os.rmdir(name, dir_fd=self._fd)
        else:
            (self.path / name).rmdir()

    def unlink(self, name: str) -> None:
        """Remove file or link *name*.

        A read-only file (Windows refuses those) gets write permission, set without
        following a link, and one retry; where that cannot be done the file stays.
        """
        if _BY_DESCRIPTOR:
            os.unlink(name, dir_fd=self._fd)
            return
        path = self.path / name
        try:
            path.unlink()
        except PermissionError as refused:
            info = path.lstat()
            if _link_info(info) or info.st_mode & stat.S_IWRITE:
                raise
            try:
                path.chmod(stat.S_IMODE(info.st_mode) | stat.S_IWRITE, follow_symlinks=False)
            except NotImplementedError:  # no chmod that spares a swapped-in link: the file stays
                raise refused from None
            path.unlink()

    def modified(self) -> float:
        """This directory's own modification time."""
        return os.fstat(self._fd).st_mtime

    def newest_mtime(self) -> float:
        """The newest modification time of this directory and its direct entries."""
        newest = self.modified()
        with self._scan() as scan:
            for entry in scan:
                newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
        return newest

    def clear(self, name: str, sweep: _Sweep) -> bool:
        """Empty directory *name* until the deadline; ``False`` when not empty or not a plain directory."""
        try:
            child = self.child(name)
        except NotADirectoryError:
            return False
        with child:
            return child.empty(sweep)

    def empty(self, sweep: _Sweep) -> bool:
        """Remove this directory's contents until the deadline; return whether it is empty.

        A link or reparse point is removed, never entered. The directory itself stays.
        """
        for name in self.names():
            if sweep.spent():
                return False
            try:
                child = self.child(name)
            except FileNotFoundError:
                continue
            except NotADirectoryError:
                with suppress(FileNotFoundError):
                    self.unlink(name)
                continue
            with child:
                emptied = child.empty(sweep)
            if not emptied or sweep.spent():
                return False
            with suppress(FileNotFoundError):
                self.rmdir(name)
        return True

    def _scan(self) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        return os.scandir(self._fd if _BY_DESCRIPTOR else self.path)


def _open_below(stack: ExitStack, root: _Directory, parts: tuple[str, ...]) -> _Directory | None:
    """Open *parts* below *root*, each kept open on *stack*; ``None`` when one is absent or not a plain directory."""
    directory = root
    for part in parts:
        try:
            directory = stack.enter_context(directory.child(part))
        except (FileNotFoundError, NotADirectoryError):
            return None
    return directory


def _parts(row: booley_dir_parts.BooleyDirPath) -> tuple[str, ...]:
    return tuple(row.pattern.rstrip("/").split("/"))


@dataclass(frozen=True)
class _Sweep:
    """One kind's age cut-off, the Flow start's time and the deadline all kinds share."""

    cutoff: float
    now: float
    deadline: float
    clock: Callable[[], float]

    def spent(self) -> bool:
        return self.clock() >= self.deadline


def clean_flow_start_state(
    project_root: Path,
    booley_dir: Path,
    *,
    flow: str,
    keeps: Callable[[HeldRun], bool],
    report_dir: Path | None = None,
    now: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Delete *flow*'s old report run folders, every old transcript of *booley_dir* and old ``job_logs`` sessions.

    The ages come from ``[retention]`` in *project_root*'s ``booley.toml``
    (``flow_reports_days`` for the first two kinds, ``job_logs_days`` for the sessions
    of the Project's Common Booley State); ``0`` deletes nothing of that kind. *keeps*
    is the starting Flow's own rule for a run folder that must stay; it reads the
    folder only through the descriptor the cleanup holds on it. A *report_dir* chosen
    inside the cleaned roots turns the checkout kinds off for this start. Never raises.
    """
    try:
        config = RetentionConfig.load(project_root)
    except Exception as exc:  # noqa: BLE001 — the Flow-start boundary: an invalid key never stops a Flow
        logger.warning("old Flow output was not deleted: %s", exc)
        return
    started = time.time() if now is None else now
    deadline = clock() + _BUDGET_S

    def sweep(days: int) -> _Sweep:
        return _Sweep(started - days * _DAY_S, started, deadline, clock)

    if config.flow_reports_days > 0:
        reports_sweep = sweep(config.flow_reports_days)
        _guarded(
            lambda: _clean_checkout_kinds(booley_dir, flow, keeps, report_dir, reports_sweep),
            "old Flow output was not deleted",
        )
    if config.job_logs_days > 0:
        logs_sweep = sweep(config.job_logs_days)
        _guarded(
            lambda: _clean_job_logs(project_root, logs_sweep),
            "old job_logs sessions were not deleted",
        )


def _guarded(kind: Callable[[], None], failure: str) -> None:
    """Run one kind of cleanup; a failure is logged as *failure* and never raised."""
    try:
        kind()
    except Exception as exc:  # noqa: BLE001 — the Flow-start boundary: cleanup never fails a Flow
        logger.warning("%s: %s", failure, exc)


def _clean_checkout_kinds(
    booley_dir: Path,
    flow: str,
    keeps: Callable[[HeldRun], bool],
    report_dir: Path | None,
    sweep: _Sweep,
) -> None:
    """Clean the checkout's own Build Booley State: *flow*'s report runs and the transcripts."""
    reports = booley_dir_parts.FLOW_REPORTS.under(booley_dir)
    console = booley_dir_parts.FLOW_CONSOLE.under(booley_dir)
    if _custom_root_inside(report_dir, reports, console):
        return
    try:
        root = _Directory.open_root(booley_dir)
    except (FileNotFoundError, NotADirectoryError):
        return
    kinds: tuple[Callable[[], None], ...] = (
        lambda: _clean_report_runs(root, flow, keeps, sweep),
        lambda: _clean_transcripts(root, sweep),
    )
    with root:
        for kind in kinds:
            _guarded(kind, "old Flow output was not deleted")


def _custom_root_inside(report_dir: Path | None, reports: Path, console: Path) -> bool:
    """Whether a custom report root lies inside a root the cleanup deletes from."""
    if report_dir is None:
        return False
    chosen = report_dir.resolve()
    return chosen != reports.resolve() and any(
        chosen.is_relative_to(root.resolve()) for root in (reports, console)
    )


def _clean_report_runs(
    root: _Directory, flow: str, keeps: Callable[[HeldRun], bool], sweep: _Sweep
) -> None:
    """Empty leftover tombstones, then delete each old run folder that is over."""
    if flow in {"", ".", ".."} or Path(flow).name != flow:
        return
    with ExitStack() as stack:
        flow_dir = _open_below(stack, root, (*_parts(booley_dir_parts.FLOW_REPORTS), flow))
        if flow_dir is None:
            return
        names = flow_dir.names()
        for number in sorted(_numbers(names, prefix=_TOMBSTONE)):
            if sweep.spent():
                return
            _attempt(
                flow_dir, f"{_TOMBSTONE}{number}", lambda dead: _settle(flow_dir, dead, sweep)
            )
        for number in sorted(_numbers(names, prefix="")):
            if sweep.spent():
                return
            _attempt(flow_dir, str(number), lambda run: _prune_run(flow_dir, run, keeps, sweep))


def _prune_run(
    flow_dir: _Directory, name: str, keeps: Callable[[HeldRun], bool], sweep: _Sweep
) -> None:
    """Claim run folder *name* under its lock when it is old, over and not kept; then remove it."""
    lock = f".invocation-{name}.lock"
    if flow_dir.is_link(lock):
        return
    try:
        with flow_dir.child(name) as run:  # closed again before the rename (Windows)
            if run.newest_mtime() >= sweep.cutoff:
                return
            finished = run.exists(_FINISHED_RUN)
    except NotADirectoryError:  # a link, a reparse point or a file
        return
    tombstone = f"{_TOMBSTONE}{name}"
    with _taken(flow_dir, lock, required=not finished) as taken:
        if not taken:
            return
        if _kept(flow_dir, name, keeps):
            return
        try:
            flow_dir.rename(name, tombstone)
        except FileNotFoundError:  # a concurrent cleanup claimed it
            return
    _attempt(flow_dir, tombstone, lambda dead: _settle(flow_dir, dead, sweep))


def _kept(flow_dir: _Directory, name: str, keeps: Callable[[HeldRun], bool]) -> bool:
    """Whether run folder *name* stays: the Flow's rule, reading the folder it holds, says so.

    The folder that is read must be the entry the rename then moves, so one replaced
    meanwhile, or gone, stays. The folder is closed again before the rename (Windows).
    """
    try:
        with flow_dir.child(name) as run:
            return keeps(run) or not flow_dir.holds(name, run)
    except (FileNotFoundError, NotADirectoryError):
        return True


def _settle(flow_dir: _Directory, name: str, sweep: _Sweep) -> None:
    """Drop the lock file and empty tombstone *name*; remove it only when a higher number keeps the numbering."""
    if sweep.spent():
        return
    number = int(name.removeprefix(_TOMBSTONE))
    with suppress(FileNotFoundError):
        flow_dir.unlink(f".invocation-{number}.lock")
    if not flow_dir.clear(name, sweep) or sweep.spent():
        return
    names = flow_dir.names()
    if (
        max(_numbers(names, prefix=""), default=0) > number
        or max(_numbers(names, prefix=_TOMBSTONE), default=0) > number
    ):
        with suppress(FileNotFoundError):
            flow_dir.rmdir(name)


def _clean_transcripts(root: _Directory, sweep: _Sweep) -> None:
    """Remove leftover transcript tombstones, then each old finished transcript."""
    with ExitStack() as stack:
        console = _open_below(stack, root, _parts(booley_dir_parts.FLOW_CONSOLE))
        if console is None:
            return
        names = sorted(console.names())
        for name in names:
            if name.startswith(_TOMBSTONE) and not sweep.spent():
                _attempt(console, name, lambda dead: _drop(console, dead, sweep))
        for name in names:
            if name.startswith(_TRANSCRIPT_PREFIX) and not sweep.spent():
                _attempt(console, name, lambda old: _prune_transcript(console, old, sweep))


def _prune_transcript(console: _Directory, name: str, sweep: _Sweep) -> None:
    try:
        with console.child(name) as directory:  # closed again before the rename (Windows)
            if directory.exists(_ACTIVE_TRANSCRIPT) or directory.newest_mtime() >= sweep.cutoff:
                return
    except NotADirectoryError:
        return
    tombstone = f"{_TOMBSTONE}{name}"
    try:
        console.rename(name, tombstone)
    except FileNotFoundError:  # a concurrent cleanup claimed it
        return
    _attempt(console, tombstone, lambda dead: _drop(console, dead, sweep))


def _drop(console: _Directory, name: str, sweep: _Sweep) -> None:
    """Empty and remove a tombstone."""
    if console.clear(name, sweep) and not sweep.spent():
        with suppress(FileNotFoundError):
            console.rmdir(name)


def _clean_job_logs(project_root: Path, sweep: _Sweep) -> None:
    """Delete the Project's old ``job_logs`` sessions, unless another Flow start is doing it.

    The sessions are Common Booley State, so every checkout of the Project cleans the
    same folder. The lock is taken without waiting: a start that finds it held skips
    this kind and is never delayed.
    """
    common = BooleyPaths.for_checkout(project_root).common_dir
    if not booley_dir_parts.JOB_LOGS.under(common).is_dir():
        return  # no Job ever logged here: leave no lock file behind
    lock = booley_dir_parts.JOB_LOGS_RETENTION_LOCK.under(common)
    make_directories(lock.parent)
    with lock.open("a+b") as handle, try_file_lock(handle) as taken:
        if not taken:
            logger.info(
                "old job_logs sessions were not deleted: another Flow start is cleaning them"
            )
            return
        with _Directory.open_root(common) as root, ExitStack() as stack:
            logs = _open_below(stack, root, _parts(booley_dir_parts.JOB_LOGS))
            if logs is not None:
                _prune_sessions(logs, sweep)


def _prune_sessions(logs: _Directory, sweep: _Sweep) -> None:
    """Remove leftover session tombstones, then each old session no Job needs."""
    names = sorted(logs.names())
    for name in names:
        if name.startswith(_TOMBSTONE) and not sweep.spent():
            _attempt(logs, name, lambda dead: _drop(logs, dead, sweep))
    for name in names:
        if not name.startswith(".") and not sweep.spent():
            _attempt(logs, name, lambda session: _prune_session(logs, session, sweep))


def _prune_session(logs: _Directory, name: str, sweep: _Sweep) -> None:
    """Move session *name* to a tombstone when it is old and no Job needs it; then remove it."""
    try:
        with logs.child(name) as session:  # closed again before the rename (Windows)
            if _in_use(session, sweep) or not logs.holds(name, session):
                return  # a session another process put in its place is not the one inspected
    except NotADirectoryError:  # a link, a reparse point or a file
        return
    tombstone = f"{_TOMBSTONE}{name}"
    try:
        logs.rename(name, tombstone)
    except FileNotFoundError:  # a concurrent cleanup claimed it
        return
    _attempt(logs, tombstone, lambda dead: _drop(logs, dead, sweep))


def _in_use(session: _Directory, sweep: _Sweep) -> bool:
    """Whether *session* stays: a Job may still run, it holds a ``measure --target`` run's measurements, a file is newer than the age, or time ran out."""
    with ExitStack() as stack:
        jobs = _open_below(stack, session, _parts(booley_dir_parts.RUNTIME_JOBS))
        if jobs is not None and _jobs_in_use(jobs, sweep):
            return True
    return _holds_measurement(session, sweep) or _newest_file_is_recent(session, sweep)


def _holds_measurement(session: _Directory, sweep: _Sweep) -> bool:
    """Whether a Job folder below *session* keeps ``measure --target`` measurements, or the budget ends first.

    A ``booley measure --target`` run is stored beside its Job's log, not in the Main Booley
    Directory (:mod:`booley.harness.measure_command`); that output is never deleted.
    """
    for name in session.names():
        if sweep.spent():
            return True
        try:
            with ExitStack() as stack, session.child(name) as job:
                if _open_below(stack, job, _parts(booley_dir_parts.MEASUREMENTS)) is not None:
                    return True
        except (FileNotFoundError, NotADirectoryError):  # a file, a link or a vanished entry
            continue
    return False


def _jobs_in_use(jobs: _Directory, sweep: _Sweep) -> bool:
    """Whether a Job record shows a Job that may still run, or the budget ends before they are read.

    A record file newer than the age keeps the session unread. An older one is read
    through the held directory (regular files only, bounded size), so a pipe or a huge
    file cannot stall a Flow start; an unreadable record raises ``OSError`` and the
    session stays. A malformed record is no Job.
    """
    for name in sorted(jobs.names()):
        if sweep.spent():
            return True
        if not name.endswith(".json"):
            continue
        if jobs.lstat(name).st_mtime >= sweep.cutoff:
            return True
        record = parse_record(jobs.read_file(name, _RECORD_LIMIT))
        if record is not None and _job_unfinished(record, sweep.now):
            return True
    return False


def _job_unfinished(record: JobRecord, now: float) -> bool:
    """Whether *record* is a Job that is running or queued, or whose process still lives here.

    Inside its time budget a ``running`` record counts whatever its PID says: the Job
    may run in another Sandbox's PID namespace. Past it, the recorded process identity
    decides (the start time makes a recycled PID read as dead), so a Standalone Job
    that outlives its placeholder timeout keeps its session.
    """
    if record.status != STATUS_RUNNING:
        return False
    within_budget = derive_status(
        record, lambda _pid: True, now=now, read_cmdline=lambda _pid: None
    )
    if within_budget == STATUS_RUNNING:
        return True
    identity = ProcessIdentity.from_payload(record.process_identity)
    return identity is not None and observe_process(identity).state not in DEAD_PROCESS_STATES


def _newest_file_is_recent(session: _Directory, sweep: _Sweep) -> bool:
    """Whether a file below *session* is newer than the age, or the budget ended the walk.

    Directory times are ignored, so removing a file from an old session does not keep
    it. A session without any file is judged by its own folder.
    """
    found = False
    for mtime in _file_mtimes(session, sweep):
        found = True
        if mtime >= sweep.cutoff:
            return True
    if sweep.spent():
        return True
    return not found and session.modified() >= sweep.cutoff


def _file_mtimes(directory: _Directory, sweep: _Sweep) -> Iterator[float]:
    """The modification time of every non-directory entry below *directory*; links are not entered."""
    for name in directory.names():
        if sweep.spent():
            return
        try:
            child = directory.child(name)
        except NotADirectoryError:  # a file, a link or a reparse point
            yield directory.lstat(name).st_mtime
            continue
        with child:
            yield from _file_mtimes(child, sweep)


def _attempt(directory: _Directory, name: str, action: Callable[[str], None]) -> None:
    """Run one item's deletion; a failure is logged and the item left for a later start."""
    try:
        action(name)
    except (OSError, ValueError) as exc:
        logger.warning("cannot delete %s: %s", directory.path / name, exc)


@contextmanager
def _taken(directory: _Directory, lock: str, *, required: bool) -> Iterator[bool]:
    """Yield whether the run behind lock file *lock* is over: its lock taken, or none needed.

    An absent lock file answers ``not required``. The file is never created, followed
    or written; one that cannot be opened or locked keeps the run.
    """
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = directory.open_file(lock, flags)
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


def _numbers(names: list[str], *, prefix: str) -> list[int]:
    """The run numbers among *names* that carry exactly *prefix*."""
    return [
        int(name.removeprefix(prefix))
        for name in names
        if name.startswith(prefix)
        and name.removeprefix(prefix).isdigit()
        and name.removeprefix(prefix).isascii()
    ]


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
