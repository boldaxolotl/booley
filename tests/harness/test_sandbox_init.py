"""`booley init` inside a hand-written Sandbox runs Project Initialization alone (issue 2751)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pytest

from booley.core import sandbox_detection
from booley.core.booley_dir import init_booley_dir_scope
from booley.harness import booley as cli
from booley.harness import init_cmd
from booley.harness.setup.common import InitContext
from booley.runtime import auth_token
from booley.runtime.runtime_context import RuntimeLocation
from tests.git_command_fake import GitCommandFake
from tests.harness.test_project_initialization import HOST_PRIVATE_ENVIRONMENT, _repository_state
from tests.sandbox_venue_fake import place
from tests.subprocess_budget import run_bounded_child

# A Sandbox is always Linux; the fixtures rely on symlink guidance links and POSIX Git checkouts.
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="a Sandbox is always Linux")

CORE_TEXT = "CAPI=2:\nname: example:lib:cpu:1.0\n"
GIT_IDENTITY = ("-c", "user.name=Publisher", "-c", "user.email=publisher@example.invalid")
ISSUED_MOUNTINFO = "1 0 0:1 / /work/.booley ro - ext4 /dev/x ro\n"
PLAIN_MOUNTINFO = "1 0 0:1 / / rw - overlay overlay rw\n2 1 0:2 / /work rw - ext4 /dev/x rw\n"


def _git(repository: Path, *args: str) -> str:
    """Run git in *repository* and return stdout."""
    completed = run_bounded_child(["git", *GIT_IDENTITY, "-C", str(repository), *args], check=True)
    return completed.stdout


def _commit_all(repository: Path, *paths: str) -> None:
    """Commit *paths* (default: everything) without running any hook."""
    _git(repository, "add", *(paths or ("-A",)))
    if _git(repository, "status", "--porcelain", "--untracked-files=no"):  # else nothing to commit
        _git(repository, "commit", "--no-verify", "-m", "snapshot")


def _publish(publisher: Path) -> None:
    """Build the repositories a published demo ships: a Booley Directory and an outer repo."""
    publisher.mkdir()
    _git(publisher, "init", "-b", "main")
    booley_dir = publisher / ".booley"
    (booley_dir / "config" / "cores").mkdir(parents=True)
    (booley_dir / "config" / "AGENTS.md").write_text(
        "# Project guide\n", encoding="utf-8", newline="\n"
    )
    # A published demo ships its Booley Directory as its own repository.
    _git(booley_dir, "init", "-b", "main")
    (booley_dir / "config" / "booley.toml").write_bytes(b'[agent]\nprovider = "claude"\n')
    (booley_dir / "config" / "cores" / "cpu.core").write_text(
        CORE_TEXT, encoding="utf-8", newline="\n"
    )
    (publisher / "README.md").write_bytes(b"# Demo\n")
    (publisher / ".gitignore").write_bytes(b"/.booley\n")
    ctx = InitContext(project_root=publisher, interactive=False, show_step_banners=False)
    config_path = booley_dir / "config" / "booley.toml"
    selection = init_cmd.AgentSelection(
        {"claude": "subscription", "codex": "subscription"}, auth_record="subscription"
    )
    request = init_cmd.ProjectInitialization(
        selection,
        config_path,
        lambda: init_cmd.ProjectFacts((2, 50, 0)),
        reconcile_interactive_files=False,
    )
    with init_booley_dir_scope(publisher):
        assert init_cmd.initialize_project(ctx, request)
    _commit_all(booley_dir)
    _commit_all(publisher, "README.md", ".gitignore")


@pytest.fixture(autouse=True)
def sandbox_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A container without issued mounts, no Docker and no host-private state."""
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(PLAIN_MOUNTINFO, encoding="utf-8", newline="\n")
    # Private: the kernel's mountinfo path, which nothing public redirects.
    monkeypatch.setattr(sandbox_detection, "_MOUNTINFO", mountinfo)
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")
    for variable in (
        "BOOLEY_DIR",
        "RTL_PROJECT_ROOT",
        "BOOLEY_AGENT_APP",
        "BOOLEY_PRIMARY_PROVIDER",
        "BOOLEY_PRIMARY_AUTH",
        "CODEX_HOME",
        *auth_token.CREDENTIAL_ENV_KEYS,
    ):
        monkeypatch.delenv(variable, raising=False)
    for name in HOST_PRIVATE_ENVIRONMENT:
        monkeypatch.setenv(name, str(tmp_path / "absent" / name))


@pytest.fixture
def project(tmp_path: Path, sandbox_environment: None) -> Path:
    """A fresh Codespace checkout: both repositories cloned, none of the local setup."""
    publisher = tmp_path / "publisher"
    _publish(publisher)
    root = tmp_path / "codespace"
    _git(tmp_path, "clone", str(publisher), str(root))
    _git(tmp_path, "clone", str(publisher / ".booley"), str(root / ".booley"))
    return root


