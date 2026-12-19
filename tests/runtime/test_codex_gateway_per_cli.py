"""A Booley-issued Sandbox can put Codex alone on the gateway (#2897).

Specs are built through the real sources (``session_issuance.current_sandbox_spec_sources``) against a
disposable host home holding a login for both Agent CLIs, as in the multi-CLI section of
``test_session_issuance``.
"""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

import anyio
import pytest
from tests.claude_cli_fake import record_sdk_options
from tests.runtime import test_session_issuance as issuance_fixtures
from tests.sandbox_venue_fake import place

from booley.config import agent as agent_config
from booley.core.models import AgentCallParams
from booley.runtime import auth_token, sandbox_spec
from booley.runtime.agents._claude_backend import ClaudeSDKBackend
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.sandbox_spec import SandboxSpec
from booley.runtime.session import session_issuance

# The sealed preview pins an image and a trusted launcher on the Docker fake.
docker = issuance_fixtures.docker
installed_host = issuance_fixtures.installed_host
pytestmark = pytest.mark.usefixtures("installed_host")

_CLAUDE_CREDS_SEED = f"{sandbox_spec.AGENT_HOME}/.claude-creds-seed.json"
_GATEWAY_URL = "https://gw.example/v1"
_GATEWAY_KEYS = (
    "BOOLEY_GATEWAY_URL",
    "BOOLEY_GATEWAY_TOKEN",
    "BOOLEY_GATEWAY_TOKEN_COMMAND",
    "BOOLEY_GATEWAY_MODEL",
    "BOOLEY_GATEWAY_EFFORT",
)
_TOML = (
    '[agent]\nclis = ["claude", "codex"]\ndefault = "claude"\n\n'
    '[agent.auth]\nclaude = "subscription"\ncodex = "{codex}"\n'
)


