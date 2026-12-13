"""Git checkout fixtures: a main Project, its Snapshot worktree and its Paired Checkout."""

from __future__ import annotations

from pathlib import Path

import pytest


def isolate_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep fixture repositories independent of the developer's Git configuration."""
    empty = tmp_path / "empty-git-config"
    empty.touch()
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.delenv("BOOLEY_DIR", raising=False)


def init_repo(root: Path) -> None:
    from tests.project_runtime_git_support import git

    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")


def commit_all(root: Path) -> None:
    from tests.project_runtime_git_support import git

    git(root, "add", "-A")
    git(root, "commit", "-qm", "fixture")


def main_project(tmp_path: Path, *, relative: str = ".booley", toml: str = "") -> Path:
    """A committed Git checkout whose Main Booley Directory is ``<root>/<relative>``."""
    main = tmp_path / "main"
    init_repo(main)
    (main / relative / "config").mkdir(parents=True)
    (main / relative / "config" / "booley.toml").write_text("", encoding="utf-8")
    (main / "fixture.txt").write_text("fixture\n", encoding="utf-8")
    if toml:
        (main / "booley.toml").write_text(toml, encoding="utf-8")
    if relative == ".booley":
        (main / ".gitignore").write_text(".booley/\n", encoding="utf-8")
    commit_all(main)
    return main


def snapshot(main: Path, *, relative: str = ".booley", name: str = "s1") -> Path:
    """A linked worktree carrying a copy (Snapshot) of the Booley Directory."""
    import shutil

    from booley.core.booley_dir_parts import WORKTREES
    from tests.project_runtime_git_support import git

    source = main / relative
    worktree = WORKTREES.under(source) / name
    git(main, "worktree", "add", "-q", "--detach", str(worktree))
    # The Snapshot never copies the folder holding the worktrees (Common Booley State).
    top = WORKTREES.under(Path()).parts[0]
    shutil.copytree(
        source,
        worktree / relative,
        ignore=lambda directory, _names: [top] if Path(directory) == source else [],
        dirs_exist_ok=True,
    )
    return worktree


def paired_checkout(main: Path, location: Path | None = None) -> Path:
    """A linked worktree whose ``.booley`` is a worktree of the Versioned Booley Directory.

    *location* defaults to a sibling of *main*; pass ``main/.booley/common/worktrees/<name>``
    to register it like an Interactive Worktree.
    """
    from tests.project_runtime_git_support import git

    versioned = main / ".booley"
    init_repo(versioned)
    (versioned / ".gitignore").write_text("worktrees/\n", encoding="utf-8")
    commit_all(versioned)
    worktree = location or main.parent / "paired"
    git(main, "worktree", "add", "-q", "--detach", str(worktree))
    git(versioned, "worktree", "add", "-q", "--detach", str(worktree / ".booley"))
    return worktree


LAYOUTS = ("snapshot", "paired")
RUNTIMES = ("host", "sandbox")


def linked_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, layout: str, runtime: str
) -> tuple[Path, Path]:
    """Return ``(main, worktree)``: a linked worktree registered in main's ``worktrees/``.

    Main and the worktree carry *different* ``devcontainer.json`` bytes, as real
    per-folder seeding produces. ``runtime="host"`` selects each checkout's own
    Booley Directory by walk-up; ``"sandbox"`` selects main's through
    ``BOOLEY_DIR``, as the Sandbox does.
    """

    isolate_git(tmp_path, monkeypatch)
    main = main_project(tmp_path)
    if layout == "snapshot":
        worktree = snapshot(main)
    else:
        worktree = paired_checkout(main, main / ".booley" / "common" / "worktrees" / "p1")
    for root in (main, worktree):
        devcontainer = root / ".devcontainer" / "devcontainer.json"
        devcontainer.parent.mkdir(parents=True, exist_ok=True)
        devcontainer.write_text(f'{{"name": "{root.name}"}}\n', encoding="utf-8")
    if runtime == "sandbox":
        monkeypatch.setenv("BOOLEY_DIR", str(main / ".booley"))
    return main, worktree


def enter_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Work from a linked Snapshot worktree on the host: ``(Main Booley Directory, worktree)``.

    No ``BOOLEY_DIR`` is set and the CWD is the worktree, so the selected directory is
    the worktree's own and only Common Booley State reaches main.
    """

    isolate_git(tmp_path, monkeypatch)
    main = main_project(tmp_path)
    worktree = snapshot(main)
    monkeypatch.chdir(worktree)
    return main / ".booley", worktree


def committed_linked_worktree(
    root: Path, location: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> Path:
    """Commit *root* as a Git checkout and add a detached linked worktree at *location*.

    *path* is the search path with Git, for tests whose Docker fake replaced it.
    """
    from tests.project_runtime_git_support import git

    with monkeypatch.context() as patch:
        patch.setenv("PATH", path)
        init_repo(root)
        (root / "fixture.txt").write_bytes(b"fixture\n")
        commit_all(root)
        git(root, "worktree", "add", "-q", "--detach", str(location))
    return location


def assert_booley_dir_classified(booley_dir: Path, *, checkout_only: bool = False) -> None:
    """Assert the classification table covers every entry of *booley_dir*.

    Build Booley State lies only below ``build/``, which holds its ``.gitignore``
    of ``*`` (ADR 0111). With *checkout_only* (a linked worktree's own directory),
    also assert it holds no Common Booley State.
    """
    from booley.core.booley_dir_parts import BooleyDirClass, iter_booley_dir

    entries = dict(iter_booley_dir(booley_dir))
    assert [path for path, owner in entries.items() if owner is None] == []
    source_tied = {path for path, owner in entries.items() if owner is BooleyDirClass.SOURCE_TIED}
    assert source_tied <= {"build", ".git"}
    if "build" in source_tied:
        assert (booley_dir / "build" / ".gitignore").read_bytes() == b"*\n"
    if checkout_only:
        assert [path for path, owner in entries.items() if owner is BooleyDirClass.COMMON] == []
