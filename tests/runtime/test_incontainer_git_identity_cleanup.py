"""Sandbox Git identity cleanup."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from tests.subprocess_budget import run_bounded_child

from booley.runtime import incontainer_git_identity as identity_setup
from booley.runtime import incontainer_git_identity_cleanup as cleanup
from booley.runtime.incontainer_git_identity import (
    GitIdentity,
    GitIdentityError,
    apply_git_identity,
)
from booley.runtime.incontainer_git_identity_cleanup import cleanup_git_identity

_DEV = GitIdentity("Dev", "dev@localhost")
_SOURCE_ROOT = str(Path(identity_setup.__file__).resolve().parents[2])


def _git(path: Path, *args: str, env: dict[str, str] | None = None) -> str:
    result = run_bounded_child(["git", "-C", str(path), *args], env=env, check=True)
    return result.stdout.strip()


def _commit_identities(path: Path, env: dict[str, str]) -> str:
    """Commit (empty if nothing is staged); return ``author|committer`` of the new commit."""
    commit = ("commit", "--allow-empty", "-qm", "identity")
    _git(path, "-c", "commit.gpgSign=false", *commit, env=env)
    return _git(path, "show", "-s", "--format=%an <%ae>|%cn <%ce>", "HEAD", env=env)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """A new repository below ``tmp_path``."""
    path = tmp_path / "workspace"
    path.mkdir()
    _git(path, "init", "-q")
    return path


@pytest.fixture
def applied(workspace: Path) -> tuple[Path, Path, bytes]:
    """A repository with the default pair applied: root, worktree config and its bytes."""
    apply_git_identity(workspace, _DEV)
    target = workspace / ".git/config.worktree"
    return workspace, target, target.read_bytes()


@pytest.mark.parametrize(
    "pair", [("Dev", "dev@localhost"), ("Custom Agent", "custom@example.invalid")]
)
def test_cleanup_recognized_pair_preserves_other_config(tmp_path, pair):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.name", "Human")
    _git(tmp_path, "config", "user.email", "human@example.invalid")
    apply_git_identity(tmp_path, GitIdentity(*pair))
    target = tmp_path / ".git/config.worktree"
    with target.open("a") as stream:
        stream.write(
            "[user]\n signingkey = abc\n[core]\n hooksPath = ../hooks\n autocrlf = false\n[include]\n path = absent-config\n"
        )
    for _ in range(2):
        cleanup_git_identity(tmp_path, GitIdentity("Custom Agent", "custom@example.invalid"))
    assert _git(tmp_path, "config", "user.name") == "Human"
    assert _git(tmp_path, "config", "user.email") == "human@example.invalid"
    assert _git(tmp_path, "config", "user.signingkey") == "abc"
    assert _git(tmp_path, "config", "core.hooksPath") == "../hooks"
    assert _git(tmp_path, "config", "extensions.worktreeConfig") == "true"
    assert "path = absent-config" in target.read_text()


@pytest.mark.parametrize(
    "contents",
    [
        "[user]\nname=Dev\n",
        "[user]\nname=Human\nemail=dev@localhost\n",
        "[user]\nname=Dev\nemail=human@example.invalid\n",
        "[user]\nname=Dev\nname=Dev\nemail=dev@localhost\n",
        "[user]\nname=Historic Custom\nemail=historic@example.invalid\n",
    ],
)
def test_cleanup_preserves_unrecognized_or_incomplete_pairs(tmp_path, contents):
    _git(tmp_path, "init", "-q")
    target = tmp_path / ".git/config.worktree"
    target.write_text(contents)
    cleanup_git_identity(tmp_path, GitIdentity("Current", "current@example.invalid"))
    assert target.read_text() == contents


@pytest.mark.parametrize("problem", ["lock", "symlink", "malformed"])
def test_cleanup_refuses_unsafe_config_without_mutation(applied, problem):
    root, target, _before = applied
    if problem == "lock":
        target.with_name("config.worktree.lock").write_text("someone else's lock")
    elif problem == "symlink":
        source = root / "source"
        target.replace(source)
        target.symlink_to(source)
    else:
        target.write_text("invalid {{{")
    before = target.read_bytes()
    with pytest.raises(GitIdentityError):
        cleanup_git_identity(root, _DEV)
    assert target.read_bytes() == before
    if problem == "lock":
        assert target.with_name("config.worktree.lock").read_text() == "someone else's lock"
    else:
        assert not target.with_name("config.worktree.lock").exists()


def test_cleanup_linked_human_project_and_missing_file(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(
        tmp_path,
        "-c",
        "user.name=Human",
        "-c",
        "user.email=human@example.invalid",
        "commit",
        "--allow-empty",
        "-qm",
        "base",
    )
    checkout = tmp_path / "linked"
    _git(tmp_path, "worktree", "add", "-qb", "linked", str(checkout))
    cleanup_git_identity(checkout, _DEV)
    apply_git_identity(checkout, _DEV)
    cleanup_git_identity(checkout, _DEV)
    target = Path(_git(checkout, "rev-parse", "--git-path", "config.worktree"))
    assert "name" not in target.read_text()
    assert _git(tmp_path, "config", "extensions.worktreeConfig") == "true"


def test_cleanup_does_not_trust_inherited_git_config(workspace, monkeypatch):
    apply_git_identity(workspace, GitIdentity("Human", "human@example.invalid"))
    target = workspace / ".git/config.worktree"
    before = target.read_bytes()
    for key, value in identity_setup.git_identity_environment(_DEV).items():
        monkeypatch.setenv(key, value)
    cleanup_git_identity(workspace, _DEV)
    assert target.read_bytes() == before


def test_stale_image_missing_cleanup_module_cannot_apply_identity(tmp_path, workspace):
    _git(workspace, "config", "user.name", "Human")
    old_source = tmp_path / "old-source"
    package = old_source / "booley/runtime"
    package.mkdir(parents=True)
    (old_source / "booley/__init__.py").touch()
    (package / "__init__.py").touch()
    (package / "incontainer_git_identity.py").write_text(
        'raise AssertionError("old apply invoked")\n'
    )
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COV_CORE_", "COVERAGE_PROCESS_")) and key != "COVERAGE_FILE"
    }
    environment["PYTHONPATH"] = str(old_source)
    result = run_bounded_child(
        [sys.executable, "-m", "booley.runtime.incontainer_git_identity_cleanup"],
        cwd=workspace,
        env=environment,
    )
    assert result.returncode != 0
    assert "No module named" in result.stderr
    assert "old apply invoked" not in result.stderr
    assert _git(workspace, "config", "user.name") == "Human"


def test_cleanup_preserves_next_writers_lock_after_publication(applied, monkeypatch):
    root, target, _before = applied
    lock = target.with_name("config.worktree.lock")
    original_replace = Path.replace

    def publish_and_acquire_next_lock(source, destination):
        result = original_replace(source, destination)
        if source == lock and destination == target:
            lock.write_text("next Git writer's lock")
        return result

    monkeypatch.setattr(Path, "replace", publish_and_acquire_next_lock)
    cleanup_git_identity(root, _DEV)
    assert lock.read_text() == "next Git writer's lock"


@pytest.mark.parametrize("preexisting", [False, True])
def test_cleanup_staging_lock_ownership_on_timeout(applied, monkeypatch, preexisting):
    root, target, before = applied
    lock = target.with_name("config.worktree.lock")
    nested = target.with_name("config.worktree.lock.lock")
    if preexisting:
        nested.write_text("another writer")
    # private (_config, here and below): a Git timeout midway through staging, after Git created
    # its nested lock, cannot be produced by a real Git run.
    original_config = cleanup._config

    def timed_out_git(checkout, staged, *args):
        if "--unset-all" in args:
            nested.write_text("interrupted staging writer")
            raise GitIdentityError("forced subprocess timeout")
        return original_config(checkout, staged, *args)

    monkeypatch.setattr(cleanup, "_config", timed_out_git)
    with pytest.raises(GitIdentityError, match="existing lock" if preexisting else "timeout"):
        cleanup_git_identity(root, _DEV)
    assert target.read_bytes() == before
    assert not lock.exists()
    if preexisting:
        assert nested.read_text() == "another writer"
    else:
        assert not nested.exists()


def test_sandbox_identity_preserves_host_and_waiver_guard(workspace):
    from tests.sandbox_spec_support import build_spec

    from booley.runtime.sandbox_spec import git_identity_command

    project = workspace / ".booley"
    project.mkdir()
    (project / "booley.toml").write_text('[agent.git]\nname="Dev"\nemail="dev@localhost"\n')
    _git(workspace, "config", "user.name", "Human")
    _git(workspace, "config", "user.email", "human@example.invalid")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(BOOLEY_DIR=str(project), PYTHONPATH=_SOURCE_ROOT)
    spec = build_spec("codex", image="test", booley_dir_source=str(project))
    # The Sandbox's identity defaults only: the spec's own BOOLEY_DIR names the container path.
    sandbox = {**env, **{k: v for k, v in spec.env.items() if k.startswith("GIT_CONFIG_")}}
    applied = run_bounded_child(
        [sys.executable, *git_identity_command().split()[1:]], cwd=workspace, env=sandbox
    )
    assert applied.returncode == 0, applied.stderr
    assert _git(workspace, "config", "user.name", env=env) == "Human"
    for commit_env, expected in (
        (env, "Human <human@example.invalid>"),
        (sandbox, "Dev <dev@localhost>"),
    ):
        assert _commit_identities(workspace, commit_env) == f"{expected}|{expected}"
