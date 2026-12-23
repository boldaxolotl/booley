"""Tests for the ``[agent] auth`` policy: parsing, resolution, and enforcement.

The knob pins what bills; a missing value is ``subscription`` and ``auto`` is retired.
``subscription`` makes Booley scrub the API-key env vars from every agent
environment it controls (the Claude CLI's own prescribed remedy: "Unset
ANTHROPIC_API_KEY to use your claude.ai account instead"); ``api_key`` fails
loud in the backend health check when the key is absent, because the CLI would
otherwise silently fall back to — and bill — the subscription.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import anyio
import pytest

from booley.config import agent as bc
from booley.core.models import AgentCallParams
from booley.runtime import auth_token
from booley.runtime.agents._claude_backend import ClaudeSDKBackend
from booley.runtime.sandbox_spec import SandboxSpec
from tests.claude_cli_fake import record_sdk_options
from tests.harness.agent_auth_support import (
    credential_findings,
    install_agent_clis,
    pin_issued,
    pin_venue,
)
from tests.path_tool_fake import PathToolFake
from tests.runtime import test_session_issuance as issuance_fixtures
from tests.signin_text import SIGN_IN

_TOKEN = "sk-ant-oat01-abcdef123456"
_TRAFFIC_ENV = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
_TRAFFIC = "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"
_CLAUDE_LOGIN = '{"claudeAiOauth":{"accessToken":"SYNTHETIC"}}'
_BLANK = {"ANTHROPIC_API_KEY": ""}


docker = issuance_fixtures.docker
installed_host = issuance_fixtures.installed_host


@pytest.fixture
def clean_env(tmp_path, monkeypatch):
    """No auth-relevant env leaking in; HOME and config dir in a tmp tree."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "userhome"))
    (tmp_path / "userhome").mkdir()
    for var in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_WORKSPACE_ID",
        "OPENAI_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "BOOLEY_PRIMARY_AUTH",
        "BOOLEY_PRIMARY_PROVIDER",
        "BOOLEY_AGENT_CLIS",
        "BOOLEY_AGENT_APP",
        "BOOLEY_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


@pytest.fixture(autouse=True)
def _fresh_settings():
    bc.set_agent_settings(None)
    yield
    bc.set_agent_settings(None)


@pytest.mark.parametrize(
    ("agent", "expected"),
    [
        ({}, None),
        ({"auth": "subscription"}, "subscription"),
        ({"auth": "api_key"}, "api_key"),
        ({"primary_auth": "subscription"}, None),  # the retired alias is ignored
        (
            {"auth": {"claude": "subscription", "codex": "gateway"}},
            {"claude": "subscription", "codex": "gateway"},
        ),
    ],
)
def test_agent_section_auth(agent, expected):
    assert bc.parse_agent_section(agent).auth == expected


def test_misspelled_auth_is_rejected():
    # A typo must not silently bill a credential the project never chose.
    with pytest.raises(bc.BackendConfigError, match="subscripton"):
        bc.parse_agent_section({"auth": "subscripton"})


_BEARER_ENV = {"ANTHROPIC_AUTH_TOKEN": "SYNTHETIC_BEARER"}
_VISITOR = auth_token.VISITOR_AUTH
_STORED = {auth_token.ENV_VAR: _TOKEN}


