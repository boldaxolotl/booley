"""Doctor audits the credential of Claude and of each Agent CLI a ``[models]`` entry runs on."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import tomlkit

from booley.audit.diagnostic_results import DiagnosticFinding, Severity
from booley.runtime import auth_token
from tests.gateway_command_support import write_token_command
from tests.harness.agent_auth_support import install_agent_clis, pin_venue
from tests.harness.doctor_environment_support import patch_doctor_environment
from tests.harness.doctor_run_support import run_doctor, write_project

_CLAUDE_LOGIN = {
    "claudeAiOauth": {"accessToken": "a", "refreshToken": "r", "expiresAt": 4102444800000}
}
_CODEX_LOGIN = {"tokens": {"access_token": "a", "refresh_token": "r"}}


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """A host Project with no credentials in the environment or on disk, both CLIs installed."""
    patch_doctor_environment(monkeypatch, tmp_path, write_project(tmp_path))
    home = Path.home()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    ambient = "CLAUDE_CODE_OAUTH_TOKEN CODEX_HOME BOOLEY_PRIMARY_PROVIDER BOOLEY_PRIMARY_AUTH"
    for name in (*auth_token.CREDENTIAL_ENV_KEYS, *ambient.split(), "BOOLEY_AGENT_CLIS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("BOOLEY_AGENT_APP", raising=False)
    pin_venue(monkeypatch, inside=False)
    install_agent_clis(home)
    return home


def _login(home: Path, cli: str) -> None:
    """Leave *cli*'s refreshing login file on the host."""
    path, content = {
        "claude": (home / ".claude/.credentials.json", _CLAUDE_LOGIN),
        "codex": (home / ".codex/auth.json", _CODEX_LOGIN),
    }[cli]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content), encoding="utf-8")


def _findings(tmp_path, models=None, features=None, **agent) -> list[DiagnosticFinding]:
    """Run the whole Doctor on a Project whose ``[agent]`` is *agent*; return its findings.

    *models* is the Project's ``[models]`` table (Specialist -> model pins).
    """
    path = tmp_path / ".booley" / "booley.toml"
    document = tomlkit.parse(path.read_bytes().decode("utf-8"))
    document["agent"] = agent
    if models is not None:
        document["models"] = models
    if features is not None:
        document["features"] = features
    path.write_bytes(tomlkit.dumps(document).encode("utf-8"))
    return list(run_doctor(tmp_path).findings)


_PIN = "agent.credential-policy"
_REINIT = "or re-run booley init"


def _pin_fails(findings: list[DiagnosticFinding]) -> list[DiagnosticFinding]:
    return [f for f in findings if f.check_id == _PIN and f.severity is Severity.FAIL]


def _without_pin(findings: list[DiagnosticFinding]) -> list[DiagnosticFinding]:
    return [f for f in findings if f.check_id != _PIN]


def _record_visitor(monkeypatch, cli: str) -> None:
    """Record the visitor mode the way a hand-written Sandbox does, so it is honoured."""
    pin_venue(monkeypatch, inside=True)
    monkeypatch.setenv("BOOLEY_AGENT_APP", cli)


def _agent_fails(findings):
    """The FAILs of the agent credential checks; a whole run has FAILs of other sections too."""
    return [f for f in findings if f.severity is Severity.FAIL and "agent." in str(f.check_id)]


def _with_id(findings, check_id: str, subject: str) -> list[DiagnosticFinding]:
    return [f for f in findings if (f.check_id, f.subject) == (check_id, subject)]


# A [models] list entry on Codex makes Doctor audit Codex without requiring it; a string
# pin requires it.
_LISTED_CODEX = {"reviewer": ["claude-opus-5-5", "gpt-5"]}
_PINNED_CODEX = {"reviewer": "gpt-5"}


@pytest.mark.parametrize(
    ("codex_auth", "models", "severity"),
    [
        # Under subscription inside the Sandbox every audited CLI fails when signed out.
        ("subscription", _LISTED_CODEX, Severity.FAIL),
        ("api_key", _LISTED_CODEX, Severity.WARN),
        # A non-default CLI that a [models] pin runs a Specialist on FAILs under every policy.
        ("subscription", _PINNED_CODEX, Severity.FAIL),
        ("api_key", _PINNED_CODEX, Severity.FAIL),
        # Guard: a pin on the default CLI leaves an api_key secondary CLI at its WARN.
        (
            "api_key",
            {"reviewer": "claude-sonnet-5-5", "coverage_analyst": ["claude-opus-5-5", "gpt-5"]},
            Severity.WARN,
        ),
    ],
    ids=["subscription", "api-key", "pinned-subscription", "pinned-api-key", "pin-on-default"],
)
def test_other_allowed_cli_missing_credentials(
    home, tmp_path, monkeypatch, codex_auth, models, severity
):
    pin_venue(monkeypatch, inside=True)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-x")
    auth = {"claude": "subscription", "codex": codex_auth}

    findings = _without_pin(_findings(tmp_path, models=models, auth=auth))

    (missing,) = _with_id(findings, "agent.credential-missing", "codex")
    assert missing.severity is severity
    assert auth_token.missing_credential_fix("codex", codex_auth) in missing.fix
    assert ("Sign in to Codex" in missing.fix) == (codex_auth == "subscription")
    assert [f for f in _agent_fails(findings) if f is not missing] == []
    assert not _with_id(findings, "agent.rotation-risk", "codex")


