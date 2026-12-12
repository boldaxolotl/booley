"""Delete a checkout's old Flow output when a Flow starts (#7254, #7255).

``clean_checkout_state`` is the one entry point: each kind of Build Booley State it
knows is deleted once it is older than its ``[retention]`` age. Today the kinds are
the starting Flow's report run folders (``build/flow-reports/<flow>/<N>``), every
Flow console transcript (``build/flow-console/invocation-*``) and the build trees
under ``build/edalize/``.

A run folder is deleted only when its run is shown to be over: a Flow holds
``.invocation-<N>.lock`` beside the folder from reservation until the invocation ends
(:func:`hold_report_run`), and the cleanup must take that lock without waiting. A
folder is first renamed to the tombstone ``.pruned-<N>``, which number allocators
still count, so a number is never reused; the highest tombstone stays as an empty
directory. Nothing below a link or Windows reparse point is followed. Every failure
is logged and left for a later start; a Flow's outcome never depends on the cleanup.

A build tree is a Simulation slot (``sim/<20 hex>``, leased on its ``lease.lock``) or an
FPGA or Synthesis work root (``<flow>/<leaf>`` and its ``<leaf>-*`` siblings, leased on
``<flow>/.locks/<leaf>.lock``). Each lease writes a stamp (:func:`write_build_tree_stamp`),
inside the slot or beside the lock, and the stamp, not a file time, gives the tree's age. A
tree is retired only under its lease lock, taken without waiting, and never when the
starting Flow names it among its own. A tree without a readable stamp is stamped as used
now and kept. A retired slot keeps its (now empty) folder and lock file, so a lessee
already waiting on the lock holds a valid one.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import secrets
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
from booley.core.atomic_files import Durability, atomic_write_text
from booley.core.file_lock import acquire_file_lock, release_file_lock
from booley.core.timefmt import parse_timestamp, rfc3339_from_epoch, utc_now_rfc3339
from booley.runtime.regular_file import pin_directory_windows, windows_directory_path

logger = logging.getLogger(__name__)

# One shared budget per Flow start, checked before every removal.
_BUDGET_S = 2.0
_DAY_S = 86_400
_MAX_DAYS = 1_000_000  # about 2,700 years: older than any file, and small enough for a float
_TOMBSTONE = ".pruned-"
_TRANSCRIPT_PREFIX = "invocation-"
_ACTIVE_TRANSCRIPT = "active"
_FINISHED_RUN = "report.json"
# A build tree's stamp: inside a Simulation slot, beside the lock of a work root.
SLOT_STAMP = "last-used"
WORK_ROOT_STAMP_SUFFIX = ".last-used"
_STAMP_LIMIT = 64
_SLOT_NAME = re.compile(r"[0-9a-f]{20}")
_SIMULATION_SLOTS = "sim"
_SLOT_LEASE = "lease.lock"
_WORK_ROOT_LOCKS = ".locks"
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


def write_build_tree_stamp(path: Path) -> None:
    """Record now as the last use of the build tree whose stamp is *path*.

    A failure is logged and swallowed: a missed stamp can cost a rebuild, never a run.
    """
    try:
        atomic_write_text(path, f"{utc_now_rfc3339()}\n", durability=Durability.NONE)
    except OSError as exc:
        logger.warning("cannot record the last use of build tree %s: %s", path, exc)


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
            return os.open(name, flags, 0o600, dir_fd=self._fd)
        return os.open(self.path / name, flags, 0o600)

    def create_file(self, name: str, data: bytes) -> None:
        """Create regular file *name* holding *data*; ``FileExistsError`` when the name is taken."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(self.open_file(name, flags | getattr(os, "O_BINARY", 0)), "wb") as handle:
            handle.write(data)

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

    def move_to(self, name: str, target: _Directory, new_name: str) -> None:
        """Rename entry *name* into directory *target* as *new_name*."""
        if _BY_DESCRIPTOR:
            os.rename(name, new_name, src_dir_fd=self._fd, dst_dir_fd=target._fd)
        else:
            (self.path / name).rename(target.path / new_name)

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

    def newest_mtime(self) -> float:
        """The newest modification time of this directory and its direct entries."""
        newest = os.fstat(self._fd).st_mtime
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
    """One cleanup's age cut-off and shared deadline."""

    cutoff: float
    deadline: float
    clock: Callable[[], float]

    @classmethod
    def of(cls, started: float, days: int, deadline: float, clock: Callable[[], float]) -> _Sweep:
        """The sweep that spares what was used within *days* of *started*; a huge age never overflows."""
        return cls(started - min(days, _MAX_DAYS) * _DAY_S, deadline, clock)

    def spent(self) -> bool:
        return self.clock() >= self.deadline


