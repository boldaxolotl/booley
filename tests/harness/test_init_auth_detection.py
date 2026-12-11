"""`booley init` records the auth policy each Agent CLI's credentials imply (issue 4077)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from booley.audit.agent_schema import audit_agent_table
from booley.harness import init_cmd
from booley.runtime import auth_token
from tests.conftest import use_terminal_stdin
from tests.harness.init_agent_support import (
    api_key,
    empty_host,
    login,
    project_config,
    seed_init,
    stub_host_images,
)


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = empty_host(tmp_path, monkeypatch)
    stub_host_images(monkeypatch)
    return home


def _agent(config: Path) -> dict[str, object]:
    """The parsed ``[agent]`` table of *config*."""
    return tomllib.loads(config.read_text(encoding="utf-8"))["agent"]


def _credential(home: Path, monkeypatch: pytest.MonkeyPatch, cli: str, state: str) -> str | None:
    """Arrange *state* for *cli*; return the policy a fresh init must record."""
    if state in {"login", "both"}:
        login(home, cli)
    if state in {"key", "both"}:
        api_key(monkeypatch, cli)
    if state == "oauth-token":
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-test")
    if state == "booley-auth-token":
        auth_token.store_token("sk-test-key", cli)
    return {
        "login": "subscription",
        "key": "api_key",
        "both": "subscription",
        "neither": "subscription",
        "oauth-token": "subscription",
        "booley-auth-token": "api_key",
    }[state]


@pytest.mark.parametrize(
    ("cli", "state"),
    [
        pytest.param("claude", "login", id="claude-login"),
        pytest.param("claude", "key", id="claude-key"),
        pytest.param("claude", "both", id="claude-both"),
        pytest.param("claude", "neither", id="claude-neither"),
        pytest.param("claude", "oauth-token", id="claude-oauth-token"),
        pytest.param("codex", "login", id="codex-login"),
        pytest.param("codex", "key", id="codex-key"),
        pytest.param("codex", "both", id="codex-both"),
        pytest.param("codex", "neither", id="codex-neither"),
        pytest.param("codex", "booley-auth-token", id="codex-booley-auth-token"),
    ],
)
def test_retired_auto_takes_the_detected_auth(
    tmp_path: Path,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cli: str,
    state: str,
) -> None:
    expected = _credential(home, monkeypatch, cli, state)
    config = project_config(tmp_path, f'[agent.auth]\n{cli} = "auto"\n'.encode())

    seed_init(tmp_path)

    assert _agent(config) == {"auth": {cli: expected}}
    output = capsys.readouterr().out
    assert f"{cli}={expected}" in output
    if state == "both":
        assert f"{cli}: found a subscription login and an API key" in output
        assert f'{cli} = "api_key" under [agent.auth]' in output
        assert "--auth" not in output
    if state == "neither":
        fix = {
            "claude": "run 'Sign in to Claude' in T3 Code",
            "codex": "run 'Sign in to Codex' in T3 Code",
        }[cli]
        assert f"{cli}: no credential found; sign in: {fix}" in output


@pytest.mark.parametrize("state", ["neither", "both"])
@pytest.mark.parametrize("cli", ["claude", "codex"])
def test_fresh_init_writes_no_agent_keys(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, cli: str, state: str
) -> None:
    """No CLI question and no recorded policy: Doctor's config checks stay green (ADR 0110)."""
    _credential(home, monkeypatch, cli, state)
    config = project_config(tmp_path)
    # Answers a prompt would take: the old selection and auth questions.
    use_terminal_stdin(monkeypatch, "codex", "api-key")

    seed_init(tmp_path)

    data = tomllib.loads(config.read_text(encoding="utf-8")) if config.is_file() else {}
    assert "agent" not in data
    assert audit_agent_table(data).findings == ()


_BOTH = b'[agent]\nclis = ["claude", "codex"]\ndefault = "claude"\n'


@pytest.mark.parametrize(
    ("logins", "keys", "expected"),
    [
        pytest.param(
            ("claude",), ("codex",), {"claude": "subscription", "codex": "api_key"}, id="mixed"
        ),
        pytest.param((), (), "subscription", id="matching"),
    ],
)
def test_multi_cli_detection_record(
    tmp_path: Path,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    logins: tuple[str, ...],
    keys: tuple[str, ...],
    expected: str | dict[str, str],
) -> None:
    for cli in logins:
        login(home, cli)
    for cli in keys:
        api_key(monkeypatch, cli)
    config = project_config(tmp_path, _BOTH + b'auth = "auto"\n')

    seed_init(tmp_path)

    assert _agent(config)["auth"] == expected
    assert ("[agent.auth]" in config.read_text(encoding="utf-8")) is isinstance(expected, dict)


_RERUN_BASE = _BOTH


@pytest.mark.parametrize(
    ("body", "logins", "keys", "expected"),
    [
        pytest.param(
            b'[agent]\ndefault = "claude"\nauth = "auto"\n',
            (),
            ("claude",),
            {"claude": "api_key", "codex": "subscription"},
            id="string",
        ),
        pytest.param(
            _RERUN_BASE + b'\n[agent.auth]\nclaude = "api_key"\ncodex = "auto"\n',
            ("codex",),
            (),
            {"claude": "api_key", "codex": "subscription"},
            id="table-entry",
        ),
        pytest.param(
            _RERUN_BASE + b'\n[agent.auth]\nclaude = "auto"\ncodex = "auto"\n',
            ("claude", "codex"),
            (),
            {"claude": "subscription", "codex": "subscription"},
            id="all-auto-table",
        ),
        pytest.param(
            _RERUN_BASE + b'auth = "auto"\n',
            ("claude",),
            ("codex",),
            {"claude": "subscription", "codex": "api_key"},
            id="auto-string-to-table",
        ),
        pytest.param(
            _RERUN_BASE + b'\n[agent.auth]\nclaude = "subscription"\ncodex = "auto"\n',
            (),
            ("claude", "codex"),
            {"claude": "subscription", "codex": "api_key"},
            id="explicit-entry-kept",
        ),
        pytest.param(
            b'[agent]\ndefault = "claude"\nauth = "visitor"\n',
            (),
            ("claude",),
            {"claude": "api_key", "codex": "subscription"},
            id="visitor-string",
        ),
        pytest.param(
            _RERUN_BASE + b'\n[agent.auth]\nclaude = "api_key"\ncodex = "visitor"\n',
            ("codex",),
            (),
            {"claude": "api_key", "codex": "subscription"},
            id="visitor-table-entry",
        ),
    ],
)
def test_rerun_replaces_recorded_auto_and_visitor(
    tmp_path: Path,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    logins: tuple[str, ...],
    keys: tuple[str, ...],
    expected: str | dict[str, str],
) -> None:
    """An explicit entry survives although its CLI now has a key; ``auto``/``visitor`` is filled."""
    for cli in logins:
        login(home, cli)
    for cli in keys:
        api_key(monkeypatch, cli)
    config = project_config(tmp_path, body)

    seed_init(tmp_path)

    assert _agent(config)["auth"] == expected
    text = config.read_text(encoding="utf-8")
    assert "auto" not in text
    assert "visitor" not in text


def test_preserved_tracked_config_reports_the_pending_table(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    login(home, "claude")
    api_key(monkeypatch, "codex")
    body = _RERUN_BASE + b'auth = "auto"\n'
    config = project_config(tmp_path, body)

    init_cmd.reinitialize_project(tmp_path, init_cmd.ProjectFacts(None))

    assert "claude=subscription,codex=api_key" in capsys.readouterr().out
    assert config.read_bytes() == body
