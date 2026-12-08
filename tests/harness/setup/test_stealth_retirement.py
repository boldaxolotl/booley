"""Doctor's read-only report of what Stealth Mode left in a Project."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from booley.core.booley_dir import reset_cache
from booley.harness.setup import readiness
from tests.conftest import symlink_or_skip
from tests.git_command_fake import GitCommandFake
from tests.harness.setup.hook_shim_support import install_old_hooks, shim, write_hook
from tests.subprocess_budget import run_bounded_child


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = tmp_path / "project"
    run_bounded_child(["git", "init", "-q", str(root)], check=True)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    reset_cache()
    yield root
    reset_cache()


def _findings(root: Path) -> list[tuple[str | None, str | None]]:
    report = readiness.inspect_stealth_leftovers(root)
    return [(finding.check_id, finding.subject) for finding in report.findings]


def test_a_project_without_leftovers_reports_nothing(project: Path, tmp_path: Path) -> None:
    (project / ".booley").mkdir()

    assert _findings(project) == []
    assert _findings(tmp_path) == []  # outside Git there are no hooks to inspect


def test_hooks_left_to_the_user_are_reported_with_their_own_fix(project: Path) -> None:
    (project / ".booley").mkdir()
    hooks = install_old_hooks(project)
    write_hook(hooks / "pre-push", shim("pre-push") + b"# mine\n")

    report = readiness.inspect_stealth_leftovers(project)

    fixes = {finding.subject: finding.fix for finding in report.findings}
    assert "remove its project-git-hooks.pyz lines" in fixes["pre-push"]
    assert "resolve those hooks" in fixes["project-git-hooks.pyz"]
    assert "booley init" in fixes["commit-msg"]


def test_an_uninspectable_hooks_path_is_reported(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / ".booley").mkdir()
    git = GitCommandFake.install(monkeypatch)
    git.crash("--git-path", error=subprocess.TimeoutExpired("git", 10))

    assert _findings(project) == [("stealth.project-git-hooks", "inspection-incomplete")]


def test_an_unresolvable_booley_directory_is_left_to_the_config_load(
    project: Path, tmp_path: Path
) -> None:
    (tmp_path / "elsewhere").mkdir()
    symlink_or_skip(project / ".booley", tmp_path / "elsewhere")
    install_old_hooks(project)

    assert _findings(project) == []