@pytest.mark.parametrize(
    ("mode", "env", "setup", "expected"),
    [
        (_VISITOR, {}, "", _TRAFFIC_ENV),
        (_VISITOR, {_TRAFFIC: "0"}, "", {_TRAFFIC: "0"}),
        (
            "subscription",
            _BEARER_ENV,
            "login",
            {**_TRAFFIC_ENV, **_BLANK, "ANTHROPIC_AUTH_TOKEN": ""},
        ),
        ("api_key", {"ANTHROPIC_API_KEY": "sk-ant-api03-x"}, None, _TRAFFIC_ENV),
        (_VISITOR, _BEARER_ENV, None, _TRAFFIC_ENV),
        ("subscription", {auth_token.ENV_VAR: _TOKEN}, None, {**_TRAFFIC_ENV, **_BLANK}),
        (_VISITOR, {auth_token.ENV_VAR: "sk-ant-oat01-ambient"}, None, _TRAFFIC_ENV),
    ],
    ids=[
        "visitor-traffic-off",
        "visitor-ambient-traffic",
        "subscription-login",
        "api-key-no-token",
        "visitor-bearer",
        "subscription-exported-token",
        "visitor-ambient-token",
    ],
)
def test_claude_child_env_follows_the_policy(clean_env, monkeypatch, mode, env, setup, expected):
    """The env the Claude CLI receives: ``options.env`` only merges OVER the inherited env,
    so "unset" is an empty value."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if setup == "login":
        creds = auth_token.subscription_creds_path("claude")
        creds.parent.mkdir(parents=True, exist_ok=True)
        creds.write_text(_CLAUDE_LOGIN, encoding="utf-8")
    seen = record_sdk_options(monkeypatch)

    anyio.run(
        ClaudeSDKBackend(auth_mode=mode).call,
        AgentCallParams(prompt="p", model="claude-test", cwd=clean_env),
    )

    assert seen[0].env == expected


@pytest.mark.parametrize(
    ("backend", "mode", "env", "fragment"),
    [
        ("claude", auth_token.VISITOR_AUTH, {}, None),
        ("claude", "api_key", {}, "ANTHROPIC_API_KEY"),
        ("claude", "subscription", {}, "Sign in to Claude"),
        ("claude", "api_key", {"ANTHROPIC_API_KEY": "sk-ant-api03-x"}, None),
        ("codex", "api_key", {}, "OPENAI_API_KEY"),
        ("codex", "subscription", {}, "Sign in to Codex"),
        ("codex", auth_token.VISITOR_AUTH, {}, None),
    ],
)
def test_health_check_fails_loud_without_the_policy_credential(
    clean_env, monkeypatch, backend, mode, env, fragment
):
    from booley.runtime.agents import _codex_backend

    monkeypatch.delenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if backend == "codex":
        PathToolFake.install(clean_env / "bin", "codex", monkeypatch)
        checked = _codex_backend.CodexBackend(auth_mode=mode)
    else:
        checked = ClaudeSDKBackend(auth_mode=mode)

    warning = checked.health_check()

    if fragment is None:
        assert warning is None
    else:
        assert warning is not None and fragment in warning
    # The health check must not leak its probing into the process environment.
    assert "CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK" not in os.environ
    assert _TRAFFIC not in os.environ


def test_shell_env_file_under_subscription_carries_only_the_oauth_token(clean_env, monkeypatch):
    from booley.harness.sandbox import DockerRunner, DockerSandboxConfig

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-x")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-x")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _TOKEN)
    # Codex's stored credential IS an API key; under subscription it is not injected either.
    auth_token.store_token("sk-proj-stored", auth_token.APP_CODEX)
    root = clean_env / "project"
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (root / ".booley" / "config" / "booley.toml").write_text(
        '[agent]\nauth = "subscription"\n', encoding="utf-8"
    )
    runner = DockerRunner(DockerSandboxConfig(image="test-image", needs_network=False), root)

    argv = runner.ephemeral_argv(["true"], tty=False)

    try:
        body = Path(argv[argv.index("--env-file") + 1]).read_text(encoding="utf-8")
    finally:
        runner.cleanup_ephemeral()
    assert body == f"CLAUDE_CODE_OAUTH_TOKEN={_TOKEN}\n"


@pytest.mark.parametrize(
    ("inside", "policy", "env", "expected_note", "expected_pass"),
    [
        pytest.param(False, "subscription", {}, True, False, id="subscription"),
        pytest.param(
            True,
            auth_token.VISITOR_AUTH,
            {"BOOLEY_PRIMARY_AUTH": "auto"},
            False,
            True,
            id="visitor",
        ),
    ],
)
def test_doctor_grades_an_exported_key_under_the_policy(
    clean_env, monkeypatch, inside, policy, env, expected_note, expected_pass
):
    """Under subscription on the host, host Doctor defers to the Sandbox; visitor accepts the key."""

    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-x")
    pin_venue(monkeypatch, inside=inside)
    if inside:
        monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")  # a hand-written Claude Sandbox
    install_agent_clis(Path.home())

    # Only `booley host doctor` runs on the host: it defers a subscription sign-in.
    findings = credential_findings(
        clean_env / "project", {"agent": {"auth": policy}}, host=not inside
    )

    by_severity = {
        name: [f.message for f in findings if f.severity.value == name]
        for name in ("pass", "note", "warn", "fail")
    }
    assert by_severity["warn"] == []
    assert any("checked inside the Sandbox" in m for m in by_severity["note"]) == expected_note
    assert any("ANTHROPIC_API_KEY" in m for m in by_severity["pass"]) == expected_pass


def test_unconfigured_policy_is_subscription(clean_env, monkeypatch):
    from booley.harness import doctor_agent_credentials

    pin_venue(monkeypatch, inside=False)

    # private: no Doctor entry point passes a missing Project; tests/runtime/test_agent_app_auto.py
    # also pins this fallback.
    assert doctor_agent_credentials._agent_audit(None).policy("claude") == "subscription"
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "api_key")
    assert doctor_agent_credentials._agent_audit(None).policy("claude") == "api_key"


def _give_credentials(app, key, stored, login, monkeypatch):
    """Set up the exported key, stored/exported token and native login a matrix case names."""
    if key:
        monkeypatch.setenv(auth_token.API_KEY_ENV[app], "SYNTHETIC_API_KEY")
    if stored:
        if app == "claude":
            monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_STORED")
        else:
            auth_token.store_token("SYNTHETIC_STORED", app)
    if login:
        path = auth_token.subscription_creds_path(app)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = (
            {"claudeAiOauth": {"accessToken": "SYNTHETIC_LOGIN"}}
            if app == "claude"
            else {"tokens": {"access_token": "SYNTHETIC_LOGIN"}, "OPENAI_API_KEY": None}
        )
        path.write_text(json.dumps(payload))


@pytest.fixture
def sealed_host(installed_host):
    """The Docker fake a sealed preview needs."""


def _issue_spec(clean_env, app, policy) -> SandboxSpec:
    from booley.runtime.session import session_issuance

    root = clean_env / "project"
    project_data = root / ".booley"
    (project_data / "config").mkdir(parents=True, exist_ok=True)
    (root / ".devcontainer").mkdir()
    (project_data / "config" / "booley.toml").write_text(f'[agent]\nauth="{policy}"\n')
    # booley init writes this spec through Docker and VS Code; this is the sealed spec it issues.
    ask = session_issuance.IssuanceRequest(root, None, agent_app=app)
    return session_issuance.preview_issuance(ask).spec


@pytest.mark.parametrize("app", ["claude", "codex"])
@pytest.mark.parametrize("policy", ["subscription", "api_key"])
@pytest.mark.parametrize(
    "key,stored,login", [(bool(n & 4), bool(n & 2), bool(n & 1)) for n in range(8)]
)
@pytest.mark.usefixtures("sealed_host")
def test_issued_policy_matrix(clean_env, monkeypatch, app, policy, key, stored, login):
    """Issued env and seed mounts agree with the independent billing table."""
    _give_credentials(app, key, stored, login, monkeypatch)
    spec = _issue_spec(clean_env, app, policy)
    expected_keys = set()
    if key and policy != "subscription":
        expected_keys.add(auth_token.API_KEY_ENV[app])
    if stored and (
        (app == "claude" and policy == "subscription") or (app == "codex" and policy == "api_key")
    ):
        expected_keys.add(auth_token.CREDENTIALS[app].env_var)
    credential_keys = {"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY"}
    assert set(spec.forwarded_env_keys) & credential_keys == expected_keys
    assert not set(spec.env) & credential_keys
    assert spec.env["BOOLEY_PRIMARY_AUTH"] == policy
    assert "SYNTHETIC" not in json.dumps(spec.to_dict())
    mounts = "\n".join(mount.target for mount in spec.bind_mounts)
    assert ".claude-creds-seed.json" not in mounts
    assert ".codex-auth-seed.json" not in mounts
    assert ".claude-config-seed.json" not in mounts
    assert ".booley-oauth-token-seed" not in mounts
    assert (".booley-api-key-seed" in mounts) == (
        stored and app == "codex" and policy == "api_key"
    )


@pytest.mark.parametrize(
    ("policy", "exported", "forwarded"),
    [("api_key", True, True), ("subscription", True, False), ("api_key", False, False)],
    ids=["api_key", "subscription", "unset"],
)
@pytest.mark.usefixtures("sealed_host")
def test_workspace_id_is_forwarded_as_a_host_reference_only_under_api_key(
    clean_env, monkeypatch, policy, exported, forwarded
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "SYNTHETIC_KEY")
    if exported:
        monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", "wrkspc_SYNTHETIC")
    spec = _issue_spec(clean_env, "claude", policy)
    assert ("ANTHROPIC_WORKSPACE_ID" in spec.forwarded_env_keys) == forwarded
    assert "ANTHROPIC_WORKSPACE_ID" not in spec.env
    assert "wrkspc_SYNTHETIC" not in json.dumps(spec.to_dict())


@pytest.mark.parametrize(
    "value",
    ["wrkspc SYNTHETIC", "wrkspc_SYNTHETIC\n", "wrkspc:SYNTHETIC"],
    ids=["space", "newline", "colon"],
)
@pytest.mark.usefixtures("sealed_host")
def test_malformed_workspace_id_refuses_issuance_naming_it(clean_env, monkeypatch, value):
    from booley.runtime.session.session_issuance import RuntimeSpecError

    monkeypatch.setenv("ANTHROPIC_API_KEY", "SYNTHETIC_KEY")
    monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", value)
    with pytest.raises(RuntimeSpecError, match="ANTHROPIC_WORKSPACE_ID") as caught:
        _issue_spec(clean_env, "claude", "api_key")
    assert "SYNTHETIC" not in str(caught.value)


@pytest.mark.parametrize("app", ["claude", "codex"])
@pytest.mark.parametrize("policy", ["subscription", "api_key"])
@pytest.mark.parametrize(
    "key,stored,login", [(bool(n & 4), bool(n & 2), bool(n & 1)) for n in range(8)]
)
def test_reporting_policy_matrix(clean_env, monkeypatch, capsys, app, policy, key, stored, login):
    """Status exit/billing and Doctor grading share the actual selected credential."""
    import argparse

    from booley.harness import auth_cmd

    pin_issued(monkeypatch, f"claude={policy},codex={policy}")
    root = clean_env / "project"
    data = root / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "booley.toml").write_text(f'[agent]\nauth="{policy}"\n')
    _give_credentials(app, key, stored, login, monkeypatch)
    expected = (
        "api_key" if policy != "subscription" and (key or (app == "codex" and stored)) else None
    )
    if expected is None and policy != "api_key":
        expected = (
            "oauth_token" if app == "claude" and stored else "subscription" if login else None
        )
    code = auth_cmd.run_auth(argparse.Namespace(status=True, app=app), root)
    output = capsys.readouterr().out
    install_agent_clis(Path.home())
    # A [models] pin makes Codex fail when unusable, as Claude does when Codex is too (the
    # Sandbox offers both); only *app*'s findings are graded here.
    models = {"reviewer": "gpt-6.1-sol"} if app == "codex" else {}
    findings = [
        f
        for f in credential_findings(root, {"agent": {"auth": policy}, "models": models})
        if f.subject == app or (f.subject is None and app in f.message.lower())
    ]
    assert not [f for f in findings if f.check_id == "agent.credential-policy"], policy
    sink = {
        name: [f.message for f in findings if f.severity.value == name]
        for name in ("pass", "warn", "skip", "fail")
    }
    assert code == (0 if expected else 1)
    assert f"{app}: auth policy '{policy}'" in {x.split("  ", 2)[-1] for x in output.splitlines()}
    assert "SYNTHETIC" not in output + str(sink)
    assert bool(sink["fail"]) == (expected is None)
    assert any(" auth:" in message for message in sink["pass"]) == (expected is not None)
    if expected == "api_key":
        assert "bills per token" in output
    elif expected == "oauth_token":
        assert "bills against the subscription" in output
    elif expected == "subscription":
        assert "signed in inside the Sandbox" in output


_DEFERRED_NOTE = (
    "sign-in is checked inside the Sandbox — run `booley auth --status` in a Booley UI "
    "thread's terminal to check it (from a host shell: `booley session enter -- booley auth --status`)"
)


@pytest.mark.parametrize(
    ("app", "in_project", "broken", "notes", "code"),
    [
        pytest.param(
            None,
            True,
            False,
            [
                "claude: auth policy 'api_key'",
                f"codex: auth policy 'subscription'; {_DEFERRED_NOTE}",
            ],
            0,
            id="every-cli",
        ),
        pytest.param(
            "codex",
            True,
            False,
            [f"codex: auth policy 'subscription'; {_DEFERRED_NOTE}"],
            0,
            id="filter-codex",
        ),
        pytest.param(
            "claude", True, False, ["claude: auth policy 'api_key'"], 0, id="filter-claude"
        ),
        pytest.param(
            None,
            True,
            True,
            [
                "claude: auth policy 'api_key'",
                f"codex: auth policy 'subscription'; {_DEFERRED_NOTE}",
            ],
            0,
            id="one-cli-broken",
        ),
        pytest.param(
            None,
            False,
            False,
            [
                f"claude: auth policy 'subscription'; {_DEFERRED_NOTE}",
                f"codex: auth policy 'subscription'; {_DEFERRED_NOTE}",
            ],
            0,
            id="outside-project",
        ),
    ],
)
def test_auth_status_reports_each_project_cli_under_its_policy(
    clean_env, monkeypatch, capsys, app, in_project, broken, notes, code
):
    """In a Project `auth --status` reports every Agent CLI, Claude first, each under
    its own policy; `--cli` filters; one CLI's unplannable credential hides no other."""
    import argparse

    from booley.harness import auth_cmd
    from booley.presentation import colors

    monkeypatch.setattr(colors, "COLORS_ENABLED", False)
    root = clean_env / "project"
    data = root / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "booley.toml").write_text(
        '[agent.auth]\nclaude = "api_key"\ncodex = "subscription"\n', encoding="utf-8"
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "SYNTHETIC_API_KEY")
    if broken:
        monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", "bad:workspace")

    result = auth_cmd.run_auth(
        argparse.Namespace(status=True, app=app), root if in_project else None
    )

    captured = capsys.readouterr()
    lines = (captured.out + captured.err).splitlines()
    assert [line.split("  ", 2)[-1] for line in lines if "auth policy '" in line] == notes
    assert result == code
    if app == "codex":
        assert "claude:" not in captured.out + captured.err
    if broken:
        assert any(
            line.split("  ", 2)[-1].startswith("claude: ANTHROPIC_WORKSPACE_ID") for line in lines
        )