def _booley_init(root: Path, monkeypatch: pytest.MonkeyPatch, *options: str) -> int:
    """Run the real CLI as `booley init` with the Project Root as the working directory."""
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys, "argv", ["booley", "init", *options])
    try:
        return cli.main()
    except SystemExit as refusal:  # the command-location guard exits instead of returning
        return int(refusal.code or 0)


def _set_booley_toml(root: Path, text: str) -> bytes:
    """Replace and commit the clone's ``booley.toml``; return its bytes."""
    path = root / ".booley" / "config" / "booley.toml"
    path.write_bytes(text.encode())
    _commit_all(root / ".booley", "config/booley.toml")
    return path.read_bytes()


def _local_config(root: Path, key: str) -> str:
    return _git(root, "config", "--local", "--get", key).strip()


def test_sandbox_init_sets_up_a_fresh_project(
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not (project / "AGENTS.md").exists()
    assert not (project / ".vscode").exists()

    assert _booley_init(project, monkeypatch) == 0

    capsys.readouterr()
    booley_dir = project / ".booley"
    assert (project / "AGENTS.md").resolve() == (booley_dir / "config" / "AGENTS.md").resolve()
    assert (project / "CLAUDE.md").resolve() == (booley_dir / "config" / "AGENTS.md").resolve()
    assert not (project / ".vscode").exists()
    assert _local_config(project, "gc.worktreePruneExpire") == "never"
    assert _local_config(project, "worktree.useRelativePaths") in {"true", "false"}
    assert _git(project, "status", "--porcelain") == ""
    assert _git(booley_dir, "status", "--porcelain") == ""
    for name in HOST_PRIVATE_ENVIRONMENT:
        assert not (tmp_path / "absent" / name).exists()


def test_second_sandbox_init_changes_nothing(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _booley_init(project, monkeypatch) == 0
    after_first = _repository_state(project)

    assert _booley_init(project, monkeypatch) == 0

    assert _repository_state(project) == after_first


def test_issued_sandbox_refuses_init_without_writing(
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = _repository_state(project)
    mountinfo_file = tmp_path / "mountinfo"  # the path the fixture installed
    # None: an unreadable mountinfo also reads as issued, so the refusal is the safe verdict.
    for mountinfo in (ISSUED_MOUNTINFO, None):
        mountinfo_file.unlink(missing_ok=True)
        if mountinfo is not None:
            mountinfo_file.write_text(mountinfo, encoding="utf-8", newline="\n")
        capsys.readouterr()

        assert _booley_init(project, monkeypatch) == 2, mountinfo

        assert "`booley init` on the host" in capsys.readouterr().err
        assert _repository_state(project) == before
        assert not (project / ".vscode").exists()
        assert not (project / "AGENTS.md").exists()


@pytest.mark.parametrize(
    ("auth", "agent_app", "kept"),
    [("subscription", "claude", True), ("visitor", "claude", True), ("visitor", None, False)],
)
def test_sandbox_init_keeps_agent_settings_or_replaces_visitor(
    project: Path, monkeypatch: pytest.MonkeyPatch, auth: str, agent_app: str | None, kept: bool
) -> None:
    # A container with no spec hand-off reads `visitor` as the host does, so init
    # replaces it with the detected policy, as Doctor expects (a846dc6a3).
    original = _set_booley_toml(project, f'[agent]\ndefault = "claude"\nauth = "{auth}"\n')
    if agent_app is not None:
        monkeypatch.setenv("BOOLEY_AGENT_APP", agent_app)
    place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)

    assert _booley_init(project, monkeypatch) == 0

    text = (project / ".booley" / "config" / "booley.toml").read_bytes()
    assert (text == original) is kept
    assert kept or b'auth = "subscription"' in text


@pytest.mark.parametrize(
    ("app", "handoff_auth", "recorded"),
    [
        pytest.param("claude", None, True, id="claude"),
        pytest.param("codex", None, True, id="codex"),
        # `auto` resolves per start, after onCreateCommand, so init cannot name the CLI.
        pytest.param("auto", "subscription", False, id="auto"),
        pytest.param("gemini", None, False, id="unknown-app"),
        pytest.param(None, None, False, id="no-app"),
    ],
)
def test_sandbox_init_writes_no_default_cli(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    app: str | None,
    handoff_auth: str | None,
    recorded: bool,
) -> None:
    """A spec hand-off names no default CLI (ADR 0110); it only decides who needs an `auth`."""
    original = _set_booley_toml(project, '[sandbox]\nmemory = "8g"\n')
    if app is not None:
        monkeypatch.setenv("BOOLEY_AGENT_APP", app)
    if handoff_auth is not None:
        monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", handoff_auth)
    place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)

    assert _booley_init(project, monkeypatch) == 0

    expected = original + (b'\n[agent]\nauth = "subscription"\n' if recorded else b"")
    assert (project / ".booley" / "config" / "booley.toml").read_bytes() == expected


def test_sandbox_init_records_detected_auth(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = project / ".booley" / "config" / "booley.toml"
    seed = tmp_path / "absent" / "HOME" / auth_token.TOKEN_SEED_BASENAME["codex"]
    monkeypatch.setenv("BOOLEY_AGENT_APP", "codex")
    place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
    for token, expected in ((None, "subscription"), ("sk-test-key", "api_key")):
        _set_booley_toml(project, '[agent]\ndefault = "claude"\n')
        seed.parent.mkdir(parents=True, exist_ok=True)
        seed.unlink(missing_ok=True)
        if token is not None:
            seed.write_bytes(f"{token}\n".encode())

        assert _booley_init(project, monkeypatch) == 0, expected

        assert (
            config.read_bytes() == f'[agent]\ndefault = "claude"\nauth = "{expected}"\n'.encode()
        )


def test_sandbox_init_worktree_policy_follows_local_git(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for git_version, expected in (("2.47.0", "false"), ("2.50.0", "true")):
        # The one reported version is both the "host" and the "Sandbox" side of the 2.48 rule.
        GitCommandFake.install(monkeypatch).answer(
            "git", "--version", returncode=0, stdout=f"git version {git_version}\n".encode()
        )

        assert _booley_init(project, monkeypatch) == 0, git_version

        assert _local_config(project, "worktree.useRelativePaths") == expected


@pytest.mark.parametrize(
    "options", [["--seed"], ["--force"], ["--scaffold", "uart"], ["--auth", "subscription"]]
)
def test_sandbox_init_refuses_host_only_options(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
) -> None:
    before = _repository_state(project)

    assert _booley_init(project, monkeypatch, *options) == 2

    assert f"booley init {options[0]}` on the host" in capsys.readouterr().err
    assert _repository_state(project) == before


def test_sandbox_init_check_only_writes_nothing(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _repository_state(project)

    assert _booley_init(project, monkeypatch, "--check-only") in {0, 1}

    assert _repository_state(project) == before
    assert not (project / ".vscode").exists()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param("[agent\n", ("cannot select an agent",), id="malformed-toml"),
        pytest.param(
            '[agent]\nclis = ["codex"]\n',
            ("cannot select an agent", "booley.toml uses retired [agent] clis", "[models]"),
            id="retired-agent-cli-keys",
        ),
    ],
)
def test_sandbox_init_reports_unreadable_agent_settings(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    content: str,
    expected: tuple[str, ...],
) -> None:
    _set_booley_toml(project, content)

    assert _booley_init(project, monkeypatch) == 2

    output = capsys.readouterr().out
    for snippet in expected:
        assert snippet in output
    assert not (project / ".vscode").exists()


def test_sandbox_init_keeps_a_differing_tracked_guidance_file(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "AGENTS.md").write_bytes(b"# my own guide\n")
    _git(project, "add", "-f", "AGENTS.md")

    assert _booley_init(project, monkeypatch) == 0

    assert (project / "AGENTS.md").read_bytes() == b"# my own guide\n"
    assert (project / "CLAUDE.md").is_symlink()
    assert "AGENTS.md: kept, differs" in capsys.readouterr().out


def test_sandbox_init_reports_filesystem_errors(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(_ctx: InitContext) -> None:
        raise OSError("disk on fire")

    # Private: Git failures here read as "unknown", so no repository state makes this
    # sampling raise; only an injected error reaches the `run_sandbox_init` handler from it.
    monkeypatch.setattr(init_cmd, "_sample_line_ending_baseline", broken)

    assert _booley_init(project, monkeypatch) == 2

    assert "disk on fire" in capsys.readouterr().out


def test_sandbox_init_refuses_booley_source_checkout(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "pyproject.toml").write_bytes(b"[tool.booley]\nsource_checkout = true\n")

    # The CLI refuses a source checkout before dispatch; the command guards itself as well.
    assert init_cmd.run_sandbox_init(argparse.Namespace(), project) == 2

    assert "Source Checkout cannot be initialized" in capsys.readouterr().out
    assert not (project / ".vscode").exists()


def test_sandbox_init_refuses_host_policy_in_project_config(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_booley_toml(project, "[sandbox]\nidle_timeout_seconds = 5\n")

    assert _booley_init(project, monkeypatch) == 2

    assert "contains host-only policy" in capsys.readouterr().out
    assert not (project / ".vscode").exists()


def test_sandbox_init_applies_the_line_ending_policy(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Line-ending normalization runs as on a first host init, in the Project repository only."""
    for repository in (project, project / ".booley"):
        _git(repository, "config", "--local", "core.autocrlf", "true")

    assert _booley_init(project, monkeypatch) == 0

    assert _local_config(project, "core.autocrlf") == "false"
    assert _local_config(project / ".booley", "core.autocrlf") == "true"
    assert not (project / ".git" / "info" / "attributes").exists()
    assert not (project / ".gitattributes").exists()
