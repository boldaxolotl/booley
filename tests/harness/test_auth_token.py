"""Tests for the long-lived agent token: storage, resolution, and injection.

The invariant under test throughout: an absent token must resolve to ``None`` —
never ``""`` — because an empty value forwarded into a container SHADOWS the
mounted subscription credentials and logs the agent out.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from booley.harness import auth_cmd
from booley.harness import booley as tlr
from booley.runtime import auth_token, issuance_invalidation, session_argv, session_runtime
from booley.runtime.platform_paths import docker_mount_path
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.sandbox_apply import UNKNOWN_SANDBOX_STEPS
from tests.fake_docker_executable import install_fake_docker
from tests.sandbox_venue_fake import place
from tests.session_issuance_support import sandbox_image
from tests.subprocess_budget import run_bounded_child

_TOKEN = "sk-ant-oat01-abcdef123456"  # claude: one-year setup-token
_API_KEY = "sk-proj-codex-abcdef123456"  # codex: API key (no setup-token exists)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Redirect the per-user config dir into a tmp tree, with no auth env leaking in."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv(auth_token.ENV_VAR, raising=False)
    for var in ("BOOLEY_PRIMARY_AUTH", "BOOLEY_AGENT_APP"):
        monkeypatch.delenv(var, raising=False)
    # The credential-resolution code ranks these above everything else, so a
    # developer's real key leaking into the test env would flip every verdict.
    for var in auth_token.API_KEY_ENV.values():
        monkeypatch.delenv(var, raising=False)
    return tmp_path


@pytest.fixture
def isolated_home(home, monkeypatch):
    """Also redirect ``Path.home()`` so the real ``~/.claude`` login can't leak in."""
    monkeypatch.setenv("HOME", str(home / "userhome"))
    monkeypatch.setenv("USERPROFILE", str(home / "userhome"))
    (home / "userhome").mkdir(exist_ok=True)
    return home / "userhome"


class TestStorage:
    @pytest.mark.skipif(os.name == "nt", reason="Windows ACLs are not POSIX mode bits")
    def test_stores_token_private_to_owner(self, home):
        path = auth_token.store_token(_API_KEY, auth_token.APP_CODEX)

        assert path.read_text().strip() == _API_KEY
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert auth_token.stored_token_is_private(auth_token.APP_CODEX)

    @pytest.mark.parametrize("bad", ["", "   ", "\n"])
    def test_refuses_empty(self, home, bad):
        with pytest.raises(ValueError):
            auth_token.store_token(bad, auth_token.APP_CODEX)

    def test_refuses_embedded_whitespace(self, home):
        # A newline inside the value would corrupt every following line of the
        # docker --env-file it gets written into.
        with pytest.raises(ValueError, match="whitespace"):
            auth_token.store_token("sk-proj-aaa\nBAR=evil", auth_token.APP_CODEX)


@pytest.mark.parametrize(
    ("stored", "exported", "seed", "expected"),
    [
        pytest.param(None, None, None, None, id="absent-is-none-not-empty"),
        pytest.param(_API_KEY, None, None, _API_KEY, id="stored-without-export"),
        pytest.param(_API_KEY, "sk-proj-exported", None, "sk-proj-exported", id="export"),
        pytest.param(_API_KEY, "   ", None, _API_KEY, id="blank-export-does-not-shadow"),
        # In-container storage lives on the HOST, mounted read-only at a home sidecar.
        pytest.param(None, None, _API_KEY, _API_KEY, id="seed-sidecar-fills-the-gap"),
        pytest.param(_API_KEY, None, "sk-proj-seed", _API_KEY, id="store-wins-over-seed"),
    ],
)
def test_token_resolution(isolated_home, monkeypatch, stored, exported, seed, expected):
    if stored:
        auth_token.store_token(stored, auth_token.APP_CODEX)
    if exported:
        monkeypatch.setenv("OPENAI_API_KEY", exported)
    if seed:
        (isolated_home / auth_token.TOKEN_SEED_BASENAME[auth_token.APP_CODEX]).write_text(seed)

    assert auth_token.resolve_token(auth_token.APP_CODEX) == expected


