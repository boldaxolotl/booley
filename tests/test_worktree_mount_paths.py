"""Selected worktree storage and Git metadata capability checks."""

from pathlib import Path

import pytest

from booley.runtime.booley_dir import reset_cache
from booley.runtime.worktree_paths import worktree_creation_config
from tests.git_command_fake import answer_git_version

ABSOLUTE = ("-c", "worktree.useRelativePaths=false")
SUPPORTED = "git version 2.48.0\n"


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Project Root whose selected Booley Directory is its own ``.booley``."""
    root = tmp_path / "project"
    (root / ".booley").mkdir(parents=True)
    monkeypatch.setenv("BOOLEY_DIR", str(root / ".booley"))
    # Another test in this worker may have cached a different Booley Directory.
    reset_cache()
    return root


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
    root: Path, monkeypatch: pytest.MonkeyPatch, reply: str | OSError, relative: bool
) -> None:
    answer_git_version(monkeypatch, reply)

    assert worktree_creation_config(root) == (() if relative else ABSOLUTE)


def test_linked_root_or_external_state_keeps_absolute_metadata(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer_git_version(monkeypatch, SUPPORTED)
    (root / ".git").write_text("gitdir: /linked/owner\n")
    assert worktree_creation_config(root) == ABSOLUTE

    (root / ".git").unlink()
    (root / ".booley").rmdir()
    external = tmp_path / "external"
    external.mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(external))
    reset_cache()
    assert worktree_creation_config(root) == ABSOLUTE
