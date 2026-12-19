"""Shared base exception for worktree-management failures."""

from __future__ import annotations


class WorktreeError(RuntimeError):
    """A worktree-management operation failed; the message names the cause."""
