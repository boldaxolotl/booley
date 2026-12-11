"""Doctor's Flow report folders: one per checked Flow and Target, per Doctor run (#7247).

Each Doctor run picks a random run name. A check of one Flow on one Target passes
``build/doctor/checks/<key>/<run>/flow-reports`` to the Flow as ``--report-dir`` and
holds ``<key>/<run>.lock`` until the Doctor run ends, so a concurrent Doctor sees that
folder as live and leaves it alone. When a check starts, it deletes the folders that
ended Doctor runs left under its key; when it passes, warns, or is skipped, it deletes
what its own Flow run added. A failed check keeps its folder, which its FAIL hint names.
Every deletion is best effort: a failure leaves the folder for a later run.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from booley.core.booley_dir import create_build_folder
from booley.core.booley_layout import DOCTOR_CHECKS_DIR, RETIRED_DOCTOR_REPORTS_DIR
from booley.core.directories import safe_rmtree
from booley.core.file_lock import acquire_file_lock, nonblocking_file_lock, release_file_lock
from booley.flows.sim.record import remove_dead_invocation

_RUN_NAME = re.compile(r"[0-9a-f]{12}")


def check_key(flow_name: str, target: str, selftest: str | None = None) -> str:
    """Name one check's folder ``<flow>.<target slug>[+selftest-<kind>]``.

    The slug's alphabet excludes ``+``, so a self-test key never equals a Target's.
    """
    from booley.flows.implementation_publication import target_report_slug

    key = f"{flow_name}.{target_report_slug(target)}"
    return f"{key}+selftest-{selftest}" if selftest else key


@dataclass
class DoctorReportFolders:
    """The report folders one Doctor run writes, and the locks that mark them live."""

    booley_dir: Path
    project_root: Path
    run_name: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    # Per key: this run's held lock, or None when ownership could not be shown.
    _locks: dict[str, TextIO | None] = field(default_factory=dict, init=False, repr=False)
    # Keys with a failed check in this run, whose run folder must stay.
    _failed: set[str] = field(default_factory=set, init=False, repr=False)

    def report_rel(self, key: str) -> Path:
        """Booley-Directory-relative ``--report-dir`` of this run's check *key*."""
        return DOCTOR_CHECKS_DIR / key / self.run_name / "flow-reports"

    def begin(self, key: str, flow_name: str) -> CheckReports:
        """Delete ended runs' folders of *key*, then create this run's and note its contents."""
        create_build_folder(self.booley_dir)
        key_dir = self.booley_dir / DOCTOR_CHECKS_DIR / key
        owned = self._claim(key, key_dir)
        if owned:
            for name in sorted(_run_names(key_dir) - {self.run_name}):
                _remove_ended_run(key_dir, name, self.project_root)
        root = self.booley_dir / self.report_rel(key)
        root.mkdir(parents=True, exist_ok=True)
        before = _invocations(root / flow_name) if owned else None
        return CheckReports(self, key, flow_name, root, before)

    def finish(self, reports: CheckReports, *, failed: bool) -> None:
        """Keep a failed check's reports; delete what a graded, non-failed run added."""
        if reports.before is None:
            return
        if failed:
            self._failed.add(reports.key)
            return
        endpoint = reports.root / reports.flow_name
        if _linked_below(self.booley_dir, endpoint):
            return
        present = _invocations(endpoint)
        if present is None:
            return
        added = present - reports.before
        _remove_invocations(endpoint, reports.flow_name, added, self.project_root)
        if reports.key not in self._failed and _invocations(endpoint) == frozenset():
            with contextlib.suppress(OSError):
                safe_rmtree(reports.root.parent)

    def close(self) -> None:
        """Release this run's locks; drop the lock and key folder of each run folder now gone."""
        for key, handle in self._locks.items():
            if handle is None:
                continue
            with contextlib.suppress(OSError):
                release_file_lock(handle)
            handle.close()
            key_dir = self.booley_dir / DOCTOR_CHECKS_DIR / key
            with contextlib.suppress(OSError):
                if not os.path.lexists(key_dir / self.run_name):
                    (key_dir / f"{self.run_name}.lock").unlink(missing_ok=True)
                    key_dir.rmdir()
        self._locks.clear()

    def _claim(self, key: str, key_dir: Path) -> bool:
        """Lock this run's folder of *key* once; ``False`` when ownership cannot be shown."""
        if key not in self._locks:
            self._locks[key] = None
            if not _linked_below(self.booley_dir, key_dir):
                self._locks[key] = _hold_lock(key_dir, key_dir / f"{self.run_name}.lock")
        return self._locks[key] is not None