@pytest.mark.parametrize(
    ("app", "login", "key", "oauth", "stored", "mode", "loser"),
    [
        pytest.param("claude", False, False, None, None, None, None, id="nothing"),
        pytest.param("not-an-app", False, False, None, None, None, None, id="unknown-app"),
        pytest.param("claude", True, False, None, None, "subscription", None, id="login-alone"),
        # The original misreport: login and key both present used to read "subscription".
        pytest.param(
            "claude", True, True, None, None, "api_key", ".credentials.json", id="key>login"
        ),
        pytest.param(
            "claude", False, True, _TOKEN, None, "api_key", "CLAUDE_CODE_OAUTH_TOKEN", id="key>env"
        ),
        pytest.param(
            "claude", True, False, _TOKEN, None, "oauth_token", ".credentials.json", id="token"
        ),
        pytest.param(
            "codex", False, False, None, _API_KEY, "api_key", None, id="codex-stored-key"
        ),
    ],
)
def test_effective_credential_follows_the_cli_precedence(
    isolated_home, monkeypatch, app, login, key, oauth, stored, mode, loser
):
    """An exported API key outranks an exported OAuth token, which outranks the login file."""
    if login:
        creds = isolated_home / ".claude" / ".credentials.json"
        creds.parent.mkdir(parents=True)
        creds.write_text("{}", encoding="utf-8")
    if key:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-x")
    if oauth:
        monkeypatch.setenv(auth_token.ENV_VAR, oauth)
    if stored:
        auth_token.store_token(stored, app)

    eff = auth_token.effective_credential(app, auth_token.VISITOR_AUTH)

    assert (eff and eff.mode) == mode
    if eff is not None:
        assert ("ANTHROPIC_API_KEY" in eff.source) == key
        assert [loser in x for x in eff.overridden] == ([True] if loser else [])


class TestAuthStatusReport:
    """`booley auth --status` must describe what actually runs."""

    @staticmethod
    def _status(monkeypatch, capsys) -> tuple[int, list[str]]:
        from booley.presentation import colors

        monkeypatch.setattr(colors, "COLORS_ENABLED", False)
        rc = auth_cmd.run_auth(SimpleNamespace(status=True), None)
        return rc, capsys.readouterr().out.splitlines()

    def test_api_key_runs_and_overridden_login_is_a_hint(self, isolated_home, monkeypatch, capsys):
        creds = isolated_home / ".claude" / ".credentials.json"
        creds.parent.mkdir(parents=True)
        creds.write_text("{}", encoding="utf-8")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-x")
        # The visitor mode needs a hand-written Sandbox.
        place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
        monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "auto")

        _rc, lines = self._status(monkeypatch, capsys)

        row = next(i for i, line in enumerate(lines) if line.startswith("  \u2713  claude:"))
        assert "ANTHROPIC_API_KEY" in lines[row]
        assert not [line for line in lines if line.startswith("  !  claude:")]
        assert lines[row + 1].startswith("     \u2192 ")
        assert lines[row + 1].endswith(
            ".credentials.json is present but not used; the line above wins"
        )


class TestInjection:
    @pytest.mark.parametrize(
        ("var", "app", "value", "expected"),
        [
            ("OPENAI_API_KEY", "codex", _API_KEY, _API_KEY),
            ("CLAUDE_CODE_OAUTH_TOKEN", None, None, ""),
            # Only stored token vars get the file fallback; others keep the CLI's empty string.
            ("NOT_A_TOKEN", "codex", _API_KEY, ""),
        ],
    )
    def test_session_runtime_resolves_localenv_from_store(self, home, var, app, value, expected):
        if app:
            auth_token.store_token(value, app)

        assert session_argv.substitute(f"${{localEnv:{var}}}", home) == expected

    def test_sandbox_injects_stored_codex_key(self, home, monkeypatch):
        from booley.harness import sandbox

        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        auth_token.store_token(_API_KEY, auth_token.APP_CODEX)

        cmd: list[str] = []
        runner = sandbox.DockerRunner.__new__(sandbox.DockerRunner)
        runner.worktree = home / "project"
        (runner.worktree / ".booley").mkdir(parents=True)
        (runner.worktree / ".booley" / "booley.toml").write_bytes(
            b'[agent]\nclis = ["codex"]\nauth = "api_key"\n'
        )
        # DockerRunner's public run() starts Docker; writing the env-file is its last step before.
        runner._append_api_key_env_file(cmd)

        assert "--env-file" in cmd
        env_file = Path(cmd[cmd.index("--env-file") + 1])
        body = env_file.read_text(encoding="utf-8")
        assert f"OPENAI_API_KEY={_API_KEY}" in body


@pytest.mark.parametrize(
    ("primary", "app_env", "section", "configured", "declared"),
    [
        ("codex", None, {"provider": "claude"}, "codex", "claude"),  # run env wins
        (None, "codex", {}, "codex", None),  # the devcontainer's app beats the default
        (None, "codex", {"provider": "claude"}, "claude", "claude"),  # toml beats it
        ("claude", "claude", {"provider": "codex"}, "claude", "codex"),
        (None, None, {"provider": "bogus"}, "claude", None),  # invalid [agent] degrades softly
        (None, None, {"clis": ["codex"], "default": "claude"}, "claude", "claude"),  # outside clis
    ],
)
def test_doctor_provider_answers(
    tmp_path, monkeypatch, primary, app_env, section, configured, declared
):
    """The configured provider follows the runtime's order: BOOLEY_PRIMARY_PROVIDER, booley.toml,
    BOOLEY_AGENT_APP. The declared one backs the spec drift check, so it is booley.toml only:
    env vars steer which backend runs, never what `booley init --seed` writes."""
    from booley.harness import doctor

    for name, value in (("BOOLEY_PRIMARY_PROVIDER", primary), ("BOOLEY_AGENT_APP", app_env)):
        if value:
            monkeypatch.setenv(name, value)
        else:
            monkeypatch.delenv(name, raising=False)
    audit = doctor.ProjectAudit(tmp_path, tmp_path / ".booley", {"agent": section}, "")

    # run_doctor_result reaches these only through its Docker and image phases.
    resolved = doctor._agent_audit(audit, None)
    assert (resolved.default_cli, doctor._declared_provider(audit)) == (configured, declared)
    assert resolved.allowed == (configured,)  # a refused [agent] audits the default alone


