"""Tests for shared Booley Directory's repository inspection."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from tests.conftest import reset_git_command_config
from tests.git_support import git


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
    assert git_directories(intended) == before
    assert Path(run_git(intended, "rev-parse", "--show-toplevel").stdout.strip()) == intended
