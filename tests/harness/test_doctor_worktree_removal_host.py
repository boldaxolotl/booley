"""The POSIX-only `chmod` step before a worktree removal, which branches on the host OS."""

from __future__ import annotations

import os

import pytest

from booley.core.host_shell import quote_arg
from booley.harness import layout_preconditions
from booley.runtime.worktrees import WorktreeEntry


@pytest.mark.parametrize("host", ["posix", "nt"])
def test_only_posix_makes_a_present_worktree_writable_before_removal(tmp_path, monkeypatch, host):
    """A present worktree's removal step is preceded by `chmod` on POSIX; a gone one never is."""
    booley_dir = tmp_path / ".booley"
    kept, gone = booley_dir / "worktrees" / "kept", booley_dir / "worktrees" / "gone"
    kept.mkdir(parents=True)
    monkeypatch.setattr(os, "name", host)
    kept_step, gone_step = layout_preconditions.worktree_steps(
        [WorktreeEntry(kept), WorktreeEntry(gone)], booley_dir, moved=False
    )
    assert (f"`chmod -R u+w {quote_arg(str(kept))}`" in kept_step) == (host == "posix")
    assert "chmod" not in gone_step