class TestCodexAuthStore:
    @pytest.mark.skipif(os.name != "posix", reason="POSIX mode validation")
    def test_run_auth_reports_unsafe_private_store(
        self, home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        project = home / "rtl"
        project.mkdir()
        issuance_invalidation.prepare(str(project.resolve()))
        issuance_invalidation.cancel(str(project.resolve()))
        booley_config = home / "config" / "booley"
        booley_config.chmod(0o755)
        args = SimpleNamespace(
            status=False, clear=False, app=auth_token.APP_CODEX, token_stdin=False
        )

        assert auth_cmd.run_auth(args, project) == 2

        captured = capsys.readouterr()
        assert "credential store" in captured.out
        assert str(booley_config) in captured.out
        assert "0755" in captured.out
        assert f"chmod 700 {booley_config}" in captured.out
        assert "Traceback" not in captured.out
        assert "Traceback" not in captured.err

    def test_interactive_codex_prompt_stores_key(self, home, monkeypatch, capsys):
        prompts: list[str] = []
        monkeypatch.setattr(auth_cmd.getpass, "getpass", lambda p: prompts.append(p) or _API_KEY)
        args = SimpleNamespace(
            status=False, clear=False, app=auth_token.APP_CODEX, token_stdin=False
        )

        assert auth_cmd.run_auth(args, None) == 0
        assert len(prompts) == 1
        assert auth_token.read_stored_token(auth_token.APP_CODEX) == _API_KEY
        assert "stored API key" in capsys.readouterr().out

    def test_store_rejects_invalid_credential(self, home, monkeypatch, capsys):
        assert _auth_stdin(monkeypatch, None, token="sk-proj-a b") == 1
        assert "whitespace" in capsys.readouterr().out
        assert auth_token.read_stored_token(auth_token.APP_CODEX) is None

    def test_store_outside_a_project_names_policy_and_future_pickup(
        self, home, monkeypatch, capsys
    ):
        assert _auth_stdin(monkeypatch, None) == 0

        output = capsys.readouterr().out
        assert " ".join(output.split()).count(UNKNOWN_SANDBOX_STEPS) == 1
        assert "codex Projects with auth=api_key use this stored credential." in output
        assert (
            "booley session up" in " ".join(output.split()) and "Reopen in Container" not in output
        )

    @pytest.mark.parametrize("clear", [False, True])
    def test_reseed_failure_keeps_the_store_change_but_fails(
        self, auth_project, monkeypatch, capsys, clear
    ):
        _auth_reseed_boundaries(auth_project, monkeypatch, "synthetic issuance failure")
        if clear:
            auth_token.store_token(_API_KEY, auth_token.APP_CODEX)
            rc = auth_cmd.run_auth(
                SimpleNamespace(clear=True, app=auth_token.APP_CODEX), auth_project
            )
        else:
            rc = _auth_stdin(monkeypatch, auth_project)

        output = " ".join(capsys.readouterr().out.split())
        assert rc == 1
        assert auth_token.read_stored_token(auth_token.APP_CODEX) == (
            None if clear else _API_KEY + "-replacement"
        )
        assert "synthetic issuance failure" in output
        assert ("credential was removed" if clear else "credential was stored") in output


@pytest.mark.parametrize(
    "payload,valid",
    [
        (
            {
                "tokens": {"access_token": "SYNTHETIC"},
                "OPENAI_API_KEY": None,
                "last_refresh": "ordinary metadata",
            },
            True,
        ),
        ({"OPENAI_API_KEY": "SYNTHETIC"}, False),
        ({"tokens": {"access_token": "SYNTHETIC"}, "OPENAI_API_KEY": "SYNTHETIC"}, False),
        ({}, False),
        ([], False),
    ],
)
def test_codex_explicit_subscription_classifies_native_shape(isolated_home, payload, valid):
    import json

    path = auth_token.subscription_creds_path("codex")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(payload))
    selected = auth_token.effective_credential("codex", "subscription")
    assert (selected is not None) == valid