@pytest.mark.parametrize(
    ("models", "severity"), [(_PINNED_CODEX, Severity.FAIL), (_LISTED_CODEX, Severity.WARN)]
)
def test_specialist_pinned_gateway_codex_grades_like_default(
    home, tmp_path, monkeypatch, models, severity
):
    """A pinned Codex fails on a token-command error as the default CLI does; unpinned it warns."""
    command, _ = write_token_command(tmp_path, [], stderr="no token yet\n", exit_code=1)
    pin_venue(monkeypatch, inside=True)
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "gateway")
    monkeypatch.setenv("BOOLEY_GATEWAY_URL", "https://gateway.example/v1")
    monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN_COMMAND", command)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-x")

    findings = _findings(tmp_path, models=models)

    (missing,) = _with_id(findings, "agent.credential-missing", "codex")
    assert missing.severity is severity
    assert "BOOLEY_GATEWAY_TOKEN_COMMAND exited 1" in missing.message


def test_default_cli_missing_credentials_fail(home, tmp_path, monkeypatch):
    pin_venue(monkeypatch, inside=True)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    findings = _findings(
        tmp_path, models=_LISTED_CODEX, auth={"claude": "subscription", "codex": "api_key"}
    )

    (missing,) = _with_id(findings, "agent.credential-missing", "claude")
    assert missing.severity is Severity.FAIL
    assert any(f.message.startswith("Codex auth:") for f in findings)


@pytest.mark.parametrize(
    ("auth", "severity", "policy"),
    [
        ("subscription", Severity.FAIL, "subscription"),
        (None, Severity.FAIL, "subscription"),
        (auth_token.VISITOR_AUTH, Severity.WARN, auth_token.VISITOR_AUTH),
    ],
)
def test_default_cli_missing_credential_carries_login_fix(
    home, tmp_path, monkeypatch, auth, severity, policy
):
    pin_venue(monkeypatch, inside=True)
    if auth == auth_token.VISITOR_AUTH:
        _record_visitor(monkeypatch, "claude")
    findings = _findings(tmp_path, **({"auth": auth} if auth else {}))

    (missing,) = _with_id(findings, "agent.credential-missing", "claude")
    assert missing.severity is severity
    assert missing.fix == auth_token.missing_credential_fix("claude", policy)
    if policy == "subscription":
        assert "Sign in to Claude" in missing.fix
    else:
        assert missing.fix == "run claude and use /login"


def test_codex_is_not_audited_without_a_models_entry(home, tmp_path, monkeypatch):
    """Codex's login is present and installed, yet no [models] entry runs on it: unaudited."""
    _login(home, "claude")
    _login(home, "codex")
    _record_visitor(monkeypatch, "claude")
    findings = _without_pin(_findings(tmp_path, auth=auth_token.VISITOR_AUTH))

    rows = [f for f in findings if f.message.startswith(("Claude Code auth:", "Codex auth:"))]
    assert [(f.severity.name, f.check_id, f.message, f.fix) for f in rows] == [
        ("PASS", None, f"Claude Code auth: {home / '.claude/.credentials.json'}", "")
    ]
    assert not [f for f in findings if f.check_id == "agent.rotation-risk"]
    agent_rows = [f for f in findings if (f.check_id or "").startswith("agent.")]
    assert {f.subject for f in agent_rows} <= {None, "claude"}


_RETIRED = "auth 'auto' is retired"
_NOT_SET = "auth is not set"
_TABLE = "with an [agent.auth] table that "