@pytest.mark.parametrize("stored", [False, True], ids=["env-key", "stored-key"])
@pytest.mark.parametrize(
    "toml",
    ['[agent]\nauth = "api_key"\n', '[agent.auth]\ncodex = "api_key"\n'],
    ids=["string-auth", "per-cli-auth"],
)
def test_auth_status_requested_cli_is_allowed_when_project_declares_none(
    clean_env, monkeypatch, capsys, toml, stored
):
    """With no ``[agent]`` CLI declared, ``--cli codex`` is the allowed set, as at issuance."""
    import argparse

    from booley.harness import auth_cmd

    pin_venue(monkeypatch, inside=False)
    root = clean_env / "project"
    data = root / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "booley.toml").write_text(toml)
    _give_credentials("codex", not stored, stored, False, monkeypatch)

    code = auth_cmd.run_auth(argparse.Namespace(status=True, app="codex"), root)

    rows = [ln.split("  ", 2)[-1] for ln in capsys.readouterr().out.splitlines() if "  " in ln]
    src = f"the stored API key at {clean_env / 'config' / 'booley' / 'openai-api-key'}"
    src = src if stored else "OPENAI_API_KEY (exported)"
    assert code == 0
    assert rows[0] == "codex: auth policy 'api_key'"
    assert rows[1:] == [f"codex: agents run on {src} (API key — bills per token)"]


