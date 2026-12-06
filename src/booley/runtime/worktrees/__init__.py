"""Worktree discovery, preparation, pairing, snapshots, evidence, and mount repair."""

from __future__ import annotations

from booley.runtime.worktrees._errors import WorktreeError
from booley.runtime.worktrees._evidence import untracked_common_paths
from booley.runtime.worktrees._listing import (
    WorktreeEntry,
    list_worktrees,
    parse_worktree_porcelain,
)
from booley.runtime.worktrees._mount_repair import (
    MountRepair,
    RegistrationProblem,
    repair_mount_registrations,
)
from booley.runtime.worktrees._pairing import PairedCheckoutLeftovers, inspect_paired_leftovers
from booley.runtime.worktrees._paths import worktree_state_dir
from booley.runtime.worktrees._prepare import (
    PreparedWorktree,
    WorktreeBooleyDir,
    prepare_worktree,
    rollback_prepared_worktree,
)
from booley.runtime.worktrees._primary_checkout import primary_checkout
from booley.runtime.worktrees._setup import copy_root_fusesoc_ignore
from booley.runtime.worktrees._snapshot import (
    SnapshotError,
    copy_snapshot,
    skipped_line,
    unclassified_paths,
)

__all__ = [
    "MountRepair",
    "PairedCheckoutLeftovers",
    "PreparedWorktree",
    "RegistrationProblem",
    "SnapshotError",
    "WorktreeBooleyDir",
    "WorktreeEntry",
    "WorktreeError",
    "copy_root_fusesoc_ignore",
    "copy_snapshot",
    "inspect_paired_leftovers",
    "list_worktrees",
    "parse_worktree_porcelain",
    "prepare_worktree",
    "primary_checkout",
    "repair_mount_registrations",
    "rollback_prepared_worktree",
    "skipped_line",
    "unclassified_paths",
    "untracked_common_paths",
    "worktree_state_dir",
]
