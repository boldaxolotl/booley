"""Give a linked worktree made by Git or T3 Code its own Booley Directory.

``booley worktree prepare`` adopts a worktree that Git or T3 Code made. These are its
steps without printing: which worktree of which Project a path names, and the Booley
Directory it gets (or loses again when the run fails).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from booley.core.booley_dir import BOOLEY_DIR_NAME, require_supported_layout
from booley.core.booley_layout import require_current_layout
from booley.core.directories import safe_rmtree
from booley.core.worktree_lock import worktree_mutation_lock
from booley.runtime.project_repositories import (
    GitDirectoryInspectionError,
    git_directories,
    run_git,
)
from booley.runtime.worktrees._errors import WorktreeError
from booley.runtime.worktrees._paths import worktree_booley_dir
from booley.runtime.worktrees._setup import (
    configure_worktree_git,
    copy_root_fusesoc_ignore,
    mark_fusesoc_ignore,
)
from booley.runtime.worktrees._snapshot import copy_snapshot

# In the worktree's own Git directory from a run's start to its success, so a failed or
# killed run leaves it. Not a Git setting: `git worktree add` copies those to a new worktree.
_UNFINISHED_MARKER = "booley-prepare-unfinished"


class WorktreePrepareError(WorktreeError):
    """A worktree cannot be prepared; the message names the cause."""


@dataclass(frozen=True)
class PrepareTarget:
    """A linked worktree and the main checkout of the Project it belongs to."""

    main: Path
    worktree: Path
    git_dir: Path

    @property
    def name(self) -> str:
        """The worktree's folder name."""
        return self.worktree.name


@dataclass(frozen=True)
class WorktreeBooleyDir:
    """The worktree's own Booley Directory and what this run did to get it."""

    kind: Literal["tracked", "snapshot"]
    path: Path
    created: bool
    skipped: tuple[str, ...] = ()


