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
from booley.runtime.mount_history import MountHistoryError
from booley.runtime.project_repositories import (
    GitDirectoryInspectionError,
    git_directories,
    run_git,
)
from booley.runtime.worktrees._errors import WorktreeError
from booley.runtime.worktrees._mount_repair import repair_mount_registrations
from booley.runtime.worktrees._pairing import (
    pair_project_worktree,
    project_pairing_source,
    prune_missing_checkouts,
    rollback_project_pairing,
)
from booley.runtime.worktrees._paths import worktree_booley_dir
from booley.runtime.worktrees._setup import (
    configure_worktree_git,
    copy_root_fusesoc_ignore,
    mark_fusesoc_ignore,
)
from booley.runtime.worktrees._snapshot import copy_snapshot


class WorktreePrepareError(WorktreeError):
    """A worktree cannot be prepared; the message names the cause."""


class WorktreeMountRepairError(WorktreeError):
    """A worktree registration naming a former mount point cannot be repaired."""


@dataclass(frozen=True)
class PrepareTarget:
    """A linked worktree and the main checkout of the Project it belongs to."""

    main: Path
    worktree: Path

    @property
    def name(self) -> str:
        """The worktree's folder name, which names its Paired Checkout branch."""
        return self.worktree.name


@dataclass(frozen=True)
class WorktreeBooleyDir:
    """The worktree's own Booley Directory and what this run did to get it."""

    kind: Literal["tracked", "paired", "snapshot"]
    path: Path
    created: bool
    left_out: tuple[str, ...] = ()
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
    return PrepareTarget(main, worktree)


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


def check_booley_dir(target: PrepareTarget, source: Path | None) -> Path:
    """Refuse a Booley Directory that prepare must not touch; return where the worktree's own goes.

    Raises:
        WorktreePrepareError: the directory links out of the worktree, or an
            existing one is not a Paired Checkout of a Versioned Project.
    """
    nested = target.worktree / BOOLEY_DIR_NAME
    if nested.is_symlink() or not nested.resolve().is_relative_to(target.worktree.resolve()):
        raise WorktreePrepareError(
            f"{nested} is a link out of the worktree; it would share another checkout's configuration"
        )
    if (
        source is not None
        and nested.exists()
        and not (nested / ".git").is_file()
        and not _tracked(target, nested)
    ):
        raise WorktreePrepareError(
            f"{nested} exists but is not a Paired Checkout; move it away and run prepare again"
        )
    return nested


def _tracked(target: PrepareTarget, nested: Path) -> bool:
    relative = nested.relative_to(target.worktree).as_posix()
    return bool(run_git(target.worktree, "ls-files", "-z", "--", relative).stdout)


def give_booley_dir(target: PrepareTarget, source: Path | None) -> WorktreeBooleyDir:
    """Give *target.worktree* its Booley Directory unless it already has one.

    *source* is the main Versioned Booley Directory (``None`` when it is not
    versioned). Git-tracked contents stay as they are; a Versioned directory
    becomes a Paired Checkout; any other becomes a Snapshot, published
    atomically so an existing directory is always complete.

    Raises:
        WorktreePrepareError: :func:`check_booley_dir` refuses the directory.
    """
    nested = check_booley_dir(target, source)
    if _tracked(target, nested):
        return WorktreeBooleyDir("tracked", nested, created=False)
    if source is None:
        return _give_snapshot(target, nested)
    if (nested / ".git").is_file():
        return WorktreeBooleyDir("paired", nested, created=False)
    pairing = pair_project_worktree(target.main, target.worktree, target.name, source=source)
    assert pairing is not None, "a Versioned Booley Directory pairs"
    return WorktreeBooleyDir("paired", nested, created=True, left_out=pairing.left_out)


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


def remove_booley_dir(target: PrepareTarget, made: WorktreeBooleyDir, source: Path | None) -> None:
    """Remove the Booley Directory this run created; keep one it found."""
    if not made.created:
        return
    if source is not None:
        rollback_project_pairing(source, target.worktree, target.name)
    else:
        safe_rmtree(made.path)


@dataclass(frozen=True)
class PreparedWorktree:
    """A prepared linked worktree, its Booley Directory, and its pairing source."""

    main: Path
    worktree: Path
    booley_dir: WorktreeBooleyDir
    source: Path | None

    @property
    def name(self) -> str:
        """The worktree's folder name."""
        return self.worktree.name


def _repair_mount_registrations(project_root: Path) -> None:
    """Repair registrations naming a former mount before a prune can delete them."""
    try:
        result = repair_mount_registrations(project_root)
    except MountHistoryError as exc:
        raise WorktreeMountRepairError(
            f"cannot check worktree registrations after a Sandbox mount point change: {exc}"
        ) from exc
    if result.problems:
        raise WorktreeMountRepairError(
            "worktree registrations name a former Sandbox mount point and cannot be repaired; "
            "nothing was created:\n" + "\n".join(p.message() for p in result.problems)
        )


def _prepare_locked(target: PrepareTarget) -> tuple[WorktreeBooleyDir, Path | None]:
    """Run the prepare steps that need the worktree mutation lock."""
    main_dir = target.main / BOOLEY_DIR_NAME
    _repair_mount_registrations(target.main)
    source = project_pairing_source(target.main)
    check_booley_dir(target, source)  # refuse before anything is written
    if source is not None:
        prune_missing_checkouts(source)
    mark_fusesoc_ignore(main_dir, paired=source is not None)
    configure_worktree_git(target.main, target.worktree, booley_dir=main_dir)
    copy_root_fusesoc_ignore(target.main, target.worktree)
    return give_booley_dir(target, source), source


def prepare_worktree(path: Path) -> PreparedWorktree | None:
    """Prepare the linked worktree at *path* under the worktree mutation lock.

    Returns ``None`` outside a Booley Project.
    """
    target = prepare_target(path)
    if target is None:
        return None
    require_supported_layout(target.main)
    worktree_booley_dir(target.main)
    with worktree_mutation_lock(target.main):
        made, source = _prepare_locked(target)
    return PreparedWorktree(
        main=target.main, worktree=target.worktree, booley_dir=made, source=source
    )


def rollback_prepared_worktree(prepared: PreparedWorktree) -> None:
    """Undo :func:`prepare_worktree` under the worktree mutation lock."""
    target = PrepareTarget(prepared.main, prepared.worktree)
    with worktree_mutation_lock(prepared.main):
        remove_booley_dir(target, prepared.booley_dir, prepared.source)