def test_plan_repr_never_contains_credential(isolated_home, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "SYNTHETIC_SECRET")
    plan = auth_token.credential_plan("claude", "api_key")
    assert "SYNTHETIC_SECRET" not in repr(plan)
    assert plan.child_environment({"CLAUDE_CODE_OAUTH_TOKEN": "FORBIDDEN"}) == {
        "ANTHROPIC_API_KEY": "SYNTHETIC_SECRET"
    }


def test_codex_auth_link_replaces_legacy_copy_atomically(tmp_path, monkeypatch):
    from tests.conftest import require_symlinks

    require_symlinks(tmp_path)
    source = tmp_path / "source.json"
    destination = tmp_path / "auth.json"
    source.write_text('{"OPENAI_API_KEY":"NEW_SYNTHETIC"}')
    previous = b'{"OPENAI_API_KEY":"OLD_SYNTHETIC"}'
    destination.write_bytes(previous)

    def interrupted_replace(self, target):
        raise OSError("synthetic interrupted replace")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "replace", interrupted_replace)
        with pytest.raises(OSError, match="interrupted"):
            auth_token.link_codex_auth(source, destination, auth_token.VISITOR_AUTH)
    # An interrupted relink keeps the previous entry and leaves no stray link.
    assert destination.read_bytes() == previous
    assert sorted(path.name for path in tmp_path.iterdir()) == ["auth.json", "source.json"]

    auth_token.link_codex_auth(source, destination, auth_token.VISITOR_AUTH)
    assert destination.is_symlink()
    assert destination.resolve() == source.resolve()
    # A second call with the link in place changes nothing.
    auth_token.link_codex_auth(source, destination, auth_token.VISITOR_AUTH)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["auth.json", "source.json"]


def test_codex_subscription_plan_uses_cli_home(isolated_home, monkeypatch, tmp_path):
    default = auth_token.subscription_creds_path("codex")
    default.parent.mkdir(parents=True)
    default.write_text('{"tokens":{"access_token":"SYNTHETIC_LOGIN"}}')
    alternate = tmp_path / "alternate"
    alternate.mkdir()
    (alternate / "auth.json").write_text('{"OPENAI_API_KEY":"SYNTHETIC_KEY"}')
    monkeypatch.setenv("CODEX_HOME", str(alternate))
    assert auth_token.credential_plan("codex", "subscription").selected is None
    (alternate / "auth.json").write_text(default.read_text())
    plan = auth_token.credential_plan("codex", "subscription")
    assert plan.selected is not None
    assert plan.selected.source == str(alternate / "auth.json")
    assert (
        auth_token.subscription_creds_path("codex", home=tmp_path)
        == tmp_path / ".codex" / "auth.json"
    )


def _linked_auth(tmp_path, monkeypatch, *, data=True):
    from tests.harness.test_session_runtime import _linked_project

    root, linked = _linked_project(tmp_path, monkeypatch)
    if data:
        (linked / ".booley").mkdir()
    effects = []

    def effect(name, value=None):
        def call(*args, **kwargs):
            effects.append(name)
            return value

        return call

    # Tripwires: past the linked-checkout guard auth would mint on the host or reseed a
    # Sandbox, effects no external boundary of a linked worktree can stand in for.
    for name, value in [("_acquire", _TOKEN), ("_reseed_spec", True)]:
        monkeypatch.setattr(auth_cmd, name, effect(name, value))
    for name, value in [("store_token", tmp_path / "token"), ("clear_stored_token", True)]:
        monkeypatch.setattr(auth_token, name, effect(name, value))
    return root, linked, effects


@pytest.mark.parametrize("mode", ["mint", "token-stdin", "clear"])
@pytest.mark.parametrize(
    "selection",
    ["implicit-with-data", "implicit-without-data", "explicit-with-data", "explicit-without-data"],
)
def test_cli_linked_auth_refuses_before_required_guard(
    tmp_path, monkeypatch, capsys, selection, mode
):
    import sys

    _, linked, effects = _linked_auth(tmp_path, monkeypatch, data="without" not in selection)
    flags = {"mint": [], "token-stdin": ["--token-stdin"], "clear": ["--clear"]}[mode]
    argv = ["booley", "auth", *flags]
    if selection.startswith("explicit"):
        monkeypatch.chdir(tmp_path)
        argv = ["booley", "-C", str(linked), "auth", *flags]
    monkeypatch.setattr(sys, "argv", argv)
    result = tlr.main()
    text = capsys.readouterr().err
    assert (
        result == 2
        and not effects
        and "run from the Project Root" in text
        and "booley init" not in text
    ), "linked CLI auth must require Project Root before generic guards"