@pytest.mark.parametrize(
    ("agent", "models", "logins", "env", "expected"),
    [
        (
            {},
            None,
            [],
            {"ANTHROPIC_API_KEY": "sk-ant-api03-x"},
            [("claude", _NOT_SET, "api_key", 'set auth = "api_key" under [agent]')],
        ),
        (
            {"auth": "auto"},
            _LISTED_CODEX,
            ["claude"],
            {"OPENAI_API_KEY": "sk-test"},
            [
                ("claude", _RETIRED, "subscription", _TABLE + 'sets claude = "subscription"'),
                ("codex", _RETIRED, "api_key", _TABLE + 'sets codex = "api_key"'),
            ],
        ),
        (
            {"auth": {"claude": "subscription"}},
            _LISTED_CODEX,
            ["claude"],
            {"OPENAI_API_KEY": "sk-test"},
            [("codex", _NOT_SET, "api_key", 'set codex = "api_key" under [agent.auth]')],
        ),
        (
            {"auth": {"claude": "subscription", "codex": "auto"}},
            _LISTED_CODEX,
            ["codex"],
            {},
            [("codex", _RETIRED, "subscription", 'set codex = "subscription" under [agent.auth]')],
        ),
    ],
    ids=["missing-string", "auto-string", "missing-table", "auto-table"],
)
def test_unrecorded_auth_fails_with_detected_value(
    home, tmp_path, monkeypatch, agent, models, logins, env, expected
):
    for cli in logins:
        _login(home, cli)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    fails = _pin_fails(_findings(tmp_path, models=models, **agent))

    assert [(f.subject, f.message) for f in fails] == [
        (cli, f"{cli}: booley.toml [agent] {state}; detected: {value}")
        for cli, state, value, _fragment in expected
    ]
    for fail, (_cli, _state, _value, fragment) in zip(fails, expected, strict=True):
        assert fragment in fail.fix
        assert fail.fix.endswith(_REINIT)


def test_recorded_subscription_passes_with_an_exported_api_key(home, tmp_path, monkeypatch):
    _login(home, "claude")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-x")

    recorded = _findings(tmp_path, auth="subscription")
    unrecorded = _findings(tmp_path)

    assert _agent_fails(recorded) == []
    assert [f.message.rsplit("; ", 1)[-1] for f in _pin_fails(unrecorded)] == [
        "detected: subscription"
    ]


_VISITOR_STATE = "'visitor' applies only in a Sandbox set up by hand"


@pytest.mark.parametrize(
    ("inside", "env", "auth", "failed", "state"),
    [
        (True, {}, {}, ["claude", "codex"], "is not set"),
        (True, {"BOOLEY_PRIMARY_AUTH": "api_key"}, {}, ["claude", "codex"], "is not set"),
        (True, {}, {"auth": "visitor"}, [], ""),
        (
            True,
            {"BOOLEY_AGENT_CLIS": "codex=subscription,claude=subscription"},
            {"auth": "visitor"},
            ["claude", "codex"],
            _VISITOR_STATE,
        ),
        (False, {}, {"auth": "visitor"}, ["claude", "codex"], _VISITOR_STATE),
    ],
    ids=[
        "hand-written-missing",
        "hand-written-api-key",
        "hand-written-visitor",
        "issued-visitor",
        "host-visitor",
    ],
)
def test_auth_check_accepts_visitor_only_in_a_hand_written_sandbox(
    home, tmp_path, monkeypatch, inside, env, auth, failed, state
):
    """Only a recorded ``visitor`` in a hand-written Sandbox passes; a missing ``auth`` fails."""
    pin_venue(monkeypatch, inside=inside)
    for name, value in {"BOOLEY_AGENT_APP": "codex", "BOOLEY_AGENT_CLIS": "", **env}.items():
        monkeypatch.setenv(name, value)

    findings = _findings(tmp_path, models=_LISTED_CODEX, **auth)

    assert [f.message for f in _pin_fails(findings)] == [
        f"{cli}: booley.toml [agent] auth {state}; detected: subscription" for cli in failed
    ]
    assert not [f for f in findings if "visitor mode" in f.message]


_BOTH = ["claude", "codex"]


def _project(tmp_path, agent):
    from booley.harness import doctor

    return doctor.ProjectAudit(tmp_path, tmp_path / ".booley", {"agent": agent}, "")


def test_codex_on_the_gateway_never_gateways_claude(tmp_path, monkeypatch):
    from booley.config.agent_app import AgentAppChoice
    from booley.harness import doctor_agent_credentials

    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "gateway")
    pin_venue(monkeypatch, inside=True)
    agent = {"auth": {"claude": "subscription", "codex": "gateway"}}
    choice = AgentAppChoice("claude", None, "only Claude is logged in", ("claude",))

    audit = doctor_agent_credentials._agent_audit(_project(tmp_path, agent), choice)

    assert audit.allowed == ("claude",)
    assert audit.policy("claude") == "subscription"


