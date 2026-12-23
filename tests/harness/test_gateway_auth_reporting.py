"""Doctor, ``booley auth --status`` and credential scrubbing under the gateway policy (#2266)."""

from __future__ import annotations

import argparse
from pathlib import Path

import anyio
import pytest

from booley.config import agent as agent_config
from booley.core.models import AgentCallParams
from booley.harness import auth_cmd, doctor
from booley.runtime import auth_token
from booley.runtime.agents._claude_backend import ClaudeSDKBackend
from booley.runtime.runtime_context import RuntimeLocation
from tests.claude_cli_fake import record_sdk_options
from tests.codex_cli_fake import codex_report, install_fake_codex, write_codex_login
from tests.gateway_command_support import write_token_command
from tests.harness.agent_auth_support import (
    credential_findings,
    install_agent_clis,
    pin_issued,
    pin_venue,
)
from tests.sandbox_venue_fake import place, point_mounts

_URL = "https://gateway.example/v1"
_TOKEN = "SYNTHETIC_GATEWAY_TOKEN"
_BEARER = "SYNTHETIC_ANTHROPIC_BEARER"


@pytest.fixture
def gateway_env(tmp_path, monkeypatch):
    """A hand-written Codex Sandbox with the gateway policy selected and a complete config."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "userhome"))
    (tmp_path / "userhome").mkdir()
    for name in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "BOOLEY_DIR",
        "BOOLEY_PRIMARY_PROVIDER",
    ):
        monkeypatch.delenv(name, raising=False)
    pin_venue(monkeypatch, inside=True)
    install_agent_clis(tmp_path / "userhome")
    monkeypatch.delenv("BOOLEY_AGENT_CLIS", raising=False)
    monkeypatch.setenv("BOOLEY_AGENT_APP", "codex")
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "gateway")
    monkeypatch.setenv("BOOLEY_GATEWAY_URL", _URL)
    monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN", _TOKEN)
    return tmp_path


def _doctor_findings(root, *, host=False, auth="subscription"):
    """Doctor's Codex credential findings for a Project whose Reviewer runs on Codex.

    Claude's findings, where the Sandbox offers Claude or on the host, are left out.
    """
    (root / ".booley").mkdir(parents=True, exist_ok=True)
    findings = credential_findings(
        root, {"agent": {"auth": auth}, "models": {"reviewer": "gpt-5"}}, host=host
    )
    return [
        f for f in findings if f.subject != "claude" and not f.message.startswith("Claude Code")
    ]


def _auth_status(root, capsys, app="codex"):
    code = auth_cmd.run_auth(argparse.Namespace(status=True, app=app), root)
    return code, capsys.readouterr()


@pytest.mark.parametrize("unset", [None, "BOOLEY_GATEWAY_URL", "BOOLEY_GATEWAY_TOKEN"])
def test_doctor_grades_the_gateway_config(gateway_env, monkeypatch, unset):
    if unset:
        monkeypatch.delenv(unset)

    findings = _doctor_findings(gateway_env)

    if unset is None:
        assert [f.severity.value for f in findings] == ["pass"]
        assert f"the gateway at {_URL}" in findings[0].message
        assert not any(f.check_id == "agent.rotation-risk" for f in findings)
        assert _TOKEN not in str([f.message for f in findings])
    else:
        assert [(f.severity.value, f.check_id) for f in findings] == [
            ("fail", "agent.credential-missing")
        ]
        assert unset in findings[0].message


def test_doctor_gateway_failing_token_command_fails_quoting_stderr(gateway_env, monkeypatch):
    instruction = "your gateway login expired: run `gateway-login --device`"
    command, _ = write_token_command(
        gateway_env, ["SYNTHETIC_LEAKED_STDOUT"], stderr=instruction + "\n", exit_code=2
    )
    monkeypatch.delenv("BOOLEY_GATEWAY_TOKEN")
    monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN_COMMAND", command)

    findings = _doctor_findings(gateway_env)

    assert [(f.severity.value, f.check_id) for f in findings] == [
        ("fail", "agent.credential-missing")
    ]
    assert "BOOLEY_GATEWAY_TOKEN_COMMAND exited 2" in findings[0].message
    assert instruction in findings[0].message
    assert "SYNTHETIC_LEAKED_STDOUT" not in findings[0].message
    assert findings[0].fix == "get the gateway token its command reads"


def test_doctor_gateway_auto_fallback_without_token_fails(gateway_env, monkeypatch):
    """Under BOOLEY_AGENT_APP=auto with only the gateway Codex offered, no token yet leaves no
    Agent CLI usable: a FAIL whose fix also offers signing in (ADR 0110)."""
    from booley.config import agent_app

    command, _ = write_token_command(gateway_env, [], stderr="no token yet\n", exit_code=1)
    monkeypatch.delenv("BOOLEY_GATEWAY_TOKEN")
    monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN_COMMAND", command)
    choice = agent_app.AgentAppChoice(
        "codex", "gateway", "no Claude or Codex credential", ("codex",)
    )
    monkeypatch.setattr(agent_app, "auto_choice", lambda: choice)

    findings = _doctor_findings(gateway_env)

    assert [(f.severity.value, f.check_id) for f in findings if f.severity.value != "pass"] == [
        ("fail", "agent.credential-missing")
    ]
    assert "BOOLEY_GATEWAY_TOKEN_COMMAND exited 1" in str(findings[-1].message)
    assert "sign in to Claude Code or Codex" in findings[-1].fix


def test_doctor_gateway_working_token_command_passes(gateway_env, monkeypatch):
    command, _ = write_token_command(gateway_env, [_TOKEN])
    monkeypatch.delenv("BOOLEY_GATEWAY_TOKEN")
    monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN_COMMAND", command)

    findings = _doctor_findings(gateway_env)

    assert [f.severity.value for f in findings] == ["pass"]
    assert "BOOLEY_GATEWAY_TOKEN_COMMAND" in findings[0].message
    assert _TOKEN not in findings[0].message


@pytest.mark.parametrize("host", [True, False], ids=["host-doctor", "doctor"])
def test_gateway_handoff_ignored_on_host_with_doctor_warning(gateway_env, monkeypatch, host):
    """Only `booley host doctor` warns that a host-exported gateway hand-off changes nothing."""
    pin_venue(monkeypatch, inside=False)

    findings = _doctor_findings(gateway_env, host=host)

    warned = [f for f in findings if f.check_id == "agent.credential-policy"]
    assert [f.severity.value for f in warned] == (["warn"] if host else [])
    assert "gateway" not in " ".join(f.message for f in findings if f.severity.value == "pass")


def test_auth_status_states_the_policy_in_words_with_one_glyph_per_line(
    gateway_env, monkeypatch, capsys
):
    from booley.presentation import colors

    monkeypatch.setattr(colors, "COLORS_ENABLED", False)

    code, captured = _auth_status(gateway_env, capsys)

    assert code == 0
    assert _TOKEN not in captured.out + captured.err
    lines = captured.out.splitlines()
    assert lines[:3] == ["", "Agent auth status", "  \u00b7  codex: auth policy 'gateway'"]
    assert lines[3].startswith(f"  \u2713  codex: agents run on the gateway at {_URL}")


def test_gateway_handoff_grades_claude_under_its_own_policy(gateway_env, monkeypatch, capsys):
    """The gateway hand-off routes Codex only: Claude keeps its own policy (ADR 0110)."""
    pin_issued(monkeypatch, _RECORD)
    (gateway_env / ".booley").mkdir(parents=True, exist_ok=True)
    findings = credential_findings(
        gateway_env, {"agent": {"auth": {"claude": "subscription", "codex": "gateway"}}}
    )
    _write_toml(gateway_env, '[agent.auth]\nclaude = "subscription"\ncodex = "gateway"\n')
    code, captured = _auth_status(gateway_env, capsys, app=None)

    # Claude is graded under `subscription`: it is not signed in inside this Sandbox, and
    # a note because Codex is usable on the gateway.
    missing = [f for f in findings if f.severity.value != "pass"]
    assert [(f.severity.value, f.subject) for f in missing] == [("note", None)]
    assert missing[0].message.startswith("Claude Code is optional while Codex is usable")
    assert "not signed in inside the Sandbox" in missing[0].message
    assert any(f.message.startswith(f"Codex auth: the gateway at {_URL}") for f in findings)
    output = captured.out + captured.err
    assert "routes Codex only" not in output
    assert "claude: auth policy 'subscription'" in output
    assert f"codex: agents run on the gateway at {_URL}" in output
    assert code == 0


def test_auth_status_gateway_missing_token_exits_one_naming_it(gateway_env, monkeypatch, capsys):
    monkeypatch.delenv("BOOLEY_GATEWAY_TOKEN")

    code, captured = _auth_status(gateway_env, capsys)

    assert code == 1
    assert "BOOLEY_GATEWAY_TOKEN" in captured.out + captured.err


@pytest.mark.asyncio
async def test_subscription_codex_child_gets_no_api_credential(tmp_path, monkeypatch):
    install_fake_codex(tmp_path, monkeypatch)
    write_codex_login(tmp_path)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", _BEARER)
    monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC_OPENAI_KEY")

    report = await codex_report(tmp_path, auth_mode="subscription")

    assert report["credentials_present"] == []


def test_visitor_never_forwards_anthropic_auth_token(gateway_env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", _BEARER)

    plan = auth_token.credential_plan("claude", auth_token.VISITOR_AUTH)

    assert "ANTHROPIC_AUTH_TOKEN" in plan.allowed_env
    assert "ANTHROPIC_AUTH_TOKEN" not in dict(plan.values)
    assert _BEARER not in repr(plan)


def test_auth_status_notes_a_gateway_policy_it_ignores(gateway_env, monkeypatch, capsys):
    from booley.presentation import colors

    monkeypatch.setattr(colors, "COLORS_ENABLED", False)
    pin_venue(monkeypatch, inside=False)

    _code, captured = _auth_status(gateway_env, capsys, app="claude")

    assert (
        "  \u00b7  BOOLEY_PRIMARY_AUTH=gateway is ignored outside a Sandbox that sets it"
        in captured.out
    )


# ---------------------------------------------------------------------------
# Per-CLI Codex gateway in an issued Sandbox: Claude sessions never see it (#2897)
# ---------------------------------------------------------------------------

_RECORD = "claude=subscription,codex=gateway"
_HIDDEN_NOTE = "gateway settings are hidden from Claude sessions"
_GATEWAY_KEYS = (
    "BOOLEY_GATEWAY_URL",
    "BOOLEY_GATEWAY_TOKEN",
    "BOOLEY_GATEWAY_TOKEN_COMMAND",
    "BOOLEY_GATEWAY_MODEL",
    "BOOLEY_GATEWAY_EFFORT",
)


@pytest.fixture
def claude_session(gateway_env, monkeypatch):
    """An issued ``codex=gateway`` Sandbox seen from a Claude session: values blank, marker set."""
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    monkeypatch.setenv("BOOLEY_AGENT_CLIS", _RECORD)
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "subscription")
    for key in _GATEWAY_KEYS:
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("BOOLEY_HIDDEN_GATEWAY", "1")
    return gateway_env


def _write_toml(root, text):
    data = root / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "booley.toml").write_bytes(text.encode("utf-8"))


def test_doctor_in_claude_session_notes_hidden_gateway(claude_session, monkeypatch):
    auth = {"claude": "subscription", "codex": "gateway"}
    findings = _doctor_findings(claude_session, auth=auth)

    assert [f.severity.value for f in findings] == ["note"]
    assert _HIDDEN_NOTE in findings[0].message
    assert "Booley UI thread's terminal" in findings[0].message
    assert "booley session enter -- booley doctor" in findings[0].message

    # A VS Code terminal whose localEnv was empty has no marker: that Sandbox cannot reach it.
    monkeypatch.delenv("BOOLEY_HIDDEN_GATEWAY")
    findings = _doctor_findings(claude_session, auth=auth)
    assert [(f.severity.value, f.check_id) for f in findings] == [
        ("fail", "agent.credential-missing")
    ]


def test_auth_status_in_claude_session_notes_hidden_gateway(claude_session, monkeypatch, capsys):
    code, captured = _auth_status(claude_session, capsys)

    assert code == 0
    assert _HIDDEN_NOTE in captured.out
    assert "Booley UI thread's terminal" in captured.out
    assert "booley session enter -- booley auth --status" in " ".join(captured.out.split())

    monkeypatch.delenv("BOOLEY_HIDDEN_GATEWAY")
    code, captured = _auth_status(claude_session, capsys)
    assert code == 1
    assert "BOOLEY_GATEWAY_URL" in captured.out + captured.err


def _deep_probe_failure(project, monkeypatch):
    """Run the developer probe with a provider call that fails on the gateway configuration."""
    from booley.harness import developer_probe

    def fail(_root, _model, **_kw):
        raise developer_probe.ProbeError(
            "probe agent failed: BOOLEY_GATEWAY_URL is not set", agent_failure=True
        )

    monkeypatch.setattr(developer_probe, "probe_model_access", fail)  # boundary: provider call
    events: list[tuple[str, str, str | None]] = []

    def record(kind):
        return lambda message, *_fix, **kwargs: events.append(
            (kind, message, kwargs.get("check_id"))
        )

    # private: run_doctor_result(deep=True) runs every deep check and a real agent; this is the
    # probe step alone.
    doctor._run_developer_probe(project, record("pass"), record("skip"), record("fail"))
    return events


def test_doctor_deep_in_claude_session_skips_gateway_developer_probe(claude_session, monkeypatch):
    # The internal model runs on the first offered CLI: Codex where the record lists it alone.
    monkeypatch.setenv("BOOLEY_AGENT_APP", "codex")
    monkeypatch.setenv("BOOLEY_AGENT_CLIS", "codex=gateway")
    _write_toml(claude_session, "[agent]\n")
    project = doctor.ProjectAudit(
        project_root=claude_session,
        booley_dir=claude_session / ".booley",
        booley_toml={"agent": {}},
        first_target="",
    )

    events = _deep_probe_failure(project, monkeypatch)

    assert [kind for kind, _, _ in events] == ["skip"]
    assert _HIDDEN_NOTE in events[0][1]

    monkeypatch.delenv("BOOLEY_HIDDEN_GATEWAY")
    events = _deep_probe_failure(project, monkeypatch)
    assert [(kind, check_id) for kind, _, check_id in events] == [
        ("fail", "agent.developer-probe")
    ]

    # The internal model on Claude is not the gateway's: the failure stays a FAIL.
    monkeypatch.setenv("BOOLEY_HIDDEN_GATEWAY", "1")
    monkeypatch.setenv("BOOLEY_AGENT_CLIS", _RECORD)
    assert [
        (kind, check_id) for kind, _, check_id in _deep_probe_failure(project, monkeypatch)
    ] == [("fail", "agent.developer-probe")]

    # A launch runs the internal model on the usable CLI: only Codex's is on the gateway.
    for usable, graded in (("claude", "fail"), ("codex", "skip")):
        with monkeypatch.context() as one_login:
            one_login.setattr(  # boundary: host login credential files
                auth_token, "cli_logged_in", lambda cli, *_a, only=usable, **_kw: cli == only
            )
            assert [kind for kind, _, _ in _deep_probe_failure(project, monkeypatch)] == [graded]

    # An unreadable Project config is graded by its own check, not hidden behind the note.
    def unreadable(*_args, **_kwargs):
        raise agent_config.BackendConfigError("cannot read booley.toml")

    monkeypatch.setattr(agent_config, "load_agent_settings", unreadable)
    assert [
        (kind, check_id) for kind, _, check_id in _deep_probe_failure(project, monkeypatch)
    ] == [("fail", "agent.developer-probe")]


def test_auth_status_for_claude_ignores_codex_gateway(claude_session, monkeypatch, capsys):
    monkeypatch.delenv("BOOLEY_HIDDEN_GATEWAY")
    _write_toml(claude_session, '[agent.auth]\nclaude = "subscription"\ncodex = "gateway"\n')

    _code, captured = _auth_status(claude_session, capsys, app="claude")

    output = captured.out + captured.err
    assert "auth policy 'subscription'" in output
    assert "claude:" in output
    assert "the gateway at" not in output


def test_auth_status_on_host_reads_declared_gateway_as_subscription(
    gateway_env, monkeypatch, capsys
):
    pin_venue(monkeypatch, inside=False)
    monkeypatch.delenv("BOOLEY_PRIMARY_AUTH")
    login = Path.home() / ".codex" / "auth.json"
    login.parent.mkdir(exist_ok=True)
    login.write_bytes(b'{"tokens": {"access_token": "SYNTHETIC"}}')
    _write_toml(gateway_env, '[agent.auth]\ncodex = "gateway"\n')

    code, captured = _auth_status(gateway_env, capsys)

    output = captured.out + captured.err
    assert code == 0
    assert "applies inside a Sandbox only; showing 'subscription'" in output
    assert "auth policy 'subscription'" in output
    assert "codex: agents run on" in output


def test_auth_status_in_handwritten_sandbox_reports_declared_gateway(
    gateway_env, monkeypatch, capsys
):
    """No record and no hand-off: a declared `codex = "gateway"` is still the gateway, and
    this hand-written Codex Sandbox offers no Claude to report."""
    monkeypatch.delenv("BOOLEY_PRIMARY_AUTH")
    _write_toml(gateway_env, '[agent.auth]\ncodex = "gateway"\n')

    code, captured = _auth_status(gateway_env, capsys, app=None)

    output = captured.out + captured.err
    assert code == 0
    assert "agents run on the gateway at" in output
    assert "claude:" not in output
    assert "applies inside a Sandbox only" not in output


@pytest.mark.parametrize("in_sandbox", [False, True], ids=["container-host", "unmarked-sandbox"])
def test_auth_readers_follow_the_sandbox_classification(
    gateway_env, monkeypatch, capsys, in_sandbox
):
    """A marked container that is a Booley host, and a declared Sandbox without a marker."""
    place(monkeypatch, RuntimeLocation.HOST, container_host=not in_sandbox)
    if in_sandbox:
        point_mounts(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
        monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    for name in ("BOOLEY_PRIMARY_AUTH", "BOOLEY_AGENT_APP"):
        monkeypatch.delenv(name, raising=False)

    # No provider is named anywhere: the launch picks one, Claude as the placeholder.
    unnamed = agent_config.settings_from_data({}, lazy=True)
    assert (unnamed.default_cli, unnamed.default_picked_at_launch) == ("claude", True)

    _write_toml(gateway_env, '[agent.auth]\ncodex = "gateway"\n')
    monkeypatch.setenv("BOOLEY_AGENT_APP", "codex")  # a hand-written Codex spec
    _code, captured = _auth_status(gateway_env, capsys, app=None)
    output = captured.out + captured.err
    assert ("agents run on the gateway at" in output) is in_sandbox
    assert ("applies inside a Sandbox only" in output) is not in_sandbox

    monkeypatch.setenv("BOOLEY_AGENT_CLIS", _RECORD)
    assert agent_config.issued_codex_gateway() is in_sandbox


@pytest.mark.parametrize("gateway_set", [True, False], ids=["values-set", "none-set"])
def test_claude_session_hides_only_set_gateway_values(gateway_env, monkeypatch, gateway_set):
    login = auth_token.subscription_creds_path("claude")
    login.parent.mkdir(parents=True, exist_ok=True)
    login.write_bytes(b'{"claudeAiOauth": {"accessToken": "SYNTHETIC"}}')
    monkeypatch.setenv("BOOLEY_AGENT_CLIS", _RECORD)
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "subscription")
    monkeypatch.delenv("BOOLEY_GATEWAY_EFFORT", raising=False)
    if gateway_set:
        monkeypatch.setenv("BOOLEY_GATEWAY_MODEL", "synthetic-model")
    else:
        for key in _GATEWAY_KEYS:
            monkeypatch.delenv(key, raising=False)
    seen = record_sdk_options(monkeypatch)

    anyio.run(
        ClaudeSDKBackend(auth_mode="subscription").call,
        AgentCallParams(prompt="p", model="claude-test", cwd=gateway_env),
    )

    env = seen[0].env
    blanked = {key for key, value in env.items() if key.startswith("BOOLEY_") and not value}
    if gateway_set:
        assert blanked == {"BOOLEY_GATEWAY_URL", "BOOLEY_GATEWAY_TOKEN", "BOOLEY_GATEWAY_MODEL"}
        assert env["BOOLEY_HIDDEN_GATEWAY"] == "1"
    else:
        assert "BOOLEY_HIDDEN_GATEWAY" not in env
