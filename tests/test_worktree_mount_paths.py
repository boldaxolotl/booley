"""Selected worktree storage and Git metadata capability checks."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from booley.core.booley_dir import reset_cache
from booley.runtime.worktrees import prepare_worktree
from tests.booley_checkouts_support import commit_all, init_repo, isolate_git
from tests.git_command_fake import answer_git_version
from tests.project_runtime_git_support import git

SUPPORTED = "git version 2.48.0\n"
_ABSOLUTE_POINTER = re.compile(r"^(/|[A-Za-z]:)")


def _host_git_supports_relative_paths() -> bool:
    match = re.match(r"git version (\d+)\.(\d+)", git(Path.cwd(), "--version"))
    return match is not None and tuple(map(int, match.groups())) >= (2, 48)


@pytest.fixture
def linked_versioned_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A linked worktree of a Project with a Versioned Booley Directory asking Git for relative worktree pointers."""
    isolate_git(tmp_path, monkeypatch)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    reset_cache()
    root = tmp_path / "project"
    init_repo(root)
    (root / "rtl.v").write_bytes(b"module m; endmodule\n")
    commit_all(root)
    booley_dir = root / ".booley"
    init_repo(booley_dir)
    (booley_dir / "booley.toml").write_bytes(b"")
    commit_all(booley_dir)
    git(booley_dir, "config", "worktree.useRelativePaths", "true")
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-q", "-b", "linked", str(linked), "HEAD")
    return linked


@pytest.mark.parametrize(
    ("reply", "relative"),
    [
        (SUPPORTED, True),
        ("git version 2.47.9\n", False),
        ("git version unknown\n", False),
        (OSError("Git unavailable"), False),
    ],
    ids=["supported", "unsupported", "unparsable", "unavailable"],
)
def test_relative_metadata_needs_git_2_48(
    linked_versioned_worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
    reply: str | OSError,
    relative: bool,
) -> None:
    commands = answer_git_version(monkeypatch, reply)

    prepared = prepare_worktree(linked_versioned_worktree)

    assert prepared is not None and prepared.booley_dir.created
    add_commands = [cmd for cmd in commands if "worktree" in cmd and "add" in cmd]
    assert len(add_commands) == 1
    cmd = add_commands[0]
    has_override = any(
        cmd[index : index + 2] == ["-c", "worktree.useRelativePaths=false"]
        for index in range(len(cmd) - 1)
    )
    assert has_override is (not relative)
    if _host_git_supports_relative_paths():
        gitdir = (
            (linked_versioned_worktree / ".booley" / ".git")
            .read_text(encoding="utf-8")
            .strip()
            .removeprefix("gitdir: ")
        )
        assert bool(_ABSOLUTE_POINTER.match(gitdir)) is (not relative)
