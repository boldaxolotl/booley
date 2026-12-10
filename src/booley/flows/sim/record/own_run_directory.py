"""Fill a claimed run directory with links that make it look like the Project Root (#6423).

The directory itself is created, marked, and removed by ``claimed_run_directory``;
this module only fills it. Every link is absolute and points at the Project entry.
"""

from __future__ import annotations

import glob
import os
import uuid
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import cast

from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.booley_layout import BooleyLayoutError
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.flows.sim.backends.shared import BOOLEY_DUMP_VCD_NAME
from booley.flows.sim.config import sim_runs_root
from booley.runtime.project_repositories import git_ls_files

from .model import SimulationRecordManifest

# The marker's name, also looked up directly in a Job's runtime root.
_COMMIT_EXPORT_MARKER = PurePosixPath(booley_dir_parts.COMMIT_EXPORT_MARKER.pattern).name
_PROBE_ATTEMPTS = 3


def _is_commit_export(project_root: Path) -> bool:
    runtime_override = os.environ.get("BOOLEY_RUNTIME_DIR", "").strip()
    if runtime_override and (Path(runtime_override) / _COMMIT_EXPORT_MARKER).is_file():
        return True
    try:
        marker = BooleyPaths.for_checkout(project_root).path(booley_dir_parts.COMMIT_EXPORT_MARKER)
    except (BooleyLayoutError, FileNotFoundError, SourceCheckoutProjectError):
        return False
    return marker.is_file()


def _ensure_probe_directory(directory: Path, created: list[Path]) -> None:
    """Create missing directories under *directory* top-down and record each one created."""
    missing: list[Path] = []
    current = directory
    while not os.path.lexists(current) and current != current.parent:
        missing.append(current)
        current = current.parent
    for path in reversed(missing):
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            continue
        created.append(path)


def probe_run_view_symlinks(project_root: Path) -> str | None:
    """Return ``None`` if symlinks can be created and removed under the simulation runs root.

    Returns a single-line failure reason on ``OSError`` or ``NotImplementedError``.
    """
    runs = sim_runs_root(project_root)
    target = project_root.resolve()
    reason = ""
    for attempt in range(_PROBE_ATTEMPTS):
        probe = runs / f".booley-symlink-probe-{uuid.uuid4().hex}"
        created: list[Path] = []
        try:
            _ensure_probe_directory(runs, created)
            probe.symlink_to(target, target_is_directory=True)
            probe.unlink()
            return None
        except (OSError, NotImplementedError) as exc:
            if (
                isinstance(exc, FileNotFoundError)
                and attempt + 1 < _PROBE_ATTEMPTS
                and not os.path.lexists(runs)
            ):
                continue
            reason = str(exc) or type(exc).__name__
            break
        finally:
            with suppress(OSError):
                probe.unlink(missing_ok=True)
            for directory in reversed(created):
                with suppress(OSError):
                    directory.rmdir()
    return reason


def run_view_fallback_warning(shared_run_cwd: str, reason: str) -> str:
    """Format the warning emitted when Run Views fall back to the shared run directory."""
    detail = " ".join(reason.split())
    location = "the Project Root" if shared_run_cwd == "." else f"{shared_run_cwd!r}"
    return (
        f"Run Views skipped because symlinks cannot be created in the Booley Directory "
        f"({detail}); running attempts serially in the shared run directory ({location})."
    )


def plans_own_run_directory(manifest: SimulationRecordManifest) -> bool:
    """Whether the record froze a Run View per attempt."""
    workload = cast(Mapping[str, object], manifest.document["workload"])
    return cast(Mapping[str, object], workload["run_cwd"])["kind"] == "own"


class OwnRunDirectoryError(RuntimeError):
    """The directory cannot be built as asked."""