def clean_checkout_state(
    project_root: Path,
    booley_dir: Path,
    *,
    flow: str,
    keeps: Callable[[HeldRun], bool],
    own_build_trees: frozenset[Path] | None = frozenset(),
    report_dir: Path | None = None,
    now: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Delete *flow*'s old report run folders, every old transcript and the unused build trees.

    The ages come from ``[retention]`` in *project_root*'s ``booley.toml``
    (``flow_reports_days``, ``build_trees_days``); ``0`` turns that kind off. *keeps* is
    the starting Flow's own rule for a run folder that must stay; it reads the folder
    only through the descriptor the cleanup holds on it. A *report_dir* chosen inside the
    cleaned roots turns the report kinds off for this start. *own_build_trees* are the
    trees the starting Flow leases, which stay; ``None`` (the Flow could not name them)
    turns the build tree kind off for this start. Never raises.
    """
    reports = booley_dir_parts.FLOW_REPORTS.under(booley_dir)
    console = booley_dir_parts.FLOW_CONSOLE.under(booley_dir)
    try:
        config = RetentionConfig.load(project_root)
        report_days = (
            0 if _custom_root_inside(report_dir, reports, console) else config.flow_reports_days
        )
        tree_days = 0 if own_build_trees is None else config.build_trees_days
    except Exception as exc:  # noqa: BLE001 — the Flow-start boundary: an invalid key never stops a Flow
        logger.warning("old Flow output was not deleted: %s", exc)
        return
    if report_days == 0 and tree_days == 0:
        return
    started = time.time() if now is None else now
    deadline = clock() + _BUDGET_S
    try:
        root = _Directory.open_root(booley_dir)
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError as exc:
        logger.warning("old Flow output was not deleted: %s", exc)
        return
    kinds = _kinds(
        root,
        flow,
        keeps,
        report_sweep=_Sweep.of(started, report_days, deadline, clock) if report_days else None,
        tree_sweep=_Sweep.of(started, tree_days, deadline, clock) if tree_days else None,
        own_build_trees=own_build_trees,
        started=started,
    )
    with root:
        for kind in kinds:
            try:
                kind()
            except Exception as exc:  # noqa: BLE001 — the Flow-start boundary: cleanup never fails a Flow
                logger.warning("old Flow output was not deleted: %s", exc)


def _kinds(
    root: _Directory,
    flow: str,
    keeps: Callable[[HeldRun], bool],
    *,
    report_sweep: _Sweep | None,
    tree_sweep: _Sweep | None,
    own_build_trees: frozenset[Path] | None,
    started: float,
) -> list[Callable[[], None]]:
    """The cleanups to run for this start, one callable per kind that is on."""
    kinds: list[Callable[[], None]] = []
    if report_sweep is not None:
        kinds += [
            lambda: _clean_report_runs(root, flow, keeps, report_sweep),
            lambda: _clean_transcripts(root, report_sweep),
        ]
    if tree_sweep is not None and own_build_trees is not None:
        named = own_build_trees
        kinds.append(
            lambda: _clean_build_trees(
                root, frozenset(path.resolve() for path in named), tree_sweep, started
            )
        )
    return kinds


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
    """Empty and remove a transcript tombstone."""
    if console.clear(name, sweep) and not sweep.spent():
        with suppress(FileNotFoundError):
            console.rmdir(name)


def _clean_build_trees(root: _Directory, own: frozenset[Path], sweep: _Sweep, now: float) -> None:
    """Retire the build trees below ``build/edalize/`` whose stamp is older than the cut-off."""
    with ExitStack() as stack:
        builds = _open_below(stack, root, _parts(booley_dir_parts.EDALIZE_BUILDS))
        if builds is None:
            return
        for name in sorted(builds.names()):
            if not name.startswith(".") and not sweep.spent():
                _attempt(
                    builds,
                    name,
                    lambda flow_dir: _clean_flow_builds(builds, flow_dir, own, sweep, now),
                )


def _clean_flow_builds(
    builds: _Directory, name: str, own: frozenset[Path], sweep: _Sweep, now: float
) -> None:
    """Empty one Flow folder's leftover tombstones, then retire its old trees except *own*."""
    try:
        flow_dir = builds.child(name)
    except (FileNotFoundError, NotADirectoryError):
        return
    with flow_dir:
        names = sorted(flow_dir.names())
        for dead in (entry for entry in names if entry.startswith(_TOMBSTONE)):
            if not sweep.spent():
                _attempt(flow_dir, dead, lambda old: _drop(flow_dir, old, sweep))
        if name == _SIMULATION_SLOTS:
            trees, retire = [entry for entry in names if _SLOT_NAME.fullmatch(entry)], _retire_slot
        else:
            leaves = {entry.split("-", 1)[0] for entry in names if not entry.startswith(".")}
            trees, retire = sorted(leaves), _retire_work_root
        for tree in trees:
            if sweep.spent():
                return
            if (flow_dir.path / tree).resolve() not in own:
                _attempt(flow_dir, tree, lambda leaf: retire(flow_dir, leaf, sweep, now))


def _stamp_time(stamps: _Directory, name: str) -> float | None:
    """When stamp *name* says its tree was last used; ``None`` when it is absent or unreadable."""
    try:
        text = stamps.read_file(name, _STAMP_LIMIT).decode("ascii")
        return parse_timestamp(text.strip()).timestamp()
    except (OSError, ValueError):
        return None


def _first_sight(stamps: _Directory, name: str, now: float) -> None:
    """Stamp a tree no readable stamp covers as used at *now*; it stays this start."""
    with suppress(FileNotFoundError):
        stamps.unlink(name)  # an unreadable stamp is replaced
    with suppress(FileExistsError):  # a lease stamped it meanwhile
        stamps.create_file(name, f"{rfc3339_from_epoch(now)}\n".encode("ascii"))


def _retire_slot(sim: _Directory, name: str, sweep: _Sweep, now: float) -> None:
    """Retire slot *name* when its stamp is old and nobody holds its lease.

    Every step tolerates its target being gone, so a retry after a partial retirement
    completes. The stamp goes last: a slot that still has it stays a candidate.
    """
    try:
        slot = sim.child(name)
    except (FileNotFoundError, NotADirectoryError):
        return
    tombstone = f"{_TOMBSTONE}{name}-{secrets.token_hex(4)}"
    with slot:
        if not slot.exists(_SLOT_LEASE):
            return
        when = _stamp_time(slot, SLOT_STAMP)
        if when is None:  # a slot with no generation and no pointer was retired already
            if slot.exists("g") or slot.exists("current.json"):
                _first_sight(slot, SLOT_STAMP, now)
            return
        if when >= sweep.cutoff:
            return
        with _taken(slot, _SLOT_LEASE, required=True) as taken:
            if not taken or _used_since(slot, SLOT_STAMP, sweep):
                return
            with suppress(FileNotFoundError):
                slot.unlink("current.json")
            with suppress(FileNotFoundError):
                slot.move_to("g", sim, tombstone)
            slot.unlink(SLOT_STAMP)
    if sim.exists(tombstone):
        _attempt(sim, tombstone, lambda dead: _drop(sim, dead, sweep))


def _used_since(stamps: _Directory, name: str, sweep: _Sweep) -> bool:
    """Whether the stamp read again under the lease is gone or newer than the cut-off."""
    when = _stamp_time(stamps, name)
    return when is None or when >= sweep.cutoff


def _retire_work_root(flow_dir: _Directory, leaf: str, sweep: _Sweep, now: float) -> None:
    """Retire work root *leaf* and its ``<leaf>-*`` siblings when its stamp is old and its lease is free.

    A *leaf* that is a link is a relocated root: its lessees lock the link's target, so the
    lock and stamp named *leaf* say nothing about use, and the root is kept.
    """
    if flow_dir.is_link(leaf):
        return
    try:
        locks = flow_dir.child(_WORK_ROOT_LOCKS)
    except (FileNotFoundError, NotADirectoryError):
        return
    lock, stamp = f"{leaf}.lock", f"{leaf}{WORK_ROOT_STAMP_SUFFIX}"
    tombstones: list[str] = []
    with locks:
        if not locks.exists(lock):
            return
        when = _stamp_time(locks, stamp)
        if when is None:
            _first_sight(locks, stamp, now)
            return
        if when >= sweep.cutoff:
            return
        with _taken(locks, lock, required=True) as taken:
            if not taken or _used_since(locks, stamp, sweep):
                return
            for member in flow_dir.names():
                if member == leaf or member.startswith(f"{leaf}-"):
                    tombstone = f"{_TOMBSTONE}{member}-{secrets.token_hex(4)}"
                    flow_dir.rename(member, tombstone)
                    tombstones.append(tombstone)
            locks.unlink(stamp)
    for tombstone in tombstones:
        _attempt(flow_dir, tombstone, lambda dead: _drop(flow_dir, dead, sweep))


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