@dataclass(frozen=True)
class CheckReports:
    """One check's report folder, and the invocation folders present when it began."""

    folders: DoctorReportFolders
    key: str
    flow_name: str
    root: Path
    # None: this run does not own the folder, so it deletes nothing in it.
    before: frozenset[str] | None

    def finish(self, *, failed: bool) -> None:
        """Keep a failed check's reports; delete what a graded, non-failed run added."""
        self.folders.finish(self, failed=failed)


def remove_retired_reports(booley_dir: Path, project_root: Path) -> None:
    """Delete the shared report root earlier Doctor versions wrote, best effort."""
    root = booley_dir / RETIRED_DOCTOR_REPORTS_DIR
    if os.path.lexists(root) and not _linked_below(booley_dir, root):
        _remove_tree(root, root / "sim", project_root)


def _hold_lock(key_dir: Path, path: Path) -> TextIO | None:
    try:
        key_dir.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+", encoding="utf-8")
    except OSError:
        return None
    try:
        acquire_file_lock(handle)
    except OSError:
        handle.close()
        return None
    return handle


def _remove_ended_run(key_dir: Path, name: str, project_root: Path) -> None:
    """Delete run *name*'s folder when its lock shows that Doctor run has ended."""
    lock = key_dir / f"{name}.lock"
    run = key_dir / name
    if _is_link(lock):
        return
    # A run creates its lock before it locks it: a lock without a folder may be that run's.
    existed = os.path.lexists(run)
    try:
        with lock.open("a+", encoding="utf-8") as handle, nonblocking_file_lock(handle):
            removed = _remove_tree(run, run / "flow-reports" / "sim", project_root)
    except OSError:  # a live run's lock, or one that cannot be opened: keep its folder
        return
    if removed and existed:
        with contextlib.suppress(OSError):
            lock.unlink(missing_ok=True)


def _remove_tree(tree: Path, sim_dir: Path, project_root: Path) -> bool:
    """Delete *tree*, first its Simulation invocations under their own locks."""
    if _is_link(tree) or _linked_below(tree, sim_dir):
        return False
    names = _invocations(sim_dir)
    if names is None or not _remove_invocations(sim_dir, "sim", names, project_root):
        return False
    with contextlib.suppress(OSError):
        safe_rmtree(tree)
    return not os.path.lexists(tree)


def _remove_invocations(
    endpoint: Path, flow_name: str, names: frozenset[str], project_root: Path
) -> bool:
    """Delete the named invocation folders; return whether all are gone."""
    kept = False
    for name in sorted(names):
        path = endpoint / name
        if _is_link(path):
            kept = True
        elif flow_name == "sim":
            kept = not remove_dead_invocation(path, project_root) or kept
        else:
            with contextlib.suppress(OSError):
                safe_rmtree(path)
            kept = os.path.lexists(path) or kept
    return not kept


def _invocations(endpoint: Path) -> frozenset[str] | None:
    """Names of the numbered invocation folders in *endpoint*; ``None`` when unreadable."""
    try:
        return frozenset(path.name for path in endpoint.iterdir() if path.name.isdigit())
    except FileNotFoundError:
        return frozenset()
    except OSError:
        return None


def _run_names(key_dir: Path) -> set[str]:
    """Run names with a folder or a lock under *key_dir*."""
    try:
        names = {path.name.removesuffix(".lock") for path in key_dir.iterdir()}
    except OSError:
        return set()
    return {name for name in names if _RUN_NAME.fullmatch(name)}


def _linked_below(top: Path, path: Path) -> bool:
    """Whether *path* or a parent of it below *top* is a link; ``True`` when not below *top*."""
    for candidate in (path, *path.parents):
        if candidate == top:
            return False
        if _is_link(candidate):
            return True
    return True


def _is_link(path: Path) -> bool:
    """Whether *path* is a symlink or a Windows junction or other reparse point, never following it."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:  # cannot tell: treat it as a link, so nothing below it is deleted
        return True
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & reparse)