def _row_clis(output: str) -> list[str]:
    """The Agent CLIs that ``booley auth --status`` rows name, in order, once each."""
    rows = (line.split("  ", 2)[-1] for line in output.splitlines())
    named = (row.split(":", 1)[0] for row in rows if ":" in row)
    return list(dict.fromkeys(cli for cli in named if cli in bc.AGENT_CLIS))


@pytest.mark.parametrize(
    ("venue", "in_project", "app", "clis", "error", "code"),
    [
        pytest.param("hand-written", True, None, ["claude"], None, 0, id="hand-written-claude"),
        pytest.param("auto", False, None, ["claude", "codex"], None, 0, id="auto-both"),
        pytest.param(
            "issued-gateway",
            False,
            None,
            ["claude", "codex"],
            None,
            0,
            id="issued-gateway-no-project",
        ),
        pytest.param(
            "hand-written",
            True,
            "codex",
            ["codex"],
            "codex: this Sandbox does not offer Codex",
            1,
            id="cli-not-offered",
        ),
    ],
)
def test_auth_status_lists_the_clis_the_sandbox_offers(
    clean_env, monkeypatch, capsys, venue, in_project, app, clis, error, code
):
    """`booley auth --status` reports each Agent CLI the Sandbox offers, each on its own
    rows; `--cli` naming one the Sandbox does not offer is an error."""
    import argparse

    from booley.config import agent_app
    from booley.harness import auth_cmd

    _give_credentials("claude", False, False, True, monkeypatch)
    if venue == "issued-gateway":
        pin_issued(monkeypatch, "claude=subscription,codex=gateway")
        monkeypatch.setenv("BOOLEY_GATEWAY_URL", "https://gw.example/v1")
        monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN", "SYNTHETIC_GW")
    else:
        pin_venue(monkeypatch, inside=True)
        monkeypatch.setenv("BOOLEY_AGENT_APP", "claude" if venue == "hand-written" else "auto")
    if venue == "auto":
        choice = agent_app.AgentAppChoice("claude", None, "both signed in", ("claude", "codex"))
        agent_app.record_path().write_bytes(agent_app.encode(choice))
    root = clean_env / "project"
    if in_project:
        (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
        (root / ".booley" / "config" / "booley.toml").write_bytes(
            b'[agent]\nauth = "subscription"\n'
        )

    result = auth_cmd.run_auth(
        argparse.Namespace(status=True, app=app), root if in_project else None
    )

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert _row_clis(output) == clis
    assert result == code
    if error is not None:
        assert error in output
    if venue == "issued-gateway":
        assert "codex: agents run on the gateway at https://gw.example/v1" in output


@pytest.mark.asyncio
@pytest.mark.parametrize("app", ["claude", "codex"])
@pytest.mark.parametrize("policy", ["auto", "subscription", "api_key"])
@pytest.mark.parametrize(
    "key,stored,login", [(bool(n & 4), bool(n & 2), bool(n & 1)) for n in range(8)]
)
async def test_registrar_and_child_policy_matrix(
    clean_env, monkeypatch, app, policy, key, stored, login
):
    """Registrar results and captured native child env cannot bypass pinned billing."""
    from booley.runtime.agents import _claude_backend
    from booley.runtime.session import incontainer_setup

    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", policy)
    pin_venue(monkeypatch, inside=False)
    _give_credentials(app, key, stored, login, monkeypatch)
    container = clean_env / "container-home"
    container.mkdir()
    mode = auth_token.VISITOR_AUTH if policy == "auto" else policy  # "auto" spells visitor
    token_allowed = (
        mode == auth_token.VISITOR_AUTH
        or (app == "claude" and policy == "subscription")
        or (app == "codex" and policy == "api_key")
    )
    if stored and token_allowed and app in auth_token.TOKEN_SEED_BASENAME:
        (container / auth_token.TOKEN_SEED_BASENAME[app]).write_text("SYNTHETIC_STORED")
    incontainer_setup.apply_stored_credential(app, container)
    if app == "claude":
        settings = container / ".claude" / "settings.json"
        persisted = json.loads(settings.read_text()).get("env", {}) if settings.exists() else {}
        # private: the matrix includes unusable credentials, where ClaudeSDKBackend.call refuses
        # before it builds the env.
        child = {**os.environ, **_claude_backend._claude_env_overrides(mode)}
        assert bool(persisted.get("CLAUDE_CODE_OAUTH_TOKEN")) == (stored and token_allowed)
    else:
        child = await _captured_codex_child(clean_env, monkeypatch, mode, key, stored, login)
        if child is None:
            return
        auth = container / ".codex" / "auth.json"
        assert auth.exists() == (token_allowed and (stored or key))
    assert bool(child.get(auth_token.API_KEY_ENV[app])) == (
        policy != "subscription" and (key or (app == "codex" and stored))
    )
    if app == "claude":
        assert bool(child.get("CLAUDE_CODE_OAUTH_TOKEN")) == (stored and token_allowed)


async def _captured_codex_child(root, monkeypatch, policy, key, stored, login):
    import asyncio

    from booley.runtime.agents import _codex_backend

    captured = {}

    async def spawn(*args, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    usable = (
        (key or stored) if policy == "api_key" else login if policy == "subscription" else True
    )
    params = AgentCallParams(prompt="p", model="gpt-5.5", cwd=str(root))
    # private: the shared fake codex runs only as a Sandbox with a nested home; this matrix pins
    # the host spawn.
    spawn_codex = _codex_backend._codex_spawn
    if not usable:
        with pytest.raises(ValueError, match="no usable credential"):
            await spawn_codex(["codex"], params, policy)
        return None
    await spawn_codex(["codex"], params, policy)
    return captured["env"] or dict(os.environ)


def test_malformed_or_unreadable_codex_login_never_establishes_subscription(
    clean_env, monkeypatch
):
    native = auth_token.subscription_creds_path("codex")
    native.parent.mkdir()
    native.write_text("not-json")
    assert auth_token.effective_credential("codex", "subscription") is None
    native.write_text('{"tokens":{"access_token":"SYNTHETIC"}}')
    original = Path.read_text

    def unreadable(path, *args, **kwargs):
        if path == native:
            raise PermissionError("synthetic read refusal")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    assert auth_token.effective_credential("codex", "subscription") is None


def _project_with_agent_section(root: Path, agent_toml: str) -> Path:
    project = root / "project"
    (project / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (project / ".booley" / "config" / "booley.toml").write_bytes(f"[agent]\n{agent_toml}".encode())
    return project


@pytest.mark.parametrize(
    ("agent_toml", "named"),
    [
        ('auth = "auto"\n', "auth = 'auto'"),
        ('[agent.auth]\ncodex = "auto"\n', "[agent.auth] codex = 'auto'"),
    ],
    ids=["string", "table"],
)
def test_retired_auto_auth_is_rejected_at_load(clean_env, agent_toml, named):
    project = _project_with_agent_section(clean_env, agent_toml)

    with pytest.raises(bc.BackendConfigError) as caught:
        bc.load_agent_settings(project)

    message = str(caught.value)
    assert named in message
    assert "is retired" in message
    assert 'set "subscription" or "api_key"' in message
    assert "booley init" in message


@pytest.mark.parametrize("inside", [False, True], ids=["host", "container"])
@pytest.mark.parametrize("auth_line", ["", 'auth = "visitor"\n'], ids=["missing", "visitor"])
def test_missing_or_visitor_auth_outside_a_hand_written_sandbox_bills_the_subscription(
    clean_env, monkeypatch, inside, auth_line
):
    """The host, a CI runner and a hand-made devcontainer have no env hand-off."""
    pin_venue(monkeypatch, inside=inside)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-exported-api-key")
    project = _project_with_agent_section(clean_env, auth_line)

    assert bc.load_agent_settings(project).auth_for("claude") == "subscription"


def test_auto_is_not_a_credential_policy():
    assert not auth_token.defers_to_cli("auto")
    assert auth_token.defers_to_cli(auth_token.VISITOR_AUTH)
    with pytest.raises(ValueError, match="invalid credential policy"):
        auth_token.allowed_credential_keys(auth_token.APP_CLAUDE, "auto")
    with pytest.raises(ValueError, match="retired"):
        bc.decode_cli_policies("claude=auto")
    # The retired value stays readable for the two readers that repair or report it.
    assert bc.parse_agent_section({"auth": "auto"}, keep_retired_auth=True).auth == "auto"
    assert bc.decode_cli_policies("claude=auto", legacy_auto=True) == {"claude": "auto"}
    # The visitor mode is written as ``auto`` on the wire older readers expect.
    assert bc.wire_auth(auth_token.VISITOR_AUTH) == "auto"
    assert bc.wire_auth("subscription") == "subscription"
    assert bc.encode_cli_policies({"claude": "visitor", "codex": "api_key"}) == (
        "claude=auto,codex=api_key"
    )


def test_auth_status_in_a_handwritten_sandbox_accepts_the_visitor_key(
    clean_env, monkeypatch, capsys
):
    """No Project, ``BOOLEY_PRIMARY_AUTH=auto`` and only an API key: the visitor mode runs on it."""
    import argparse

    from booley.harness import auth_cmd

    pin_venue(monkeypatch, inside=True)
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "auto")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-x")

    code = auth_cmd.run_auth(argparse.Namespace(status=True, app=None), None)

    assert code == 0
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("inside", "toml", "logins", "ext_toml", "expected_code", "expected", "forbidden"),
    [
        pytest.param(
            True,
            '[agent]\nauth = "subscription"\n',
            (),
            None,
            1,
            [SIGN_IN["claude"], SIGN_IN["codex"], "not signed in inside the Sandbox"],
            ["revoke"],
            id="sandbox-signed-out",
        ),
        pytest.param(
            True,
            '[agent]\nauth = "subscription"\n',
            ("claude", "codex"),
            None,
            0,
            ["claude: signed in inside the Sandbox", "codex: signed in inside the Sandbox"],
            ["revoke"],
            id="sandbox-signed-in",
        ),
        pytest.param(
            False,
            '[agent]\nauth = "subscription"\n',
            (),
            None,
            0,
            ["checked inside the Sandbox"],
            ["cannot authenticate", "revoke"],
            id="host-signed-out-defers",
        ),
        pytest.param(
            False,
            '[agent]\nauth = "subscription"\n',
            ("claude", "codex"),
            None,
            0,
            ["checked inside the Sandbox"],
            ["agents run on", "revoke"],
            id="host-signed-in-defers",
        ),
        pytest.param(
            False,
            '[agent]\nauth = "api_key"\n',
            (),
            '[agent]\nauth = "subscription"\n',
            0,
            ["claude: auth policy 'subscription'", "codex: auth policy 'subscription'"],
            ["api_key", "cannot authenticate"],
            id="host-external-booley-dir",
        ),
        pytest.param(
            False,
            '[agent.auth]\nclaude = "subscription"\ncodex = "api_key"\n',
            (),
            None,
            0,
            [
                "claude: auth policy 'subscription'; sign-in is checked inside the Sandbox",
                "codex: auth policy 'api_key'",
            ],
            [],
            id="host-mixed-api-key",
        ),
        pytest.param(
            False,
            '[agent.auth]\nclaude = "subscription"\ncodex = "gateway"\n',
            ("codex",),
            None,
            0,
            [
                "claude: auth policy 'subscription'; sign-in is checked inside the Sandbox",
                "auth policy 'gateway' applies inside a Sandbox only; showing 'subscription'",
            ],
            [],
            id="host-mixed-gateway",
        ),
    ],
)
def test_auth_status_sandbox_login(
    clean_env,
    monkeypatch,
    capsys,
    inside,
    toml,
    logins,
    ext_toml,
    expected_code,
    expected,
    forbidden,
):
    """AC3: booley auth --status reports in-Sandbox state inside the Sandbox and defers on the host."""
    import argparse

    from booley.harness import auth_cmd

    if inside:
        pin_issued(monkeypatch)
    else:
        pin_venue(monkeypatch, inside=False)
    for app in logins:
        _give_credentials(app, False, False, True, monkeypatch)
    root = clean_env / "project"
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (root / ".booley" / "config" / "booley.toml").write_bytes(toml.encode("utf-8"))
    if ext_toml is not None:
        ext = clean_env / "ext-booley"
        (ext / "config").mkdir(parents=True)
        (ext / "config" / "booley.toml").write_bytes(ext_toml.encode("utf-8"))
        monkeypatch.setenv("BOOLEY_DIR", str(ext))

    code = auth_cmd.run_auth(argparse.Namespace(status=True, app=None), root)

    output = capsys.readouterr().out
    assert code == expected_code
    for text in expected:
        assert text in output
    for text in forbidden:
        assert text not in output


def test_auth_status_in_sandbox_mounted_booley_dir(clean_env, monkeypatch, capsys):
    """In-Sandbox BOOLEY_DIR bypasses host mount checks and grades in-Sandbox sign-in."""
    import argparse

    from booley.harness import auth_cmd

    pin_issued(monkeypatch)
    root = clean_env / "project"
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (root / ".booley" / "config" / "booley.toml").write_bytes(b'[agent]\nauth = "api_key"\n')
    mounted = root / "mounted-booley"
    (mounted / "config").mkdir(parents=True)
    (mounted / "config" / "booley.toml").write_bytes(b'[agent]\nauth = "subscription"\n')
    monkeypatch.setenv("BOOLEY_DIR", str(mounted))
    code = auth_cmd.run_auth(argparse.Namespace(status=True, app=None), root)
    output = capsys.readouterr().out
    assert code == 1
    assert "Sign in to Claude" in output
    assert "revoke" not in output


def test_auth_status_host_external_booley_dir_expands_tilde_and_rejects_retired(
    clean_env, monkeypatch, capsys
):
    """Host auth --status expands ~ and surfaces retired-layout errors."""
    import argparse

    from booley.core.booley_layout import BooleyLayoutError
    from booley.harness import auth_cmd

    pin_venue(monkeypatch, inside=False)
    root = clean_env / "project"
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (root / ".booley" / "config" / "booley.toml").write_bytes(b'[agent]\nauth = "api_key"\n')
    home = clean_env / "home"
    ext = home / "ext-booley"
    (ext / "config").mkdir(parents=True)
    (ext / "config" / "booley.toml").write_bytes(b'[agent]\nauth = "subscription"\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    # Tilde-prefixed external BOOLEY_DIR must still be expanded and read.
    monkeypatch.setenv("BOOLEY_DIR", "~/ext-booley")
    code = auth_cmd.run_auth(argparse.Namespace(status=True, app=None), root)
    output = capsys.readouterr().out
    assert code == 0
    assert "claude: auth policy 'subscription'" in output
    assert "api_key" not in output

    # An external BOOLEY_DIR setting [project].dir must raise instead of falling back to local .booley.
    invalid = clean_env / "legacy" / "state"
    (invalid / "config").mkdir(parents=True)
    (invalid / "config" / "booley.toml").write_bytes(b'[project]\ndir = "state"\n')
    monkeypatch.setenv("BOOLEY_DIR", str(invalid))
    with pytest.raises(BooleyLayoutError):
        auth_cmd.run_auth(argparse.Namespace(status=True, app=None), root)


@pytest.mark.parametrize(
    ("record", "toml", "env", "app", "expected_code", "expected", "forbidden"),
    [
        pytest.param(
            "claude=subscription,codex=subscription",
            '[agent.auth]\nclaude = "subscription"\ncodex = "api_key"\n',
            {"OPENAI_API_KEY": "SYNTHETIC_API_KEY"},
            None,
            1,
            [
                "codex: auth policy 'subscription'",
                "not signed in inside the Sandbox",
                "codex: booley.toml declares [agent.auth] 'api_key', "
                "but this Sandbox was issued with 'subscription'",
                "booley session refresh",
            ],
            ["bills per token", "claude: booley.toml declares"],
            id="drifted-api-key-repro",
        ),
        pytest.param(
            "claude=api_key,codex=api_key",
            "# omitted [agent] declares subscription\n",
            {"OPENAI_API_KEY": "SYNTHETIC_API_KEY"},
            None,
            0,
            [
                "codex: auth policy 'api_key'",
                "OPENAI_API_KEY",
                "claude: booley.toml declares [agent.auth] 'subscription', "
                "but this Sandbox was issued with 'api_key'",
                "codex: booley.toml declares [agent.auth] 'subscription', "
                "but this Sandbox was issued with 'api_key'",
                "booley session refresh",
            ],
            ["not signed in inside the Sandbox"],
            id="drifted-deleted-agent",
        ),
        pytest.param(
            "claude=subscription,codex=subscription",
            '[agent.auth]\nclaude = "subscription"\ncodex = "gateway"\n',
            {"BOOLEY_GATEWAY_URL": "https://gw.example/v1", "BOOLEY_GATEWAY_TOKEN": "tok"},
            None,
            1,
            [
                "codex: auth policy 'subscription'",
                "not signed in inside the Sandbox",
                "codex: booley.toml declares [agent.auth] 'gateway', "
                "but this Sandbox was issued with 'subscription'",
                "booley session refresh",
            ],
            ["agents run on the gateway", "claude: booley.toml declares"],
            id="drifted-gateway",
        ),
        pytest.param(
            "claude=subscription,codex=subscription",
            '[agent]\nauth = "api_key"\n',
            {"OPENAI_API_KEY": "SYNTHETIC_API_KEY"},
            "codex",
            1,
            [
                "codex: auth policy 'subscription'",
                "codex: booley.toml declares [agent.auth] 'api_key', "
                "but this Sandbox was issued with 'subscription'",
                "booley session refresh",
            ],
            ["claude:"],
            id="drifted-filtered-codex",
        ),
        pytest.param(
            None,
            '[agent]\nauth = "subscription"\n',
            {
                "BOOLEY_AGENT_APP": "codex",
                "BOOLEY_PRIMARY_AUTH": "api_key",
                "OPENAI_API_KEY": "SYNTHETIC_API_KEY",
            },
            None,
            0,
            ["codex: auth policy 'api_key'", "OPENAI_API_KEY"],
            ["booley session refresh", "not signed in inside the Sandbox"],
            id="hand-written-env-handoff",
        ),
    ],
)
def test_auth_status_in_sandbox_drifted_and_handoff(
    clean_env, monkeypatch, capsys, record, toml, env, app, expected_code, expected, forbidden
):
    """In-Sandbox auth --status grades under the issued/hand-off policy and warns on drift."""
    import argparse

    from booley.harness import auth_cmd

    if record is None:
        pin_venue(monkeypatch, inside=True)
    else:
        pin_issued(monkeypatch, record)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    root = clean_env / "project"
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (root / ".booley" / "config" / "booley.toml").write_bytes(toml.encode("utf-8"))
    code = auth_cmd.run_auth(argparse.Namespace(status=True, app=app), root)
    output = capsys.readouterr().out
    assert code == expected_code
    assert all(text in output for text in expected)
    assert all(text not in output for text in forbidden)


@pytest.mark.parametrize(
    ("inside", "record", "toml", "env", "expected_code", "expected"),
    [
        pytest.param(
            True,
            "claude=subscription,codex=subscription",
            '[agent]\nauth = "subscription"\n',
            {},
            1,
            ["claude: auth policy 'subscription'"],
            id="sandbox-matching-subscription",
        ),
        pytest.param(
            True,
            "claude=api_key,codex=api_key",
            '[agent]\nauth = "api_key"\n',
            {"OPENAI_API_KEY": "SYNTHETIC_API_KEY"},
            0,
            ["codex: auth policy 'api_key'", "OPENAI_API_KEY"],
            id="sandbox-matching-api-key",
        ),
        pytest.param(
            False,
            "claude=api_key,codex=api_key",
            '[agent]\nauth = "subscription"\n',
            {},
            0,
            ["checked inside the Sandbox"],
            id="host-ignores-ambient-record",
        ),
    ],
)
def test_auth_status_matching_and_host_no_drift(
    clean_env, monkeypatch, capsys, inside, record, toml, env, expected_code, expected
):
    """Matching Sandbox policies and host runs emit no issued-Sandbox drift warning."""
    import argparse

    from booley.harness import auth_cmd

    if inside:
        pin_issued(monkeypatch, record)
    else:
        pin_venue(monkeypatch, inside=False)
        monkeypatch.setenv("BOOLEY_AGENT_CLIS", record)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    root = clean_env / "project"
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (root / ".booley" / "config" / "booley.toml").write_bytes(toml.encode("utf-8"))
    code = auth_cmd.run_auth(argparse.Namespace(status=True, app=None), root)
    output = capsys.readouterr().out
    assert code == expected_code
    assert all(text in output for text in expected)
    assert "booley session refresh" not in output
