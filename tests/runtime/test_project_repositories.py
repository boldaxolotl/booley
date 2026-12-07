"""Tests for shared Booley Directory's repository inspection."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from tests.conftest import reset_git_command_config
from tests.git_support import git

from booley.runtime.project_repositories import inspect_symbolic_branch


@pytest.fixture(autouse=True)
def _isolated_git_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    reset_git_command_config(monkeypatch)
    monkeypatch.delenv("GIT_TEMPLATE_DIR", raising=False)
    for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(variable, raising=False)


def _repository(tmp_path: Path, branch: str = "release/next") -> Path:
    repository = tmp_path / "project"
    repository.mkdir()
    git(repository, "init", "-b", branch)
    (repository / "README.md").write_text("demo\n", encoding="utf-8")
    git(repository, "add", "README.md")
    git(repository, "commit", "-m", "initial")
    return repository


@pytest.mark.parametrize(
    ("branch", "then", "expected"),
    [
        ("release/next", (), "release/next"),
        ("release/next", ("checkout", "--detach"), None),
        ("shared-name", ("tag", "shared-name"), "shared-name"),
    ],
    ids=["attached", "detached", "same-named-tag"],
)
def test_inspect_symbolic_branch(
    tmp_path: Path, branch: str, then: tuple[str, ...], expected: str | None
) -> None:
    repository = _repository(tmp_path, branch)
    if then:
        git(repository, *then)

    inspection = inspect_symbolic_branch(repository)

    assert inspection.branch == expected
    assert (inspection.result.returncode == 0) is (expected is not None)


@pytest.mark.parametrize("kind", ["absent", "directory", "standalone"])
def test_project_topology_classifies_real_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from booley.core.booley_dir import reset_cache
    from booley.runtime.project_repositories import project_topology

    outer = _repository(tmp_path)
    ambient = tmp_path / "empty-project"
    ambient.mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(ambient))
    reset_cache()
    project = outer / ".booley"
    if kind != "absent":
        project.mkdir()
    if kind == "standalone":
        git(project, "init")
    topology = project_topology(outer)
    assert topology.paired is None
    assert topology.standalone == (project if kind == "standalone" else None)


def test_paired_projection_never_resolves_ambient_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime import project_repositories

    outer = _repository(tmp_path)

    def forbidden(_cls, _root):
        raise AssertionError("paired selection consulted configured Project")

    # Private seam: asserts paired_project_repository never consults BooleyPaths.for_checkout;
    # no public output distinguishes a skipped lookup from a lookup that returned None.
    monkeypatch.setattr(project_repositories.BooleyPaths, "for_checkout", classmethod(forbidden))
    assert project_repositories.paired_project_repository(outer) is None
    git(outer, "config", "core.worktree", str(outer))
    (outer / ".booley").mkdir()
    (outer / ".booley/.git").write_text(f"gitdir: {outer / '.git'}\n", encoding="utf-8")
    with pytest.raises(project_repositories.RepositoryCheckoutError, match="unexpected root"):
        project_repositories.paired_project_repository(outer)
    (outer / ".booley/.git").write_text("gitdir: /missing\n", encoding="utf-8")
    with pytest.raises(project_repositories.RepositoryCheckoutError, match="unavailable"):
        project_repositories.paired_project_repository(outer)


def test_paired_identity_filesystem_error_has_typed_repository_context(tmp_path, monkeypatch):
    from booley.runtime.project_repositories import (
        RepositoryCheckoutError,
        paired_project_repository,
    )

    outer = _repository(tmp_path)
    source_parent = tmp_path / "source"
    source_parent.mkdir()
    source = _repository(source_parent)
    paired = outer / ".booley"
    git(source, "worktree", "add", "--detach", str(paired))
    samefile = Path.samefile

    def unavailable(path, other):
        if path == paired:
            raise PermissionError("filesystem identity unavailable")
        return samefile(path, other)

    monkeypatch.setattr(Path, "samefile", unavailable)
    with pytest.raises(RepositoryCheckoutError, match=r"cannot be resolved.*identity unavailable"):
        paired_project_repository(outer)


def test_repository_inspection_ignores_foreign_selectors(tmp_path, monkeypatch):
    from tests.git_support import hostile

    from booley.runtime.project_repositories import git_directories, run_git

    intended = _repository(tmp_path)
    parent = tmp_path / "foreign-parent"
    parent.mkdir()
    foreign = _repository(parent, branch="foreign")
    before = git_directories(intended)
    for key, value in hostile(foreign).items():
        monkeypatch.setenv(key, value)
    assert inspect_symbolic_branch(intended).branch == "release/next"
    assert git_directories(intended) == before
    assert Path(run_git(intended, "rev-parse", "--show-toplevel").stdout.strip()) == intended


def _pair(tmp_path: Path, location: Path) -> None:
    """Attach a Paired Checkout of a fresh project repository at *location*."""
    parent = tmp_path / "project-repo"
    parent.mkdir()
    git(_repository(parent), "worktree", "add", "--detach", str(location))