@pytest.mark.parametrize(
    "models",
    [{"reviewer": " gpt-6.1-sol "}, {"reviewer": [" gpt-6.1-sol "]}],
    ids=["string", "list"],
)
def test_padded_models_entry_audits_its_cli(tmp_path, models):
    """A padded ``[models]`` entry loads stripped, so Doctor audits the CLI it runs on."""
    from booley.harness import doctor, doctor_agent_credentials

    project = doctor.ProjectAudit(tmp_path, tmp_path / ".booley", {"models": models}, "")

    assert doctor_agent_credentials._agent_audit(project, None).allowed == ("claude", "codex")


def test_auto_choice_does_not_undo_a_refused_agent_table(tmp_path, monkeypatch):
    from booley.config.agent_app import AgentAppChoice
    from booley.harness import doctor_agent_credentials

    monkeypatch.delenv("BOOLEY_PRIMARY_AUTH", raising=False)
    pin_venue(monkeypatch, inside=False)
    agent = {"provider": "bogus", "auth": "api_key"}
    choice = AgentAppChoice("claude", None, "both logged in", tuple(_BOTH))

    audit = doctor_agent_credentials._agent_audit(_project(tmp_path, agent), choice)

    assert audit.policy("claude") == "subscription"


_GW_ENV = {"BOOLEY_GATEWAY_URL": "https://gw.example/v1", "BOOLEY_GATEWAY_TOKEN": "SYNTHETIC_GW"}


_SUBSCRIPTION = {"auth": "subscription"}
_BOTH_PINNED = {"reviewer": "gpt-5", "coverage_analyst": "gpt-5"}


@pytest.mark.parametrize(
    ("agent", "models", "logins", "env", "expected_fail", "expected_pass"),
    [
        pytest.param(
            _SUBSCRIPTION,
            None,
            [],
            {},
            [("claude", "Sign in to Claude")],
            [],
            id="claude-signed-out",
        ),
        pytest.param(
            _SUBSCRIPTION,
            _BOTH_PINNED,
            [],
            {},
            [("claude", "Sign in to Claude"), ("codex", "Sign in to Codex")],
            [],
            id="codex-signed-out",
        ),
        pytest.param(
            _SUBSCRIPTION, None, ["claude"], {}, [], ["Claude Code auth:"], id="claude-signed-in"
        ),
        pytest.param(
            _SUBSCRIPTION,
            _BOTH_PINNED,
            ["claude", "codex"],
            {},
            [],
            ["Claude Code auth:", "Codex auth:"],
            id="codex-signed-in",
        ),
        pytest.param(
            _SUBSCRIPTION,
            _LISTED_CODEX,
            ["claude"],
            {},
            [("codex", "Sign in to Codex")],
            ["Claude Code auth:"],
            id="unpinned-secondary-codex-signed-out",
        ),
        pytest.param(
            {"auth": {"claude": "subscription", "codex": "gateway"}},
            _LISTED_CODEX,
            [],
            _GW_ENV,
            [("claude", "Sign in to Claude")],
            ["Codex auth: the gateway"],
            id="mixed-subscription-gateway",
        ),
    ],
)
def test_sandbox_login_in_sandbox_grades_cli_signin(
    home, tmp_path, monkeypatch, agent, models, logins, env, expected_fail, expected_pass
):
    """AC1: in-Sandbox subscription CLIs fail naming T3 sign-in when signed out, pass when signed in."""
    pin_venue(monkeypatch, inside=True)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    for cli in logins:
        _login(home, cli)
    findings = _findings(tmp_path, models=models, **agent)
    for cli, action in expected_fail:
        (missing,) = _with_id(findings, "agent.credential-missing", cli)
        assert missing.severity is Severity.FAIL
        assert action in missing.message and action in missing.fix
    for prefix in expected_pass:
        assert any(f.severity is Severity.PASS and f.message.startswith(prefix) for f in findings)
    if not expected_fail:
        assert not [f for f in findings if f.check_id == "agent.credential-missing"]
    assert not [f for f in findings if f.check_id == "agent.rotation-risk"]
    assert not [f for f in findings if "rotation-free" in f.message]


def test_sandbox_login_in_sandbox_mounted_booley_dir(home, tmp_path, monkeypatch):
    """In-Sandbox BOOLEY_DIR bypasses host mount checks and grades in-Sandbox sign-in."""
    pin_venue(monkeypatch, inside=True)
    mounted = tmp_path / "mounted-booley"
    mounted.mkdir()
    (mounted / "booley.toml").write_bytes(b'[agent]\nauth = "subscription"\n')
    monkeypatch.setenv("BOOLEY_DIR", str(mounted))
    findings = _findings(tmp_path, auth="subscription")
    (missing,) = _with_id(findings, "agent.credential-missing", "claude")
    assert missing.severity is Severity.FAIL
    assert "Sign in to Claude" in missing.message
