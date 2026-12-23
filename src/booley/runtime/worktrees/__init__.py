"""Worktree discovery, preparation, snapshots, and evidence."""

from __future__ import annotations

from booley.runtime.worktrees._errors import WorktreeError
from booley.runtime.worktrees._evidence import untracked_common_paths
from booley.runtime.worktrees._listing import (
    WorktreeEntry,
    list_worktrees,
    parse_worktree_porcelain,
)
from booley.runtime.worktrees._paths import worktree_state_dir
from booley.runtime.worktrees._prepare import (
    PreparedWorktree,
    WorktreeBooleyDir,
    is_prepared,
    prepare_worktree,
    rollback_prepared_worktree,
)
from booley.runtime.worktrees._primary_checkout import primary_checkout
from booley.runtime.worktrees._prune_policy import (
    WORKTREE_PRUNE_KEY,
    WORKTREE_PRUNE_VALUE,
    read_worktree_prune_expire,
    worktree_policy_repositories,
)
from booley.runtime.worktrees._setup import copy_root_fusesoc_ignore
from booley.runtime.worktrees._snapshot import (
    SnapshotError,
    copy_snapshot,
    skipped_line,
    unclassified_paths,
)

__all__ = [
    "WORKTREE_PRUNE_KEY",
    "WORKTREE_PRUNE_VALUE",
    "PreparedWorktree",
    "SnapshotError",
    "WorktreeBooleyDir",
    "WorktreeEntry",
    "WorktreeError",
    "copy_root_fusesoc_ignore",
    "copy_snapshot",
    "is_prepared",
    "list_worktrees",
    "parse_worktree_porcelain",
    "prepare_worktree",
    "primary_checkout",
    "read_worktree_prune_expire",
    "rollback_prepared_worktree",
    "skipped_line",
    "unclassified_paths",
    "untracked_common_paths",
    "worktree_policy_repositories",
    "worktree_state_dir",
]
