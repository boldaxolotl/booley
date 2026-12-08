"""The shared ``git worktree list --porcelain`` parser reports Git's records verbatim."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from tests.subprocess_budget import run_bounded_child

from booley.runtime.worktrees import WorktreeEntry, list_worktrees, parse_worktree_porcelain

SHA = "f4350f4c37961587b52be96f4d1f8a0c131b3ef2"


def _git(root: Path, *args: str) -> str:
    return run_bounded_child(["git", "-C", str(root), *args], check=True).stdout


@pytest.fixture
def primary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A committed primary checkout whose name holds a space and, on POSIX, non-ASCII text.

    Git on Windows prints such a path in the console code page, which the
    text-mode runners cannot round-trip; that is inherited behaviour, so the
    Windows fixture stays ASCII.
    """
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = tmp_path / ("pri mary" if os.name == "nt" else "pri mary-é")
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Fixture")
    _git(root, "config", "user.email", "fixture@example.test")
    _git(root, "commit", "-q", "--allow-empty", "-m", "initial")
    return root


def _by_path(entries: tuple[WorktreeEntry, ...]) -> dict[Path, WorktreeEntry]:
    return {entry.path.resolve(): entry for entry in entries}


def test_real_listing_reports_primary_linked_detached_locked_and_prunable(primary: Path):
    tmp = primary.parent
    head = _git(primary, "rev-parse", "HEAD").strip()
    _git(primary, "worktree", "add", "-q", "-b", "feature", str(tmp / "linked tree"))
    _git(primary, "worktree", "add", "-q", "--detach", str(tmp / "detached"))
    _git(
        primary,
        "worktree",
        "add",
        "-q",
        "--lock",
        "--reason",
        "on usb",
        "-b",
        "lk",
        str(tmp / "lk"),
    )
    _git(primary, "worktree", "add", "-q", "-b", "plain-lock", str(tmp / "lk2"))
    _git(primary, "worktree", "lock", str(tmp / "lk2"))  # no reason given
    _git(primary, "worktree", "add", "-q", "-b", "gone", str(tmp / "gone"))
    shutil.rmtree(tmp / "gone")

    entries = list_worktrees(primary)

    assert entries[0].path.resolve() == primary.resolve()
    assert entries[0].branch == "refs/heads/main"
    found = _by_path(entries)
    assert len(found) == 6
    linked = found[(tmp / "linked tree").resolve()]
    assert linked.path.name == "linked tree"
    assert (linked.head, linked.branch, linked.detached) == (head, "refs/heads/feature", False)
    assert (linked.locked, linked.prunable) == (None, None)
    detached = found[(tmp / "detached").resolve()]
    assert (detached.head, detached.branch, detached.detached) == (head, None, True)
    assert found[(tmp / "lk").resolve()].locked == "on usb"
    assert found[(tmp / "lk2").resolve()].locked == ""
    gone = found[(tmp / "gone").resolve()]
    assert gone.prunable  # Git explains why the registration is prunable
    assert gone.locked is None
    assert all(not entry.bare for entry in entries)


def test_real_listing_reports_bare_primary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    bare = tmp_path / "bare.git"
    bare.mkdir()
    _git(bare, "init", "-q", "--bare")

    (entry,) = list_worktrees(bare)

    assert entry.path.resolve() == bare.resolve()
    assert entry.bare is True
    assert (entry.head, entry.branch, entry.detached) == (None, None, False)


@pytest.mark.skipif(
    shutil.which("git") is None or Path("/").anchor != "/", reason="POSIX-only path"
)
def test_real_listing_prints_quote_and_backslash_in_path_raw(primary: Path):
    linked = primary.parent / 'quo"te\\back'
    _git(primary, "worktree", "add", "-q", "--detach", str(linked))

    paths = [
        entry.path
        for entry in parse_worktree_porcelain(_git(primary, "worktree", "list", "--porcelain"))
    ]

    assert linked.resolve() in [path.resolve() for path in paths]


@pytest.mark.parametrize(
    ("git_on_path", "error"),
    [(True, subprocess.CalledProcessError), (False, FileNotFoundError)],
    ids=["not-a-repository", "no-git"],
)
def test_list_worktrees_propagates_git_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_on_path: bool, error: type[Exception]
):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    if not git_on_path:
        monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(error):
        list_worktrees(tmp_path)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("", (), id="empty"),
        pytest.param("\n\n", (), id="blank-lines"),
        pytest.param(
            f"worktree /a\r\nHEAD {SHA}\r\nbranch refs/heads/main\r\n\r\nworktree /b\r\nbare",
            (
                WorktreeEntry(Path("/a"), head=SHA, branch="refs/heads/main"),
                WorktreeEntry(Path("/b"), bare=True),
            ),
            id="crlf-without-final-blank-line",
        ),
        # The parser never unquotes: quoted-looking text is synthetic, not Git output.
        pytest.param(
            "worktree /x/trailing  \n\n"
            "worktree /x/ré po\n\n"
            'worktree "/x/quo\\"ted\\n"\nlocked "reason\\nwith newline"\n',
            (
                WorktreeEntry(Path("/x/trailing  ")),
                WorktreeEntry(Path("/x/ré po")),
                WorktreeEntry(Path('"/x/quo\\"ted\\n"'), locked='"reason\\nwith newline"'),
            ),
            id="verbatim-text",
        ),
        pytest.param(
            "branch refs/heads/orphan\n"  # attribute before any record: ignored
            "worktree /a\nbranch refs/heads/one\nfuture-attribute x\n"
            "worktree /b\n"  # a new record without a separating blank line
            "branch refs/heads/two\nbranch refs/heads/three\n\n"  # repeated: last wins
            "branch refs/heads/after-blank\n"  # attribute outside a record: ignored
            "prunable\n",
            (
                WorktreeEntry(Path("/a"), branch="refs/heads/one"),
                WorktreeEntry(Path("/b"), branch="refs/heads/three"),
            ),
            id="record-boundaries-and-stray-lines",
        ),
        pytest.param(
            "worktree /a\nHEAD\nbranch\ndetached now\nbare repo\nprunable\n",
            (WorktreeEntry(Path("/a"), prunable=""),),
            id="bare-keywords-need-exact-lines",
        ),
    ],
)
def test_porcelain_parsing(text: str, expected: tuple[WorktreeEntry, ...]):
    assert parse_worktree_porcelain(text) == expected