def prepare_target(path: Path) -> PrepareTarget | None:
    """Return the linked worktree *path* is in, or ``None`` outside a Booley Project.

    Raises:
        WorktreePrepareError: *path* is not a directory, or it is in the main checkout.
    """
    if not path.is_dir():
        raise WorktreePrepareError(f"{path} is not a directory")
    try:
        directories = git_directories(path)
    except GitDirectoryInspectionError:
        return None
    common_dir = directories.common_dir
    if common_dir.name != ".git":
        return _superproject_target(path)
    main = common_dir.parent
    require_current_layout(main)
    if _is_booley_directory(main):
        raise WorktreePrepareError(
            f"{main} is a Booley Directory, not a worktree; "
            "run booley worktree prepare in the worktree that holds it"
        )
    if not (main / BOOLEY_DIR_NAME).is_dir():
        return None
    if directories.git_dir == common_dir:
        raise WorktreePrepareError(
            f"{main} is the main checkout of a Booley Project; "
            "run booley worktree prepare in a linked worktree"
        )
    top = run_git(path, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise WorktreePrepareError(
            f"cannot find the worktree root of {path}: {top.stderr.strip()}"
        )
    worktree = Path(top.stdout.strip())
    require_current_layout(worktree)
    return PrepareTarget(main, worktree, directories.git_dir)


def _superproject_target(path: Path) -> PrepareTarget | None:
    """The target of the superproject *path* is a submodule of, or ``None`` outside one."""
    outer = run_git(path, "rev-parse", "--show-superproject-working-tree")
    if outer.returncode != 0 or not outer.stdout.strip():
        return None
    return prepare_target(Path(outer.stdout.strip()))


def _is_booley_directory(folder: Path) -> bool:
    """Whether *folder* is the Booley Directory of the checkout around it."""
    around = run_git(folder.parent, "rev-parse", "--show-toplevel")
    return around.returncode == 0 and (
        (Path(around.stdout.strip()) / BOOLEY_DIR_NAME).resolve() == folder.resolve()
    )


def check_booley_dir(target: PrepareTarget) -> Path:
    """Refuse a Booley Directory that prepare must not touch; return where the worktree's own goes.

    Raises:
        WorktreePrepareError: the directory links out of the worktree.
    """
    nested = target.worktree / BOOLEY_DIR_NAME
    if nested.is_symlink() or not nested.resolve().is_relative_to(target.worktree.resolve()):
        raise WorktreePrepareError(
            f"{nested} is a link out of the worktree; it would share another checkout's configuration"
        )
    return nested


def _tracked(target: PrepareTarget, nested: Path) -> bool:
    relative = nested.relative_to(target.worktree).as_posix()
    return bool(run_git(target.worktree, "ls-files", "-z", "--", relative).stdout)


def give_booley_dir(target: PrepareTarget) -> WorktreeBooleyDir:
    """Give *target.worktree* its Booley Directory unless it already has one.

    Git-tracked contents stay as they are; otherwise the worktree gets a Snapshot,
    published atomically so an existing directory is always complete.

    Raises:
        WorktreePrepareError: :func:`check_booley_dir` refuses the directory.
    """
    nested = check_booley_dir(target)
    if _tracked(target, nested):
        return WorktreeBooleyDir("tracked", nested, created=False)
    return _give_snapshot(target, nested)


def _give_snapshot(target: PrepareTarget, nested: Path) -> WorktreeBooleyDir:
    if nested.exists():
        return WorktreeBooleyDir("snapshot", nested, created=False)
    staging = nested.with_name(f"{nested.name}.prepare-{os.getpid()}")
    safe_rmtree(staging)  # a killed run's leftovers (the process ID may repeat) are never kept
    try:
        skipped = copy_snapshot(target.main / BOOLEY_DIR_NAME, staging)
        staging.rename(nested)
    finally:
        safe_rmtree(staging)
    return WorktreeBooleyDir("snapshot", nested, created=True, skipped=tuple(skipped))


def remove_booley_dir(made: WorktreeBooleyDir) -> None:
    """Remove the Booley Directory this run created; keep one it found."""
    if made.created:
        safe_rmtree(made.path)


@dataclass(frozen=True)
class PreparedWorktree:
    """A prepared linked worktree and its Booley Directory."""

    main: Path
    worktree: Path
    git_dir: Path
    booley_dir: WorktreeBooleyDir

    @property
    def name(self) -> str:
        """The worktree's folder name."""
        return self.worktree.name

    def finish(self) -> None:
        """Record that every step succeeded: from here the worktree counts as prepared.

        Takes the mutation lock, so a rollback never has its marker erased midway; when the
        lock cannot be taken, the marker is removed anyway rather than failing a good prepare.
        """
        marker = self.git_dir / _UNFINISHED_MARKER
        try:
            with worktree_mutation_lock(self.main):
                marker.unlink(missing_ok=True)
        except OSError:
            marker.unlink(missing_ok=True)


def _prepare_locked(target: PrepareTarget) -> WorktreeBooleyDir:
    """Run the prepare steps that need the worktree mutation lock."""
    main_dir = target.main / BOOLEY_DIR_NAME
    (target.git_dir / _UNFINISHED_MARKER).touch()
    check_booley_dir(target)  # refuse before the worktree or its settings change
    mark_fusesoc_ignore(main_dir)
    configure_worktree_git(target.main, target.worktree, booley_dir=main_dir)
    copy_root_fusesoc_ignore(target.main, target.worktree)
    return give_booley_dir(target)


def prepare_worktree(path: Path) -> PreparedWorktree | None:
    """Prepare the linked worktree at *path* under the worktree mutation lock.

    It counts as prepared only after :meth:`PreparedWorktree.finish`. Returns ``None``
    outside a Booley Project.
    """
    target = prepare_target(path)
    if target is None:
        return None
    require_supported_layout(target.main)
    worktree_booley_dir(target.main)
    with worktree_mutation_lock(target.main):
        made = _prepare_locked(target)
    return PreparedWorktree(target.main, target.worktree, target.git_dir, booley_dir=made)


def is_prepared(worktree: Path, git_dir: Path) -> bool:
    """Whether the last ``booley worktree prepare`` in the linked *worktree* succeeded.

    *git_dir* is the worktree's own Git directory. Prepare sets ``core.worktree`` there,
    and Git leaves that key out when it copies the settings to a new worktree.

    Raises:
        WorktreePrepareError: Git cannot read the worktree's settings.
    """
    settings = git_dir / "config.worktree"
    result = run_git(worktree, "config", "--file", str(settings), "--get", "core.worktree")
    if result.returncode != 0 and (result.returncode != 1 or result.stderr):
        raise WorktreePrepareError(f"cannot read {settings}: {result.stderr.strip()}")
    return (
        result.returncode == 0
        and (worktree / BOOLEY_DIR_NAME).is_dir()
        and not (git_dir / _UNFINISHED_MARKER).exists()
    )


def rollback_prepared_worktree(prepared: PreparedWorktree) -> None:
    """Undo :func:`prepare_worktree` under the worktree mutation lock."""
    with worktree_mutation_lock(prepared.main):
        # Another run of this worktree may have finished while this one's hook ran.
        (prepared.git_dir / _UNFINISHED_MARKER).touch()
        remove_booley_dir(prepared.booley_dir)