def _host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codex: str = "gateway", toml: str = ""
) -> Path:
    """A Project with Codex on *codex* (or *toml*) and a host home holding both logins.

    Returns the Project Root.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for key in (
        *auth_token.CREDENTIAL_ENV_KEYS,
        *_GATEWAY_KEYS,
        "BOOLEY_DIR",
        "BOOLEY_PRIMARY_AUTH",
        "BOOLEY_PRIMARY_PROVIDER",
        "BOOLEY_AGENT_APP",
        "CODEX_HOME",
    ):
        monkeypatch.delenv(key, raising=False)
    logins = {
        "claude": {"claudeAiOauth": {"accessToken": "SYNTHETIC_CLAUDE_LOGIN"}},
        "codex": {"tokens": {"access_token": "SYNTHETIC_CODEX_LOGIN"}, "OPENAI_API_KEY": None},
    }
    for app, body in logins.items():
        login = auth_token.subscription_creds_path(app)
        login.parent.mkdir(parents=True, exist_ok=True)
        login.write_bytes(json.dumps(body).encode())
    project = tmp_path / "project"
    (project / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (project / ".booley" / "config" / "booley.toml").write_bytes(
        (toml or _TOML.format(codex=codex)).encode()
    )
    return project


def _issue(project: Path) -> SandboxSpec:
    """The sealed spec ``booley init`` would write for Claude."""
    ask = session_issuance.IssuanceRequest(project, None, agent_app="claude")
    return session_issuance.preview_issuance(ask).spec


def _targets(spec: SandboxSpec) -> list[str]:
    return [mount.target for mount in (*spec.bind_mounts, *spec.volume_mounts)]


def _hooks(spec: SandboxSpec) -> str:
    return spec.post_create_command + "; " + spec.post_start_command


@pytest.mark.parametrize("token_key", ["BOOLEY_GATEWAY_TOKEN", "BOOLEY_GATEWAY_TOKEN_COMMAND"])
def test_issuance_forwards_gateway_refs_and_seeds_no_codex_login(tmp_path, monkeypatch, token_key):
    project = _host(tmp_path, monkeypatch)
    monkeypatch.setenv("BOOLEY_GATEWAY_URL", _GATEWAY_URL)
    monkeypatch.setenv(token_key, "SYNTHETIC_TOKEN_OR_COMMAND")
    monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC_OPENAI")

    spec = _issue(project)

    assert spec.env["BOOLEY_AGENT_CLIS"] == "claude=subscription,codex=gateway"
    assert spec.forwarded_env_keys == ("BOOLEY_GATEWAY_URL", token_key)
    targets = _targets(spec)
    assert _CLAUDE_CREDS_SEED not in targets
    assert not [t for t in targets if t.endswith(auth_token.TOKEN_SEED_BASENAME["codex"])]
    assert ".codex/auth.json" not in _hooks(spec)
    project_id = sandbox_spec.canonical_project_id(project)
    volumes = [f"source={m.source},target={m.target},type=volume" for m in spec.volume_mounts]
    assert volumes == [
        sandbox_spec.state_volume_mount("claude", project_id, "subscription"),
        sandbox_spec.state_volume_mount("codex", project_id, "gateway"),
        sandbox_spec.t3_state_volume_mount(project_id),
    ]
    assert sandbox_spec.state_volume_name(
        "codex", project_id, "gateway"
    ) in sandbox_spec.state_volume_names(project_id)
    assert "SYNTHETIC" not in json.dumps(spec.to_dict())  # keys only, never a value


def test_issuance_forwards_no_gateway_reference_unless_codex_is_on_the_gateway(
    tmp_path, monkeypatch
):
    project = _host(tmp_path, monkeypatch, codex="subscription")
    monkeypatch.setenv("BOOLEY_GATEWAY_URL", _GATEWAY_URL)
    monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN", "SYNTHETIC_TOKEN")

    spec = _issue(project)

    assert spec.env["BOOLEY_AGENT_CLIS"] == "claude=subscription,codex=subscription"
    assert spec.forwarded_env_keys == ()


def test_issuance_without_host_gateway_settings_fails_naming_the_variable(tmp_path, monkeypatch):
    project = _host(tmp_path, monkeypatch)

    with pytest.raises(session_issuance.RuntimeSpecError, match="BOOLEY_GATEWAY_URL"):
        _issue(project)

    # URL set but no token source: the token variables are named instead.
    monkeypatch.setenv("BOOLEY_GATEWAY_URL", _GATEWAY_URL)
    with pytest.raises(session_issuance.RuntimeSpecError, match="BOOLEY_GATEWAY_TOKEN"):
        _issue(project)


@pytest.mark.parametrize(
    "toml",
    [
        pytest.param("", id="codex-table-entry"),
        # A string ``gateway`` with no ``clis`` routes Codex only; Claude bills its subscription.
        pytest.param('[agent]\ndefault = "claude"\nauth = "gateway"\n', id="gateway-string"),
    ],
)
def test_issued_sandbox_routes_codex_through_gateway_and_never_claude(tmp_path, monkeypatch, toml):
    sdk_options = record_sdk_options(monkeypatch)
    project = _host(tmp_path, monkeypatch, toml=toml)
    monkeypatch.setenv("BOOLEY_GATEWAY_URL", _GATEWAY_URL)
    monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN", "SYNTHETIC_TOKEN")
    spec = _issue(project)
    assert spec.env["BOOLEY_AGENT_CLIS"] == "claude=subscription,codex=gateway"
    toml_data = tomllib.loads(
        (project / ".booley" / "config" / "booley.toml").read_text(encoding="utf-8")
    )

    # Add the forwarded host variables to the literal environment, then act as
    # the Sandbox, with the default CLI's policy as the hand-off.
    forwarded = {key: os.environ[key] for key in spec.forwarded_env_keys}
    for key, value in {**spec.env, **forwarded}.items():
        monkeypatch.setenv(key, value)
    # Only a Sandbox honors the gateway.
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    assert spec.env["BOOLEY_PRIMARY_AUTH"] == "subscription"

    settings = agent_config.settings_from_data(toml_data, lazy=True)
    assert settings.auth_for("codex") == "gateway"
    assert settings.auth_for("claude") == "subscription"
    assert agent_config.gateway_handoff_active()  # Codex's own policy, not the default CLI's
    anyio.run(
        ClaudeSDKBackend(auth_mode="subscription").call,
        AgentCallParams(prompt="p", model="claude-test", cwd=tmp_path),
    )
    env = sdk_options[0].env
    assert env["BOOLEY_GATEWAY_URL"] == ""
    assert env["BOOLEY_GATEWAY_TOKEN"] == ""
    assert env["BOOLEY_HIDDEN_GATEWAY"] == "1"
