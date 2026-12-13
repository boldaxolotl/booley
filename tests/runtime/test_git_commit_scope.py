"""``commit_scope`` in a real linked worktree: stale-lock recovery and unchecked messages."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.git_support import git, no_live_git_processes, repository

from booley.runtime.git import commit_scope


def _worktree(tmp_path: Path) -> Path:
    """A linked worktree that still holds a retired ``[stealth]`` table, with one new file."""
    repo = repository(tmp_path / "repo")
    # commit_scope runs plain git, so the identity must live in the repository config (CI has none).
    git(repo, "config", "user.name", "Goal Test")
    git(repo, "config", "user.email", "goal@test.invalid")
    (repo / "init.txt").write_bytes(b"init\n")
    git(repo, "add", "init.txt")
    git(repo, "commit", "-q", "-m", "init")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", str(wt))
    (wt / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (wt / ".booley" / "config" / "booley.toml").write_bytes(
        b'[stealth]\nenabled = true\nmax_body_lines = 0\nbanned_words = ["quokka"]\n'
    )
    (wt / "rtl.sv").write_bytes(b"module rtl; endmodule\n")
    return wt


def test_commit_scope_removes_a_stale_index_lock_and_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_live_git_processes(monkeypatch)
    wt = _worktree(tmp_path)
    lock = Path(git(wt, "rev-parse", "--absolute-git-dir")) / "index.lock"
    lock.write_bytes(b"")

    commit_scope(wt, ["rtl.sv"], "feat(rtl): recover stale lock\n\nA body line is allowed.")

    assert not lock.exists()
    assert git(wt, "log", "-1", "--format=%B").startswith("feat(rtl): recover stale lock")


def test_commit_scope_commits_a_message_the_retired_stealth_policy_banned(tmp_path: Path) -> None:
    wt = _worktree(tmp_path)
    head = git(wt, "rev-parse", "HEAD")
    message = "feat: add the quokka\n\nbody line"

    commit_scope(wt, ["rtl.sv"], message)

    assert git(wt, "rev-parse", "HEAD") != head
    assert git(wt, "log", "-1", "--format=%B").strip() == message