@pytest.mark.parametrize("repo", ["unrelated", "source-checkout"])
def test_cli_auth_from_non_project_linked_worktree_is_not_refused(
    tmp_path, monkeypatch, capsys, repo
):
    """Only a proven linked Project checkout refuses; other linked worktrees keep auth."""
    import sys

    _linked_auth(tmp_path, monkeypatch)
    main = tmp_path / "plain"
    git = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com"]
    run_bounded_child([*git, "init", str(main)], check=True)
    if repo == "source-checkout":
        (main / "pyproject.toml").write_text("[tool.booley]\nsource_checkout = true\n")
        run_bounded_child([*git, "-C", str(main), "add", "-A"], check=True)
    run_bounded_child(
        [*git, "-C", str(main), "commit", "--allow-empty", "-m", "initial"], check=True
    )
    linked = tmp_path / "plain-linked"
    run_bounded_child(
        [*git, "-C", str(main), "worktree", "add", "--detach", str(linked)], check=True
    )
    monkeypatch.chdir(linked)
    monkeypatch.setattr(sys, "argv", ["booley", "auth", "--cli", "codex", "--clear"])
    result = tlr.main()
    assert result == 0, capsys.readouterr().err


def test_linked_auth_status_preserves_selected_checkout(tmp_path, monkeypatch):
    _, linked, effects = _linked_auth(tmp_path, monkeypatch)
    selected = []
    # The report itself prints no root; recording the argument is the only witness.
    monkeypatch.setattr(
        auth_cmd, "_safe_report_status", lambda app, root: selected.append(root) or 0
    )
    assert auth_cmd.run_auth(SimpleNamespace(status=True), linked) == 0
    assert selected == [linked]
    assert not effects


def test_auth_from_project_subdirectory_retains_behavior(tmp_path, monkeypatch):
    root, _, effects = _linked_auth(tmp_path, monkeypatch)
    child = root / "rtl"
    child.mkdir()
    assert auth_cmd.run_auth(SimpleNamespace(status=False, clear=True, app="codex"), child) == 0
    assert effects == ["clear_stored_token", "_reseed_spec"]  # the tripwires of _linked_auth


def test_uninitialized_nested_checkout_is_not_adopted_as_ancestor_project(tmp_path, monkeypatch):
    from booley.runtime.project_discovery import discover_project_root

    root, _, _ = _linked_auth(tmp_path, monkeypatch)
    nested = root / "unrelated"
    nested.mkdir()
    run_bounded_child(["git", "init", str(nested)], check=True)
    assert discover_project_root(nested) == nested


@pytest.fixture
def auth_project(home, monkeypatch):
    from booley.runtime.booley_dir import reset_cache

    (home / "config").mkdir(mode=0o700)
    project = home / "project"
    data = project / ".booley"
    data.mkdir(parents=True)
    (data / "booley.toml").write_text('[agent]\nprovider="codex"\nauth="api_key"\n')
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("RTL_PROJECT_ROOT", raising=False)
    reset_cache()
    return project


def _auth_stdin(monkeypatch, project, app=auth_token.APP_CODEX, token=_API_KEY + "-replacement"):
    from io import StringIO

    monkeypatch.setattr(auth_cmd.sys, "stdin", StringIO(token + "\n"))
    return auth_cmd.run_auth(SimpleNamespace(token_stdin=True, app=app), project)


