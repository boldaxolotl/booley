"""Sandbox Git identity setup."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from tests.git_command_fake import GitCommandFake
from tests.subprocess_budget import run_bounded_child

from booley.runtime import incontainer_git_identity as identity_setup
from booley.runtime.incontainer_git_identity import (
    GitIdentity,
    GitIdentityError,
    apply_git_identity,
    load_git_identity,
)

_DEV = GitIdentity("Dev", "dev@localhost")
_EXPECTED = GitIdentity("Expected Developer", "developer-identity.invalid")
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


def test_explicit_ticket_identity_overrides_copied_global_config(
    tmp_path: Path, workspace: Path
) -> None:
    booley_dir = tmp_path / "project-data"
    booley_dir.mkdir()
    global_config = tmp_path / "global.gitconfig"
    for key, value in (("user.name", "Host Alias"), ("user.email", "host-identity.invalid")):
        configured = run_bounded_child(["git", "config", "--file", str(global_config), key, value])
        assert configured.returncode == 0, configured.stderr
    (booley_dir / "booley.toml").write_text(
        '[agent.git]\nname = "Expected Developer"\nemail = "developer-identity.invalid"\n',
        encoding="utf-8",
    )
    env = os.environ | {"BOOLEY_DIR": str(booley_dir), "GIT_CONFIG_GLOBAL": str(global_config)}
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (_SOURCE_ROOT, env.get("PYTHONPATH")) if part
    )
    for key in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        env.pop(key, None)

    assert _git(workspace, "config", "user.name", env=env) == "Host Alias"

    applied = run_bounded_child(
        [sys.executable, "-m", "booley.runtime.incontainer_git_identity", "--ticket"],
        cwd=workspace,
        env=env,
    )
    assert applied.returncode == 0, applied.stderr
    (workspace / "change.txt").write_text("change\n", encoding="utf-8")
    _git(workspace, "add", "change.txt", env=env)
    expected = "Expected Developer <developer-identity.invalid>"
    assert _commit_identities(workspace, env) == f"{expected}|{expected}"


@pytest.mark.parametrize(
    ("name", "contents", "expected"),
    [
        ("booley.toml", None, _DEV),
        ("booley.toml", "[agent]\nprovider = 'codex'\n", _DEV),
        (
            "booley.toml",
            "[agent.git]\nname = 'Expected Developer'\n",
            GitIdentity("Expected Developer", "dev@localhost"),
        ),
        (
            "booley.toml",
            "[agent.git]\nname = '  '\nemail = 'developer-identity.invalid'\n",
            GitIdentity("Dev", "developer-identity.invalid"),
        ),
        (  # a retired pipeline.toml is not read
            "pipeline.toml",
            "[agent.git]\nname = 'Legacy Alias'\nemail = 'legacy-identity.invalid'\n",
            _DEV,
        ),
    ],
)
def test_identity_defaults_are_resolved_per_field(
    tmp_path: Path, name: str, contents: str | None, expected: GitIdentity
) -> None:
    if contents is not None:
        (tmp_path / name).write_text(contents, encoding="utf-8")

    assert load_git_identity(tmp_path) == expected


@pytest.mark.parametrize(
    ("contents", "match"),
    [
        ("not valid toml {{{", "cannot read Git identity"),
        (
            '[agent.git]\nname = 42\nemail = "developer-identity.invalid"\n',
            r"\[agent\.git\] name must be a string",
        ),
        ("agent = 'codex'\n", r"\[agent\] must be a table"),
        ("[agent]\ngit = 'identity'\n", r"\[agent\.git\] must be a table"),
        (
            '[[agent.git]]\nname = "Expected Developer"\nemail = "developer.invalid"\n',
            r"\[agent\.git\] must be a table",
        ),
        ('[agent.git]\nname = """Expected\nDeveloper"""\n', "forbidden control character"),
    ],
)
def test_identity_rejects_invalid_configuration(tmp_path: Path, contents: str, match: str) -> None:
    (tmp_path / "booley.toml").write_text(contents, encoding="utf-8")

    with pytest.raises(GitIdentityError, match=match):
        load_git_identity(tmp_path)


def test_identity_rerun_updates_existing_worktree_values(workspace: Path) -> None:
    apply_git_identity(workspace, GitIdentity("First Developer", "first-identity.invalid"))
    apply_git_identity(workspace, GitIdentity("Second Developer", "second-identity.invalid"))

    assert _git(workspace, "config", "--worktree", "user.name") == "Second Developer"
    assert _git(workspace, "config", "--worktree", "user.email") == ("second-identity.invalid")


def test_failed_pair_write_restores_prior_worktree_identity(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(workspace, "config", "extensions.worktreeConfig", "true")
    _git(workspace, "config", "--worktree", "user.name", "Prior Developer")
    _git(workspace, "config", "--worktree", "user.email", "prior-identity.invalid")
    GitCommandFake.install(monkeypatch).crash(
        "user.email",
        "developer-identity.invalid",
        error=subprocess.CalledProcessError(1, "git", stderr="forced email failure"),
    )

    with pytest.raises(GitIdentityError, match="forced email failure"):
        apply_git_identity(workspace, _EXPECTED)

    assert _git(workspace, "config", "--worktree", "user.name") == "Prior Developer"
    assert _git(workspace, "config", "--worktree", "user.email") == "prior-identity.invalid"


def test_failed_publication_does_not_enable_worktree_config(workspace: Path) -> None:
    (workspace / ".git" / "config.worktree").mkdir()

    with pytest.raises(GitIdentityError):
        apply_git_identity(workspace, _EXPECTED)

    result = run_bounded_child(
        [
            "git",
            "config",
            "--file",
            str(workspace / ".git" / "config"),
            "--get",
            "extensions.worktreeConfig",
        ]
    )
    assert result.returncode == 1


@pytest.mark.parametrize(
    "value", ["${localEnv:GITHUB_TOKEN}", "${containerEnv:SECRET}", "${anything}"]
)
def test_identity_rejects_devcontainer_interpolation(tmp_path, value):
    (tmp_path / "booley.toml").write_text(f"[agent.git]\nname='{value}'\n")
    with pytest.raises(GitIdentityError, match="interpolation"):
        load_git_identity(tmp_path)
    with pytest.raises(GitIdentityError, match="interpolation"):
        identity_setup.git_identity_environment(GitIdentity(value, "dev@localhost"))
