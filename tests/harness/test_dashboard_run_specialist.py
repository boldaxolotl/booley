"""The Run form's Specialists: the argument check's parse and the empty home its auth facts need."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.harness.dashboard import launch
from booley.runtime import auth_token


@pytest.fixture
def empty_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """No credential in the environment or on disk; the Claude Agent CLI is the default.

    The check child inherits this environment. ``BOOLEY_PRIMARY_PROVIDER`` keeps the
    settings loader from refusing an unresolved provider when the suite runs in a Sandbox.
    """
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    for name in (
        *auth_token.CREDENTIAL_ENV_KEYS,
        "CODEX_HOME",
        "BOOLEY_PRIMARY_AUTH",
        "BOOLEY_AGENT_APP",
        "BOOLEY_AGENT_CLIS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BOOLEY_PRIMARY_PROVIDER", "claude")
    return home


def test_specialist_check_rejects_an_invalid_choice_like_the_shell(capsys):
    with pytest.raises(SystemExit) as exit_info:
        launch.main(["specialist", "reviewer", "--", "--category", "x"])
    assert exit_info.value.code == 2
    assert "invalid choice" in capsys.readouterr().err
