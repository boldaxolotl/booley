"""Warn when a Project file changed while the attempts ran (#6430).

The own run directory links the Project's directories, so a testbench or Pre-Sim
Command that writes through a link writes into the Project. Two walks of the Project,
one before the first attempt and one after the last, find those files; each attempt's
wall-clock window says which Test Runs could have written them.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from booley.flows.sim.record_reports import is_report_link

from .model import SimulationRecordManifest
from .own_run_directory import plans_own_run_directory
from .scheduler import ScheduledAttempt
from .test_run_binding import work_item_test_runs

_TOLERANCE_S = 2.0
_MAX_NAMES = 5
_MAX_LINES = 10

Snapshot = dict[str, tuple[int, int, int]]


def wall_clock() -> float:
    """The one clock read of the watch."""
    return time.time()


def _key(path: Path) -> str:
    return os.path.normcase(path)


def _raise(error: OSError) -> None:
    raise error


def _pruned(name: str) -> bool:
    return os.path.normcase(name) in {".git", "__pycache__"}


def _snapshot(project_root: Path, excluded: frozenset[str]) -> Snapshot | None:
    """Size, mtime and inode of every non-directory entry below the top-level directories.

    A link or junction is recorded as itself and never followed. A vanished entry is skipped;
    a directory that cannot be listed makes the snapshot ``None``, because the comparison
    would otherwise report its files as removed or added. The warning is advisory.
    """
    found: Snapshot = {}
    try:
        tops = sorted(project_root.iterdir())
        for top in tops:
            if (
                _pruned(top.name)
                or is_report_link(top)
                or not top.is_dir()
                or _key(top) in excluded
            ):
                continue
            for directory, dirnames, filenames in os.walk(top, onerror=_raise):
                links = [d for d in dirnames if is_report_link(Path(directory, d))]
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d not in links
                    and not _pruned(d)
                    and _key(Path(directory, d)) not in excluded
                ]
                for name in (*filenames, *links):
                    path = Path(directory, name)
                    try:
                        stat = path.lstat()
                    except OSError:
                        continue
                    found[path.relative_to(project_root).as_posix()] = (
                        stat.st_size,
                        stat.st_mtime_ns,
                        stat.st_ino,
                    )
    except OSError:
        return None
    return found


@dataclass
class ProjectWriteWatch:
    """The first snapshot and the attempts' windows; ``warnings`` takes the second snapshot."""

    project_root: Path
    excluded: frozenset[str]
    before: Snapshot
    windows: list[tuple[tuple[str, ...], float, float]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @classmethod
    def begin(
        cls,
        manifest: SimulationRecordManifest,
        items: Iterable[Mapping[str, object]],
        project_root: Path,
        excluded: Iterable[Path],
    ) -> ProjectWriteWatch | None:
        """Snapshot the Project when an own run directory serves several attempts."""
        if not plans_own_run_directory(manifest) or len(list(items)) < 2:
            return None
        keys = frozenset(_key(path.resolve()) for path in excluded)
        root = project_root.resolve()
        before = _snapshot(root, keys)
        return None if before is None else cls(root, keys, before)

    def timed(
        self, execute: Callable[[ScheduledAttempt, str | None], bool | None]
    ) -> Callable[[ScheduledAttempt, str | None], bool | None]:
        """Wrap *execute* so each call records its window."""

        def run(attempt: ScheduledAttempt, child_id: str | None) -> bool | None:
            names = tuple(
                run_.name for run_ in work_item_test_runs(cast(Mapping[str, object], attempt.item))
            )
            start = wall_clock()
            try:
                return execute(attempt, child_id)
            finally:
                with self._lock:
                    self.windows.append((names, start, wall_clock()))

        return run

    def warnings(self) -> tuple[str, ...]:
        """One line per added, changed or removed Project file, naming its Test Runs."""
        after = _snapshot(self.project_root, self.excluded)
        if after is None:
            return ()
        lines: list[str] = []
        for path in sorted(self.before.keys() | after.keys()):
            old, new = self.before.get(path), after.get(path)
            if old == new:
                continue
            kind = "added" if old is None else "removed" if new is None else "changed"
            names = self._names(None if new is None else new[1] / 1e9)
            lines.append(
                f"Project file {path} was {kind} while the attempts ran; "
                f"written during the attempts of: {names}"
            )
        if len(lines) > _MAX_LINES:
            more = len(lines) - _MAX_LINES
            lines = [
                *lines[:_MAX_LINES],
                f"{more} more Project files changed while the attempts ran",
            ]
        return tuple(lines)

    def _names(self, mtime: float | None) -> str:
        everyone = list(dict.fromkeys(name for names, _, _ in self.windows for name in names))
        chosen: list[str] = []
        if mtime is not None:
            for slack in (0.0, _TOLERANCE_S):
                chosen = [
                    name
                    for names, start, end in self.windows
                    if start - slack <= mtime <= end + slack
                    for name in names
                ]
                chosen = list(dict.fromkeys(chosen))
                if chosen:
                    break
        chosen = chosen or everyone
        shown = ", ".join(chosen[:_MAX_NAMES])
        return shown + (
            f" and {len(chosen) - _MAX_NAMES} more" if len(chosen) > _MAX_NAMES else ""
        )
