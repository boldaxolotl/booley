"""Shipped managed agent policies: web-tool isolation, no CLI self-update, no risky T3 Code tools."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

import booley
from booley.audit.diagnostic_results import Severity
from booley.core import sandbox_layout
from booley.core.models import AgentCallParams
from booley.harness import web_isolation
from booley.runtime import mcp_config
from booley.runtime.agents._claude_backend import ClaudeSDKBackend
from booley.runtime.agents._codex_backend import CodexBackend
from tests.claude_cli_fake import record_sdk_options
from tests.codex_cli_fake import replay_codex_run

CODEX = "codex-requirements.toml"
CLAUDE = "claude-managed-settings.json"
DOCKER_DATA = Path(booley.__file__).parent / "data" / "docker"


def _shipped(name: str) -> str:
    return (DOCKER_DATA / name).read_text(encoding="utf-8")


def test_shipped_claude_policy_denies_the_shared_t3code_tool_list() -> None:
    # The maintainer chose the tools on #4782; Codex's hook reads the same file (#5511).
    shared = _shipped("t3code-denied-tools.txt").split()
    rules = json.loads(_shipped(CLAUDE))["permissions"]["deny"]

    assert len(rules) == len(set(rules))
    assert set(rules) == web_isolation.CLAUDE_WEB_CAPABILITIES | {
        f"mcp__t3-code__{name}" for name in shared
    }


def test_shipped_managed_policies_disable_agent_cli_self_update() -> None:
    # The CLIs live in a root-owned npm prefix, so any self-update must fail.
    assert json.loads(_shipped(CLAUDE)).get("env", {}).get("DISABLE_UPDATES") == "1"
    assert tomllib.loads(_shipped(CODEX)).get("check_for_update_on_startup") is False


def test_shipped_t3code_policy_turns_off_remote_features_and_limits_drivers() -> None:
    policy = json.loads(_shipped("t3code-policy.json"))

    assert policy["limits"] == {
        "maxRuntimeMode": "auto",
        "connect": False,
        "telemetry": False,
        "updates": {"mode": "off"},
        "providers": {
            "allowedDrivers": ["claudeAgent", "codex"],
            "instances": {
                "codex": {
                    "locked": True,
                    "binaryPath": "/usr/local/libexec/booley/t3code_codex_launcher.py",
                }
            },
        },
    }


def test_shipped_t3code_policy_locks_worktrees_prepare_and_the_dashboard_button() -> None:
    # T3 Code's managed policy format fixes the shape; ADR 0082 fixes the values.
    settings = json.loads(_shipped("t3code-policy.json"))["settings"]

    assert settings["worktreesDirectory"] == {
        "value": "/work/.booley/t3-worktrees",
        "locked": True,
    }
    # Fixed by #5907, not ADR 0082: T3 Code's fetch of origin fails under default egress.
    assert settings["newWorktreesStartFromOrigin"] == {"value": False, "locked": True}
    assert settings["defaultProjectScripts"]["locked"] is True
    scripts = settings["defaultProjectScripts"]["value"]
    assert [
        (script["command"], script["async"]) for script in scripts if script["runOnWorktreeCreate"]
    ] == [("booley worktree prepare", False)]
    buttons = [script for script in scripts if not script["runOnWorktreeCreate"]]
    assert [button["autoOpenPreview"] for button in buttons] == [True]
    # ADR 0093: the button opens the page in the preview panel, at a fixed URL whose
    # port is the one the start step's `booley dashboard` binds.
    assert buttons[0]["previewUrl"] == f"http://127.0.0.1:{sandbox_layout.DASHBOARD_PORT}/"


def test_sandbox_image_installs_both_managed_policies() -> None:
    dockerfile = _shipped("Dockerfile.base")
    dockerignore = (DOCKER_DATA.parents[3] / ".dockerignore").read_text(encoding="utf-8")

    assert "codex-requirements.toml /etc/codex/requirements.toml" in dockerfile
    assert "claude-managed-settings.json /etc/claude-code/managed-settings.json" in dockerfile
    assert "!src/booley/data/docker/codex-requirements.toml" in dockerignore
    assert "!src/booley/data/docker/claude-managed-settings.json" in dockerignore


def test_policy_probe_accepts_only_the_complete_shipped_policies(tmp_path: Path) -> None:
    codex_path = tmp_path / web_isolation.CODEX_POLICY
    claude_path = tmp_path / web_isolation.CLAUDE_POLICY
    assert "Codex web policy unreadable" in (web_isolation.policy_error(tmp_path) or "")

    codex_path.parent.mkdir(parents=True)
    codex_path.write_text('allowed_web_search_modes = ["live"]\n', encoding="utf-8")
    assert "not forced disabled" in (web_isolation.policy_error(tmp_path) or "")

    codex_path.write_text(_shipped(CODEX), encoding="utf-8")
    assert "Claude web policy unreadable" in (web_isolation.policy_error(tmp_path) or "")

    claude_path.parent.mkdir(parents=True)
    claude_path.write_text(_shipped(CLAUDE), encoding="utf-8")
    assert web_isolation.policy_error(tmp_path) is None


@pytest.mark.parametrize("policies", ["shipped", "missing"])
def test_web_isolation_report(tmp_path: Path, policies: str) -> None:
    """The owner reports one PASS row for the shipped policies, else one FAIL row with the cause."""
    if policies == "shipped":
        for name, target in (
            (CODEX, web_isolation.CODEX_POLICY),
            (CLAUDE, web_isolation.CLAUDE_POLICY),
        ):
            (tmp_path / target).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / target).write_bytes(_shipped(name).encode())

    [row] = web_isolation.inspect_web_isolation(tmp_path).findings

    if policies == "shipped":
        assert (row.severity, row.message, row.fix) == (
            Severity.PASS,
            "agent provider-side web access disabled",
            "",
        )
    else:
        assert row.severity is Severity.FAIL
        assert row.message.startswith("agent provider-side web access is not disabled: Codex web")
        assert row.fix == "rebuild the sandbox image, then rebuild/reopen the Sandbox"


@pytest.mark.asyncio
async def test_claude_backend_always_denies_provider_web_tools(monkeypatch, tmp_path) -> None:
    seen = record_sdk_options(monkeypatch)
    params = AgentCallParams(
        prompt="p", model="m", cwd=tmp_path, disallowed_agent_capabilities=["Bash"]
    )

    await ClaudeSDKBackend(auth_mode="visitor").call(params)

    assert seen[0].disallowed_tools == ["Bash", "WebFetch", "WebSearch"]


@pytest.mark.asyncio
async def test_codex_backend_forces_web_search_disabled(monkeypatch, tmp_path) -> None:
    launches = replay_codex_run(monkeypatch)

    await CodexBackend().call(AgentCallParams(prompt="p", model="m", cwd=tmp_path))

    cmd = launches[0]["cmd"]
    assert cmd[cmd.index('web_search="disabled"') - 1] == "-c"


def test_generated_codex_mcp_config_disables_web_search() -> None:
    assert tomllib.loads(mcp_config.generate_codex_config())["web_search"] == "disabled"
