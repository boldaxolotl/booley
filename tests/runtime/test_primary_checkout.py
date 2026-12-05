"""Tests for locating the primary checkout of a Git repository."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.booley_checkouts_support import commit_all, init_repo
from tests.project_runtime_git_support import git

from booley.core.booley_layout import BooleyLayoutError
from booley.runtime.primary_checkout import primary_checkout


def test_primary_checkout_resolves_main_and_linked_worktree(tmp_path: Path) -> None:
    main = tmp_path / "main"
    init_repo(main)
    (main / "README.md").write_bytes(b"hello\n")
    commit_all(main)
    linked = tmp_path / "linked"
    git(main, "worktree", "add", "-q", "--detach", str(linked))

    assert primary_checkout(main) == main.resolve()
    assert primary_checkout(linked) == main.resolve()


def test_primary_checkout_separate_git_dir_with_and_without_core_worktree(tmp_path: Path) -> None:
    root, metadata = tmp_path / "rtl", tmp_path / "metadata"
    root.mkdir()
    git(root, "init", "-q", "-b", "main", "--separate-git-dir", str(metadata))
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    git(root, "commit", "--allow-empty", "-qm", "base")
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-q", "--detach", str(linked))

    # Primary checkout shares admin/common dir; linked checkout without core.worktree raises.
    assert primary_checkout(root) == root.resolve()
    with pytest.raises(BooleyLayoutError, match="its Git metadata is at"):
        primary_checkout(linked)

    # Setting core.worktree on the separate git dir lets primary_checkout locate the owner.
    git(metadata, "config", "core.worktree", str(root))
    assert primary_checkout(linked) == root.resolve()


def test_primary_checkout_refuses_non_git_directory(tmp_path: Path) -> None:
    with pytest.raises(BooleyLayoutError, match="git rev-parse"):
        primary_checkout(tmp_path)