def _foreign_owner(monkeypatch, target):
    original = Path.stat

    def stat_path(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path == target:
            values = list(result)
            values[4] = os.getuid() + 1
            return os.stat_result(values)
        return result

    monkeypatch.setattr(Path, "stat", stat_path)


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership and mode admission")
class TestAuthStorePreflight:
    def test_unsafe_xdg_parent_preserves_credentials(self, auth_project, monkeypatch, capsys):
        token = auth_token.store_token(_TOKEN)
        previous = token.read_bytes()
        token.parent.parent.chmod(0o775)
        rc = _auth_stdin(monkeypatch, auth_project)
        assert token.read_bytes() == previous, "credential changed before permission preflight"
        assert rc == 2
        assert token.parent.parent.stat().st_mode & 0o777 == 0o775
        assert "chmod 700" in capsys.readouterr().out

    @pytest.mark.parametrize("kind", ["mode", "foreign"])
    def test_unsafe_booley_directory_stores_nothing(self, auth_project, monkeypatch, capsys, kind):
        token = auth_token.token_path()
        token.parent.mkdir(parents=True, mode=0o700)
        if kind == "mode":
            token.parent.chmod(0o755)
        else:
            _foreign_owner(monkeypatch, token.parent)
        rc = _auth_stdin(monkeypatch, auth_project)
        assert not token.exists(), "credential written into an unsafe directory"
        assert rc == 2
        if kind == "mode":
            assert token.parent.stat().st_mode & 0o777 == 0o755
        assert ("chmod 700" if kind == "mode" else "owned") in capsys.readouterr().out

    def test_foreign_project_data_preserves_credentials(self, auth_project, monkeypatch, capsys):
        token = auth_token.store_token(_TOKEN)
        previous = token.read_bytes()
        _foreign_owner(monkeypatch, auth_project / ".booley")
        rc = _auth_stdin(monkeypatch, auth_project)
        assert token.read_bytes() == previous, (
            "credential changed before Project data ownership preflight"
        )
        assert rc == 2
        assert "owned" in capsys.readouterr().out


# The shared Docker fake serves the License Relay check. Runtime reconciliation and the Git
# excludes are outside what these tests prove, so stand-ins replace them.
def _auth_sandbox_ports(project, monkeypatch):
    from booley.harness.setup import interactive

    # An empty Docker with the pinned image: the reseed finds no orphaned License Relay.
    install_fake_docker(
        project.parent / "docker-bin",
        monkeypatch,
        {},
        images={"sha256:" + "a" * 64: sandbox_image("sha256:" + "a" * 64)},
    )
    monkeypatch.setattr(
        session_runtime,
        "plan_stopped_headless_runtime_reconciliation",
        lambda *a: SimpleNamespace(pending=False),
    )
    monkeypatch.setattr(session_runtime, "reconcile_stopped_headless_runtime", lambda *a: False)
    monkeypatch.setattr(interactive, "git_excludes_pending", lambda *a: False)
    monkeypatch.setattr(interactive, "add_git_excludes", lambda *a: False)


def _auth_reseed_boundaries(project, monkeypatch, issue_error=None):
    from booley.harness import bootstrap, host_sidecars, image_lifecycle, init_cmd
    from booley.runtime import session_issuance
    from booley.runtime.image_lifecycle import Intent, LifecycleResult, Status

    bootstrap_calls = []
    captured = []

    def full_bootstrap(*args, **kwargs):
        bootstrap_calls.append(True)
        return bootstrap.BootstrapResult(Intent.CHECK, ())

    monkeypatch.setattr(bootstrap, "reconcile_bootstrap", full_bootstrap)
    monkeypatch.setattr(init_cmd, "reconcile_bootstrap", full_bootstrap)
    monkeypatch.setattr(
        host_sidecars, "reconcile_sidecars", lambda *a, **k: SimpleNamespace(findings=())
    )
    monkeypatch.setattr(image_lifecycle, "plan", lambda *a, **k: SimpleNamespace(steps=()))
    monkeypatch.setattr(
        image_lifecycle,
        "reconcile_planned",
        lambda *a, **k: LifecycleResult("synthetic-image", "sha256:" + "a" * 64, Status.CURRENT),
    )
    pdk = project.parent / "pdk"
    pdk.mkdir()
    monkeypatch.setattr(init_cmd.nangate_pdk, "is_ready", lambda: True)
    monkeypatch.setattr(init_cmd.nangate_pdk, "cache_root", lambda: pdk)
    # Image and keeper lookups run Docker; no shared fake covers issuance's Docker calls yet.
    monkeypatch.setattr(session_issuance, "_resolve_image_id", lambda _: "sha256:" + "a" * 64)
    monkeypatch.setattr(session_issuance, "_keeper_image_id", lambda _: "sha256:" + "a" * 64)
    monkeypatch.setattr(session_issuance, "_project_data_alias_capable", lambda *a: False)
    monkeypatch.setattr(session_issuance, "_pin_initialize_command", lambda *a: None)
    monkeypatch.setattr(session_issuance, "_seal_with_requirements", lambda *a: "synthetic-digest")
    issued = SimpleNamespace(license_profile=None, project_data_layout="legacy")
    monkeypatch.setattr(session_issuance, "_issuance", lambda *a, **k: issued)

    # Capture the fresh prepared spec the reseed would persist.
    def issue(_root, prepared, **kwargs):
        if issue_error:
            raise session_issuance.RuntimeSpecError(issue_error)
        captured.append(prepared)
        return issued

    monkeypatch.setattr(  # boundary: the real persist needs Docker and a signed stamp
        session_issuance, "_persist_prepared", issue
    )
    _auth_sandbox_ports(project, monkeypatch)
    return bootstrap_calls, captured


class TestAuthReseed:
    def test_auth_never_runs_full_bootstrap(self, auth_project, monkeypatch):
        calls, captured = _auth_reseed_boundaries(auth_project, monkeypatch)
        rc = _auth_stdin(monkeypatch, auth_project)
        assert not calls, "auth invoked full Host Bootstrap"
        assert rc == 0
        assert len(captured) == 1
        assert any(
            docker_mount_path(auth_token.token_path()) in mount
            for mount in captured[0].spec["mounts"]
        )
        assert captured[0].spec["remoteEnv"]["BOOLEY_PRIMARY_AUTH"] == "api_key"

    @pytest.mark.parametrize(
        ("agent", "expected"),
        [
            pytest.param(
                'default = "codex"\nauth = "subscription"',
                [
                    "This Project's codex auth policy 'subscription' does not use the stored "
                    "credential, so its agents will not use it.",
                    'to use it here: set [agent.auth] codex = "api_key" in booley.toml, '
                    "then run booley session refresh",
                ],
                id="subscription",
            ),
            pytest.param(
                'default = "codex"\nauth = "api_key"',
                ["This Project's codex auth policy 'api_key' uses the stored credential."],
                id="api_key",
            ),
            pytest.param(
                'default = "claude"\nauth = "subscription"',
                [
                    "This Project does not list codex in [agent] clis, so its agents will not "
                    "use the stored credential.",
                    "to use it here: add codex to [agent] clis, set [agent.auth] codex = "
                    '"api_key", then run booley session refresh',
                ],
                id="unlisted",
            ),
        ],
    )
    def test_codex_store_says_whether_the_project_uses_it(
        self, auth_project, isolated_home, monkeypatch, capsys, agent, expected
    ):
        (auth_project / ".booley" / "booley.toml").write_text(f"[agent]\n{agent}\n")
        codex_home = isolated_home / ".codex"
        codex_home.mkdir()
        (codex_home / "auth.json").write_bytes(b'{"tokens": {"access_token": "SYNTHETIC"}}')
        _auth_reseed_boundaries(auth_project, monkeypatch)

        rc = _auth_stdin(monkeypatch, auth_project, app=auth_token.APP_CODEX)

        output = " ".join(capsys.readouterr().out.split())
        assert rc == 0
        for text in expected:
            assert text in output
        assert "can no longer revoke" not in output

    def test_codex_store_reads_the_policy_of_the_trusted_booley_dir(
        self, auth_project, isolated_home, monkeypatch, capsys
    ):
        (auth_project / ".booley" / "booley.toml").write_text(
            '[agent]\ndefault = "codex"\nauth = "api_key"\n'
        )
        trusted = isolated_home / "trusted-data"
        trusted.mkdir()
        (trusted / "booley.toml").write_text('[agent]\ndefault = "codex"\nauth = "subscription"\n')
        monkeypatch.setenv("BOOLEY_DIR", str(trusted))
        _auth_reseed_boundaries(auth_project, monkeypatch)

        rc = _auth_stdin(monkeypatch, auth_project, app=auth_token.APP_CODEX)

        output = " ".join(capsys.readouterr().out.split())
        assert rc == 0
        assert "auth policy 'subscription' does not use the stored credential" in output
        assert "can no longer revoke" not in output

    def test_clear_never_runs_full_bootstrap(self, auth_project, monkeypatch, capsys):
        auth_token.store_token(_API_KEY, auth_token.APP_CODEX)
        calls, captured = _auth_reseed_boundaries(auth_project, monkeypatch)
        rc = auth_cmd.run_auth(SimpleNamespace(clear=True, app=auth_token.APP_CODEX), auth_project)
        assert not calls, "clear invoked full Host Bootstrap"
        assert rc == 0
        assert not auth_token.token_path(auth_token.APP_CODEX).exists()
        assert len(captured) == 1
        assert all(
            docker_mount_path(auth_token.token_path(auth_token.APP_CODEX)) not in mount
            for mount in captured[0].spec["mounts"]
        )
        assert "rebuild" in capsys.readouterr().out


class TestAuthStorageAdmission:
    def test_rewrite_keeps_bound_inode(self, home):
        path = auth_token.store_token(_TOKEN)
        inode = path.stat().st_ino
        path.chmod(0o644)
        auth_token.store_token(_TOKEN + "-new")
        assert path.stat().st_ino == inode
        assert path.read_text().strip() == _TOKEN + "-new"
        if os.name != "nt":
            assert path.stat().st_mode & 0o777 == 0o600

    @pytest.mark.parametrize("kind", ["symlink", "directory", "foreign"])
    def test_unsafe_token_target_preserves_existing_bytes(self, home, monkeypatch, kind):
        path = auth_token.store_token(_TOKEN)
        previous = path.read_bytes()
        if kind == "symlink":
            target = path.with_name("target")
            path.rename(target)
            path.symlink_to(target)
        elif kind == "directory":
            path.unlink()
            path.mkdir()
            target = path / "unmodified"
            target.write_bytes(previous)
        else:
            if os.name == "nt":
                pytest.skip("POSIX owner admission")
            target = path
            _foreign_owner(monkeypatch, path)
        with pytest.raises(auth_token.CredentialStoreError):
            auth_token.store_token(_TOKEN + "-new")
        assert target.read_bytes() == previous

    @pytest.mark.parametrize("relative", ["runtime", "runtime/session-specs"])
    def test_unsafe_project_storage_refuses_before_store(
        self, auth_project, monkeypatch, relative
    ):
        if os.name == "nt":
            pytest.skip("POSIX mode admission")
        token = auth_token.store_token(_TOKEN)
        previous = token.read_bytes()
        directory = token.parent / relative
        directory.mkdir(parents=True, mode=0o700)
        directory.chmod(0o755)
        assert _auth_stdin(monkeypatch, auth_project) == 2
        assert token.read_bytes() == previous

    def test_write_failure_is_plain_and_does_not_report_success(
        self, auth_project, monkeypatch, capsys
    ):
        original = auth_token.os.open

        def open_path(path, *args, **kwargs):
            if path == auth_token.token_path():
                raise PermissionError("synthetic credential write denied")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(auth_token.os, "open", open_path)
        assert _auth_stdin(monkeypatch, auth_project) != 0
        output = capsys.readouterr()
        assert "synthetic credential write denied" in output.out
        assert "[OK] stored" not in output.out
        assert "Traceback" not in output.out + output.err
        assert _TOKEN not in output.out + output.err

    @pytest.mark.parametrize("present", [False, True])
    def test_clear_outside_project(self, home, capsys, present):
        if present:
            auth_token.store_token(_API_KEY, auth_token.APP_CODEX)
        assert auth_cmd.run_auth(SimpleNamespace(clear=True, app=auth_token.APP_CODEX), None) == 0
        assert not auth_token.token_path(auth_token.APP_CODEX).exists()
        removed = "removed" if present else "no stored codex credential to remove"
        assert removed in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["directory", "foreign", "absent", "symlink"])
