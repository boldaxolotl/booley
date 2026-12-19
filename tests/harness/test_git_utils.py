"""Tests for ``booley.runtime.git`` against real Git repositories and worktrees."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.runtime.git import (
    BOOLEY_EXCLUDE_HEADER,
    add_git_excludes,
    find_git_common_dir,
    git_exclude_entries,
    git_excludes_pending,
    is_linked_worktree,
    remove_git_excludes,
)
from tests.conftest import symlink_or_skip
from tests.git_support import hostile
from tests.subprocess_budget import run_bounded_child


def _init_repo(path: Path) -> Path:
    """Create a bare-minimum git repo with one commit. Returns its repository root."""
    run_bounded_child(["git", "init", str(path)], check=True)
    run_bounded_child(
        ["git", "-C", str(path), "config", "user.email", "test@test.com"], check=True
    )
    run_bounded_child(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    # Initial commit so HEAD exists
    (path / "init.txt").write_text("init", encoding="utf-8")
    run_bounded_child(["git", "-C", str(path), "add", "init.txt"], check=True)
    # A detached maintenance process would race later byte-for-byte repository snapshots.
    run_bounded_child(
        [
            "git",
            "-c",
            "maintenance.auto=false",
            "-c",
            "gc.auto=0",
            "-C",
            str(path),
            "commit",
            "-m",
            "init",
        ],
        check=True,
    )
    return path


def _make_worktree(repo: Path, wt_path: Path, branch: str = "test-branch") -> Path:
    """Create a linked worktree (has .git file, not .git directory)."""
    run_bounded_child(
        ["git", "-C", str(repo), "worktree", "add", str(wt_path), "-b", branch], check=True
    )
    return wt_path


@pytest.fixture
def wt(tmp_path: Path) -> Path:
    """A linked worktree, at ``tmp_path / "wt"``, of a one-commit repository at ``tmp_path``."""
    return _make_worktree(_init_repo(tmp_path), tmp_path / "wt")


def _snapshot(path: Path) -> dict[str, bytes]:
    return {str(p.relative_to(path)): p.read_bytes() for p in path.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    ("where", "linked"),
    [("wt", True), (".", False), ("wt/rtl", False), ("plain", False)],
    ids=["linked-root", "main-checkout", "linked-subdirectory", "plain-directory"],
)
def test_is_linked_worktree(wt: Path, where: str, linked: bool) -> None:
    (wt / "rtl").mkdir()
    (wt.parent / "plain").mkdir()
    assert is_linked_worktree(wt.parent / where) is linked


# ===========================================================================
# Git excludes (ADR 0018 WS0)
# ===========================================================================


def _is_ignored(wt: Path, rel: str) -> bool:
    """True if git treats *rel* under *wt* as ignored/excluded."""
    result = run_bounded_child(["git", "-C", str(wt), "check-ignore", "-q", rel], check=False)
    return result.returncode == 0


class TestAddGitExcludes:
    def test_pending_inspection_is_read_only_and_tracks_reconciliation(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        exclude = repo / ".git" / "info" / "exclude"
        before = exclude.read_bytes()

        assert git_excludes_pending(repo, [".devcontainer", ".booley"])
        assert exclude.read_bytes() == before

        add_git_excludes(repo, [".devcontainer", ".booley"])
        current = exclude.read_bytes()
        assert not git_excludes_pending(repo, [".devcontainer", ".booley"])
        assert exclude.read_bytes() == current

    def test_add_git_excludes_refuses_symlinked_exclude(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        exclude = repo / ".git" / "info" / "exclude"
        destination = tmp_path / "outside-exclude"
        destination.write_bytes(b"# elsewhere\n")
        exclude.unlink()
        symlink_or_skip(exclude, destination)
        planted_target = exclude.readlink()

        assert add_git_excludes(repo, [".booley"]) is False

        assert destination.read_bytes() == b"# elsewhere\n"
        assert exclude.readlink() == planted_target
        assert git_excludes_pending(repo, [".booley"])

    def test_main_worktree_excludes_once_and_is_honored(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")

        assert add_git_excludes(repo, [".devcontainer", ".booley"]) is True
        assert add_git_excludes(repo, [".devcontainer"]) is False

        body = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        assert BOOLEY_EXCLUDE_HEADER in body
        assert body.count("/.devcontainer") == 1 and "/.booley" in body
        # The entries must actually be honored by git.
        assert _is_ignored(repo, ".devcontainer/devcontainer.json")
        assert _is_ignored(repo, ".booley/config/booley.toml")

    def test_later_entries_reuse_one_generated_block(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")

        add_git_excludes(repo, [".devcontainer", ".booley", ".claude"])
        add_git_excludes(repo, [".booley-projected-*.core"])

        body = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        assert body.count(BOOLEY_EXCLUDE_HEADER) == 1
        block = body.split(BOOLEY_EXCLUDE_HEADER, 1)[1].strip().splitlines()
        assert block == ["/.devcontainer", "/.booley", "/.claude", "/.booley-projected-*.core"]

    def test_repairs_duplicate_generated_headers(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        exclude = repo / ".git" / "info" / "exclude"
        exclude.write_text(
            f"{BOOLEY_EXCLUDE_HEADER}\n/.devcontainer\n\n"
            f"{BOOLEY_EXCLUDE_HEADER}\n/.booley-projected-*.core\n",
            encoding="utf-8",
        )

        assert add_git_excludes(repo, [".devcontainer"]) is True
        assert exclude.read_text(encoding="utf-8").count(BOOLEY_EXCLUDE_HEADER) == 1

    def test_linked_worktree_writes_to_common_dir_and_is_honored(self, wt: Path):
        """The crux: a linked worktree honors the COMMON-dir info/exclude only.

        Git treats ``info/`` as a shared path, so the per-worktree
        ``.git/worktrees/<id>/info/exclude`` is ignored. add_git_excludes must
        target ``$GIT_COMMON_DIR/info/exclude`` for the exclude to take effect.
        """
        assert add_git_excludes(wt, [".devcontainer"]) is True

        common_exclude = wt.parent / ".git" / "info" / "exclude"
        assert "/.devcontainer" in common_exclude.read_text(encoding="utf-8")
        assert _is_ignored(wt, ".devcontainer/devcontainer.json")


def test_git_helpers_keep_the_intended_linked_worktree_under_foreign_selectors(
    tmp_path, monkeypatch
):
    """Inherited GIT_DIR-style variables never redirect a helper to another repository."""
    main = _init_repo(tmp_path / "main")
    linked = _make_worktree(main, tmp_path / "linked")
    foreign = _init_repo(tmp_path / "foreign")
    before = _snapshot(foreign)
    for key, value in hostile(foreign).items():
        monkeypatch.setenv(key, value)

    assert find_git_common_dir(linked) == (main / ".git").resolve()
    assert add_git_excludes(linked, [".booley"]) is True
    assert "/.booley" in (main / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert _snapshot(foreign) == before


def test_remove_git_excludes_keeps_other_entries(tmp_path):
    """Only the named lines go; the header and sibling entries stay."""
    repo = _init_repo(tmp_path / "repo")
    add_git_excludes(repo, [".devcontainer", ".booley", ".claude"])
    exclude = repo / ".git" / "info" / "exclude"

    assert git_exclude_entries(repo, [".booley", ".missing"]) == ("/.booley",)
    remove_git_excludes(repo, ["/.booley"])

    body = exclude.read_text(encoding="utf-8")
    assert BOOLEY_EXCLUDE_HEADER in body
    assert "/.booley" not in body.splitlines()
    assert {"/.devcontainer", "/.claude"} <= set(body.splitlines())
    assert git_exclude_entries(repo, [".booley"]) == ()
    before = exclude.read_bytes()
    remove_git_excludes(repo, ["/.booley"])  # nothing left to remove: no rewrite
    assert exclude.read_bytes() == before


def test_git_exclude_helpers_without_git_or_exclude_file(tmp_path):
    """Outside a repository, or with no exclude file, every helper is a no-op."""
    plain = tmp_path / "plain"
    plain.mkdir()
    assert add_git_excludes(plain, [".booley"]) is False
    assert git_exclude_entries(plain, [".booley"]) == ()
    remove_git_excludes(plain, ["/.booley"])

    repo = _init_repo(tmp_path / "repo")
    exclude = repo / ".git" / "info" / "exclude"
    exclude.unlink()
    assert git_exclude_entries(repo, [".booley"]) == ()
    remove_git_excludes(repo, ["/.booley"])
    assert not exclude.exists()


def test_remove_git_excludes_refuses_symlinked_exclude(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    add_git_excludes(repo, [".booley"])
    exclude = repo / ".git" / "info" / "exclude"
    destination = tmp_path / "outside-exclude"
    destination.write_bytes(exclude.read_bytes())
    exclude.unlink()
    symlink_or_skip(exclude, destination)
    before = destination.read_bytes()

    with pytest.raises(OSError, match="symlink"):
        remove_git_excludes(repo, ["/.booley"])

    assert destination.read_bytes() == before


def test_git_exclude_entries_ignores_an_undecodable_exclude_file(tmp_path):
    """A non-UTF-8 info/exclude holds no removable footprint: no crash, no entries."""
    repo = _init_repo(tmp_path / "repo")
    (repo / ".git" / "info" / "exclude").write_bytes(b"/.booley\n\xff\xfe\n")
    assert git_exclude_entries(repo, [".booley"]) == ()