@dataclass(frozen=True, slots=True)
class OwnRunDirectory:
    """One attempt directory that mirrors *project_root* except for the *written* paths.

    The simulation runs in ``directory / cwd``; each *written* path is relative to that
    working directory, which a literal ``run_cwd`` (#6413) places below the attempt directory.
    """

    directory: Path  # the claimed, marked attempt directory
    project_root: Path  # absolute
    booley_dir: Path  # the Booley Directory; never linked
    written: frozenset[PurePosixPath] = frozenset()  # relative to the working directory
    cwd: PurePosixPath = field(
        default_factory=PurePosixPath
    )  # the working directory, relative to both roots

    def __post_init__(self) -> None:
        for path in (*self.written, *([self.cwd] if self.cwd.parts else [])):
            if (
                not path.parts
                or path.is_absolute()
                or ".." in path.parts
                or any("\\" in part or ":" in part for part in path.parts)
            ):
                raise ValueError(f"written path must stay inside the Project Root: {path}")

    def build(self) -> None:
        """Link the top-level entries, then make each written path's ancestors real directories."""
        self.link_new_entries()
        for ancestor in self._ancestors():
            target = self.directory / ancestor
            if target.is_symlink():
                raise OwnRunDirectoryError(
                    f"written path runs through a link to the Project: {target}"
                )
            target.mkdir(exist_ok=True)
            self._link_entries(ancestor)

    def _written(self) -> frozenset[PurePosixPath]:
        return frozenset(self.cwd / path for path in self.written)

    def _ancestors(self) -> list[PurePosixPath]:
        ancestors = {parent for path in self._written() for parent in path.parents if parent.parts}
        ancestors.update(parent for parent in (self.cwd, *self.cwd.parents) if parent.parts)
        return sorted(ancestors, key=lambda item: len(item.parts))

    def link_new_entries(self) -> None:
        """Link the Project entries that the directory does not have yet.

        That is the top level and each real ancestor directory of a written path, where a
        Pre-Sim Command may have created an input beside an output.
        """
        self._link_entries(PurePosixPath())
        for ancestor in self._ancestors():
            if (self.directory / ancestor).is_dir():
                self._link_entries(ancestor)

    def _link_entries(self, relative: PurePosixPath) -> None:
        source = self.project_root / relative
        if not source.is_dir() or self._inside_booley_dir(source):
            return
        private = {
            os.path.normcase(path.parts[len(relative.parts)])
            for path in self._written()
            if len(path.parts) > len(relative.parts)
            and path.parts[: len(relative.parts)] == relative.parts
        }
        entries = [
            entry
            for entry in sorted(source.iterdir())
            if os.path.normcase(entry.name) not in private
            and not os.path.lexists(self.directory / relative / entry.name)
            and not self._is_booley_dir(entry)
        ]
        if not relative.parts:
            entries = self._without_untracked_files(entries)
        for entry in entries:
            (self.directory / relative / entry.name).symlink_to(
                entry, target_is_directory=entry.is_dir()
            )

    def _inside_booley_dir(self, path: Path) -> bool:
        """Whether *path* is the Booley Directory or below it: its content is never linked."""
        return path.resolve().is_relative_to(self.booley_dir.resolve())

    def _is_booley_dir(self, entry: Path) -> bool:
        try:
            return entry.samefile(self.booley_dir)
        except OSError:  # a dangling or cyclic link is not the Booley Directory
            return False

    def _without_untracked_files(self, entries: list[Path]) -> list[Path]:
        files = [entry.name for entry in entries if not entry.is_dir()]
        listed = untracked_files(self.project_root, files)
        return [entry for entry in entries if entry.name not in listed]


def untracked_files(project_root: Path, names: list[str]) -> frozenset[str]:
    """The top-level file *names* Git does not track, ignored ones included.

    Clean commit exports hold only exported tracked files (and post-setup outputs) with no
    Git repository, so every top-level file is linked without invoking Git.

    Raises:
        OwnRunDirectoryError: Git cannot answer.
    """
    if not names or _is_commit_export(project_root):
        return frozenset()
    listed = git_ls_files(project_root, ["--others"], names)
    if listed is None:
        raise OwnRunDirectoryError(
            f"Git cannot list the untracked files of the Project Root: {project_root}"
        )
    return frozenset(listed)


def declared_trace_pattern(entry: str) -> PurePosixPath | None:
    """Return the relative pattern of a ``trace_files`` *entry*; ``None`` for a fixed location.

    An absolute entry or one with ``..`` names a place no run directory can contain.
    """
    pattern = PurePosixPath(entry.replace("\\", "/"))
    if not pattern.parts or pattern.is_absolute() or ".." in pattern.parts:
        return None
    return pattern


def written_paths(
    run_root: Path, destinations: Iterable[str], trace_files: Iterable[str]
) -> frozenset[PurePosixPath]:
    """The paths, relative to *run_root* (the Project's working directory), a run writes.

    The own run directory keeps them private.

    These are the simulator dump, every ``copyto`` destination, and each relative
    ``trace_files`` entry: cut after its first glob component (the literal prefix becomes a
    real directory), every Project path it matches now (an existing file is hidden, not
    linked, so the run writes a fresh private one), and each existing directory a glob
    component can match above its last component (so a new file there is written privately).
    """
    paths = {PurePosixPath(BOOLEY_DUMP_VCD_NAME), *map(PurePosixPath, destinations)}
    for entry in trace_files:
        pattern = declared_trace_pattern(entry)
        if pattern is None:
            continue
        magic = [index for index, part in enumerate(pattern.parts) if glob.has_magic(part)]
        paths.add(
            PurePosixPath(*pattern.parts[: (magic[0] if magic else len(pattern.parts) - 1) + 1])
        )
        paths.update(
            PurePosixPath(match.relative_to(run_root).as_posix())
            for match in run_root.glob(pattern.as_posix())
        )
        for index in range(1, len(pattern.parts)):
            prefix = pattern.parts[:index]
            if not any(glob.has_magic(part) for part in prefix):
                continue
            paths.update(
                PurePosixPath(match.relative_to(run_root).as_posix(), pattern.parts[-1])
                for match in run_root.glob(PurePosixPath(*prefix).as_posix())
                if match.is_dir()
            )
    return frozenset(paths)


def own_run_directory(
    directory: Path,
    project_root: Path,
    destinations: Iterable[str],
    trace_files: Iterable[str],
    cwd: PurePosixPath,
) -> OwnRunDirectory:
    """Build the :class:`OwnRunDirectory` mirroring *project_root* for one attempt."""
    root = project_root.resolve()
    return OwnRunDirectory(
        directory=directory,
        project_root=root,
        booley_dir=BooleyPaths.for_checkout(project_root).checkout_dir,
        written=written_paths(root / cwd, destinations, trace_files),
        cwd=cwd,
    )