def test_auth_conditional_eda_lock_admission(auth_project, monkeypatch, kind):
    from booley.eda.provisioning import authority

    if kind == "foreign" and os.name == "nt":
        pytest.skip("POSIX ownership admission")
    (auth_project / ".booley" / "booley.toml").write_text(
        '[flows.fpga]\nenabled=true\n[eda.vivado]\nprovisioning="image"\n'
    )
    token = auth_token.store_token(_TOKEN)
    previous = token.read_bytes()
    authority.ensure_state_dir()
    lock = authority.state_dir() / "authority.lock"
    if kind == "symlink":
        target = lock.with_name("unchanged")
        target.write_text("untouched")
        lock.symlink_to(target)
        before = lock.lstat()
    elif kind == "directory":
        lock.mkdir()
    elif kind == "foreign":
        lock.write_text("unchanged")
        _foreign_owner(monkeypatch, lock)
    # Storage admission is under test; the reseed past it is stubbed (TestAuthReseed runs it).
    monkeypatch.setattr(auth_cmd, "_reseed_spec", Mock(return_value=True))
    rc = _auth_stdin(monkeypatch, auth_project)
    if kind == "absent":
        assert rc == 0
        assert not lock.exists()
    else:
        assert rc == 2
        assert token.read_bytes() == previous
        if kind == "foreign":
            assert lock.read_text() == "unchanged"
        elif kind == "symlink":
            assert lock.lstat() == before
            assert target.read_text() == "untouched"


