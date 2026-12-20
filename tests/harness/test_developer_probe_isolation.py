"""Doctor's developer probe: no Booley MCP server or tools (#2437), and its billing (#7297)."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from booley.config import agent as agent_config
from booley.core.models import AgentResult
from booley.harness import developer_probe
from booley.runtime import agents as backend_config
from booley.runtime.agents import _claude_backend, _codex_backend
from booley.runtime.agents import _composition as agent_composition
from booley.runtime.runtime_context import RuntimeLocation
from tests.agent_call_fake import install_agent
from tests.sandbox_venue_fake import place


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """A container-like process with a Project root, a private HOME and no Codex models cache."""
    for name in ("BOOLEY_PRIMARY_AUTH", "BOOLEY_PRIMARY_PROVIDER", "BOOLEY_AGENT_APP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "auto")  # a hand-written spec: the visitor mode
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text('{"tokens": {}}', encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / "project" / ".booley"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
    # Private: a process-wide cache of nested Codex homes; an earlier test's home must not leak in.
    monkeypatch.setattr(_codex_backend, "_NESTED_HOMES", {})
    agent_config.set_agent_settings(None)
    yield tmp_path / "project"
    agent_config.set_agent_settings(None)
    agent_composition.set_backend_config(None)


def _project(root: Path) -> None:
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (root / ".booley" / "config" / "booley.toml").write_text(
        '[agent]\nauth = "visitor"\n', encoding="utf-8"
    )


@pytest.mark.parametrize("flavor", ["claude", "codex-native", "codex-gateway"])
def test_probe_call_has_no_booley_mcp_server_or_tools(sandbox, monkeypatch, flavor):
    _project(sandbox)
    # A hand-written spec offers only its BOOLEY_AGENT_APP; the probe runs on it.
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude" if flavor == "claude" else "codex")
    if flavor == "codex-gateway":
        monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "gateway")
        monkeypatch.setenv("BOOLEY_GATEWAY_URL", "https://gateway.example/v1")
        monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN", "SYNTHETIC_GATEWAY_TOKEN")
    seen = {}

    async def answer(params):
        seen["cwd_existed"] = Path(params.cwd).is_dir()
        # Private: the SDK options and the Codex argv cross to the external agent, and
        # `measure_developer_rss` returns neither, so they are captured at that last step.
        if flavor == "claude":
            seen["options"] = _claude_backend._build_sdk_options(params)
            return AgentResult(output="OK")

        async def capture(*cmd, env, **_kwargs):
            config = Path(env["CODEX_HOME"]) / "config.toml"
            seen["cmd"] = cmd
            seen["config_exists"] = config.exists()
            seen["config"] = config.read_text(encoding="utf-8") if config.exists() else ""
            catalog = Path(env["CODEX_HOME"]) / "model-catalog.json"
            seen["catalog"] = catalog.read_text(encoding="utf-8") if catalog.exists() else ""
            raise OSError("captured")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
        auth_mode = agent_config.get_agent_settings().auth_for("codex")
        with pytest.raises(OSError, match="captured"):
            await _codex_backend._codex_spawn(["codex", "exec", "-"], params, auth_mode)
        return AgentResult(output="OK")

    agent = install_agent(monkeypatch, answer)
    developer_probe.measure_developer_rss(
        sandbox, getrusage=lambda _who: SimpleNamespace(ru_maxrss=1)
    )

    params = agent.calls[0]
    assert params.nested_mcp_tools is None
    assert seen["cwd_existed"]
    assert sandbox not in Path(params.cwd).parents and not Path(params.cwd).exists()
    assert not list(sandbox.rglob(".text-only-codex"))
    if flavor == "claude":
        options = seen["options"]
        assert (options.mcp_servers, options.tools) == ({}, [])
        assert options.strict_mcp_config is True
        return
    # Native mode writes no config at all; gateway mode writes the provider only.
    assert seen["config_exists"] is (flavor == "codex-gateway")
    assert "mcp_servers" not in seen["config"]
    assert "features.shell_tool=false" in seen["cmd"]
    assert any(str(part).startswith("model_catalog_json=") for part in seen["cmd"])
    assert '"shell_type": "disabled"' in seen["catalog"]
    assert ("booley_gateway" in seen["config"]) is (flavor == "codex-gateway")


def test_probe_scratch_failure_is_a_probe_error(sandbox, monkeypatch):
    """The probe's fail-soft contract covers a temp directory that cannot be created."""

    def refuse(_prefix):
        raise OSError("read-only temp")

    monkeypatch.setattr(developer_probe, "owned_tempdir", refuse)
    with pytest.raises(developer_probe.ProbeError, match="read-only temp"):
        developer_probe.measure_developer_rss(sandbox)


def test_probe_bills_a_hand_written_handoff(sandbox, monkeypatch):
    """The issue's example (#7297): the probe's Codex backend runs under the hand-off."""
    (sandbox / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (sandbox / ".booley" / "config" / "booley.toml").write_bytes(b"")
    monkeypatch.setenv("BOOLEY_AGENT_APP", "codex")
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "api_key")
    monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC_OPENAI_KEY")
    seen = {}

    def answer(params):
        config = backend_config.get_backend_config()
        seen["backend"] = config.backend_for(params.agent_cli)
        seen["auth"] = dict(config.settings.auth)
        return AgentResult(output="OK")

    install_agent(monkeypatch, answer)
    developer_probe.measure_developer_rss(
        sandbox, getrusage=lambda _who: SimpleNamespace(ru_maxrss=1)
    )

    # A hand-written hand-off applies to every Agent CLI.
    assert seen["auth"] == {"claude": "api_key", "codex": "api_key"}
    # Eager (Doctor's load) and lazy (a Specialist launch) agree in a Sandbox.
    assert seen["auth"] == dict(agent_config.settings_from_data({}, lazy=True).auth)
    assert isinstance(seen["backend"], _codex_backend.CodexBackend)
    assert seen["backend"]._auth_mode == "api_key"
