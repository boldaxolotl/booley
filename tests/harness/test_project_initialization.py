"""Project Initialization runs anywhere: idempotent, with no Docker or host-private state."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from booley.audit.diagnostic_results import Severity
from booley.core.booley_dir import create_build_folder, init_booley_dir_scope
from booley.harness import init_cmd
from booley.harness.setup import readiness
from booley.harness.setup.common import InitContext, StepResult
from booley.runtime import auth_token
from tests.harness.git_support import git_stdout as _git
from tests.subprocess_budget import run_bounded_child

CORE_TEXT = "CAPI=2:\nname: example:lib:cpu:1.0\n"
HOST_PRIVATE_ENVIRONMENT = (
    "HOME",
    "USERPROFILE",
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A git repo with a Booley guide and an authored core, host-private state absent."""
    root = tmp_path / "proj"
    root.mkdir()
    run_bounded_child(["git", "init", str(root)], check=True)
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (root / ".booley" / "config" / "AGENTS.md").write_text("# Project guide\n", encoding="utf-8")
    (root / ".booley" / "config" / "booley.toml").write_text(
        "[project]\nname = 'demo'\n", encoding="utf-8"
    )
    (root / "cpu.core").write_text(CORE_TEXT, encoding="utf-8")
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    # Every host-private location points at a path that does not exist.
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    for name in HOST_PRIVATE_ENVIRONMENT:
        monkeypatch.setenv(name, str(tmp_path / "absent" / name))
    for name in (*auth_token.CREDENTIAL_ENV_KEYS, "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    yield root


def _initialize(root: Path, *, check_only: bool = False) -> list[StepResult]:
    """One Project Initialization run with fixed Sandbox Git facts; returns its records."""
    ctx = InitContext(
        project_root=root, interactive=False, show_step_banners=False, check_only=check_only
    )
    config = root / ".booley" / "config" / "booley.toml"
    agent = init_cmd.AgentSelection({"claude": "subscription", "codex": "subscription"})
    request = init_cmd.ProjectInitialization(
        agent, config, lambda: init_cmd.ProjectFacts((2, 50, 0))
    )
    with init_booley_dir_scope(root):
        init_cmd.initialize_project(ctx, request)
    return ctx.results


def _repository_state(root: Path) -> dict[str, object]:
    """Files with modes and local git config of both repositories; indexes excluded."""
    files = {
        path.relative_to(root).as_posix(): (path.read_bytes(), path.stat().st_mode)
        for path in root.rglob("*")
        if path.is_file() and not (path.name == "index" and path.parent.name == ".git")
    }
    configs = {
        repository: run_bounded_child(
            ["git", "-C", str(root / repository), "config", "--local", "--list"], check=True
        ).stdout
        for repository in (".", ".booley")
        if (root / repository / ".git").exists()
    }
    return {"files": files, "git_config": configs}


def test_second_project_initialization_changes_nothing(project: Path) -> None:
    first = _initialize(project)
    after_first = _repository_state(project)
    second = _initialize(project)

    assert any(result.status == "ok" for result in first)  # the first run really did work
    assert _repository_state(project) == after_first
    # Steady-state reports: these steps record `ok` even when they find nothing to do.
    assert [(result.name, result.status) for result in second if result.status != "current"] == [
        ("agent_config", "skip"),
        ("stealth_excludes", "ok"),
        ("line_endings", "ok"),
        ("guidance_links", "ok"),
    ]
    assert [result.detail for result in second if result.name == "stealth_excludes"] == [
        "0 change(s)"
    ]


@pytest.mark.parametrize("directory", ["existing", "new"])
def test_initialization_makes_the_common_folder_holding_its_gitignore(
    project: Path, directory: str
) -> None:
    """Skills write Common state before any Booley writer runs: ``common/`` ignores itself first."""
    if directory == "new":
        shutil.rmtree(project / ".booley")
    booley_dir = project / ".booley"
    common = booley_dir / "common"

    _initialize(project, check_only=True)
    assert not common.exists()  # a check never writes

    _initialize(project)
    assert not (booley_dir / ".gitignore").exists()
    assert (common / ".gitignore").read_bytes() == b"*\n"
    assert _git(project, "status", "--porcelain", "--ignored=no", "--", ".booley/common") == ""

    if directory == "existing":
        t3_worktrees = booley_dir / "t3-worktrees"
        (t3_worktrees / "work").mkdir(parents=True)
        (t3_worktrees / "work" / "note.txt").write_bytes(b"worktree\n")
        _initialize(project)
        assert (t3_worktrees / ".gitignore").read_bytes() == b"*\n"
        assert (
            _git(project, "status", "--porcelain", "--ignored=no", "--", ".booley/t3-worktrees")
            == ""
        )
    else:
        assert not (booley_dir / "t3-worktrees").exists()
        (common / "runtime.log").write_bytes(b"transient\n")
        build = create_build_folder(booley_dir)
        (build / "artifact.bin").write_bytes(b"build-output\n")
        _git(project, "config", "user.name", "Test")
        _git(project, "config", "user.email", "test@example.invalid")
        _git(project, "add", "-A")
        _git(project, "commit", "-m", "init")
        tracked = set(_git(project, "ls-files").splitlines())
        assert ".booley/.gitignore" not in tracked
        assert not any(p.startswith((".booley/common/", ".booley/build/")) for p in tracked)
        assert {
            ".booley/config/booley.toml",
            ".booley/config/tests.toml",
            ".booley/config/metrics.toml",
            ".booley/FUSESOC_IGNORE",
        }.issubset(tracked)
        assert _git(project, "status", "--short", "--untracked-files=all") == ""


def test_project_initialization_runs_without_docker_or_host_private_state(
    project: Path, tmp_path: Path
) -> None:
    audit = readiness.ProjectAudit(project, project / ".booley", {}, "")

    def readiness_findings() -> list[tuple[str | None, str]]:
        reports = (readiness.check_guidance(audit), readiness.check_booley_dir_cores(audit))
        return [
            (finding.check_id, finding.fix)
            for report in reports
            for finding in report.findings
            if finding.severity in {Severity.WARN, Severity.FAIL}
        ]

    before = readiness_findings()
    assert [check_id for check_id, _fix in before] == ["guidance.links-unhealthy"]
    assert all("booley init" in fix for _check_id, fix in before)

    results = _initialize(project)

    assert readiness_findings() == []  # the named command cleared the finding
    assert [result for result in results if result.status == "err"] == []
    assert (project / "AGENTS.md").exists()  # the guidance link was created
    for name in HOST_PRIVATE_ENVIRONMENT:
        assert not (tmp_path / "absent" / name).exists()


def _outer_branch(root: Path, branch: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Put the outer repository on *branch*; Git's own default branch is made to differ."""
    _git(root, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    global_config = root.parent / "global.gitconfig"
    global_config.write_text("[init]\n\tdefaultBranch = master\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(root.parent / "missing-system-config"))