def test_auth_no_eda_consumer_ignores_unrelated_authority(auth_project, monkeypatch):
    from booley.eda.provisioning import authority

    token = auth_token.store_token(_TOKEN)
    root = token.parent / "eda"
    root.mkdir(mode=0o700)
    lock = root / "authority.lock"
    lock.mkdir()
    monkeypatch.setattr(
        authority, "load_state", Mock(side_effect=AssertionError("no EDA consumer"))
    )
    # Storage admission is under test; the reseed past it is stubbed (TestAuthReseed runs it).
    monkeypatch.setattr(auth_cmd, "_reseed_spec", Mock(return_value=True))
    assert _auth_stdin(monkeypatch, auth_project) == 0
    assert lock.is_dir()


def test_claude_setup_token_path_is_removed_and_points_to_sandbox_signin(home, capsys):
    legacy_file = auth_token.config_dir() / "claude-oauth-token"
    legacy_file.parent.mkdir(parents=True, exist_ok=True)
    legacy_file.write_bytes(b"sk-ant-oat01-legacy\n")
    assert auth_token.read_stored_token(auth_token.APP_CLAUDE) is None
    assert auth_token.resolve_token(auth_token.APP_CLAUDE) is None

    with pytest.raises(ValueError, match="Sandbox"):
        auth_token.token_path(auth_token.APP_CLAUDE)
    with pytest.raises(ValueError, match="Sandbox"):
        auth_token.store_token(_TOKEN, auth_token.APP_CLAUDE)
    with pytest.raises(ValueError, match="Sandbox"):
        auth_token.clear_stored_token(auth_token.APP_CLAUDE)

    for args in (
        SimpleNamespace(status=False, clear=False, token_stdin=False, app=None),
        SimpleNamespace(status=False, clear=False, token_stdin=True, app="claude"),
        SimpleNamespace(status=False, clear=True, token_stdin=False, app="claude"),
    ):
        rc = auth_cmd.run_auth(args, None)
        out = capsys.readouterr().out
        assert rc == 1
        assert "Sign in to Claude" in out
        assert "booley auth --cli codex" in out
