"""The Run form's Specialists: the argument check's parse and the empty home its auth facts need."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.harness.dashboard import launch
from booley.runtime import auth_token
from booley.runtime.runtime_context import RuntimeLocation
from tests.harness.test_dashboard_run import write_config
from tests.sandbox_venue_fake import place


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


@pytest.mark.parametrize("usable", ["claude", "codex"])
def test_form_note_names_the_cli_the_launch_picks(empty_home, tmp_path, monkeypatch, usable):
    """With no default named, the form's note shows the first usable CLI, as the run will."""
    monkeypatch.delenv("BOOLEY_PRIMARY_PROVIDER")
    place(monkeypatch, RuntimeLocation.HOST)
    monkeypatch.setattr(  # boundary: the host's Agent CLI sign-ins
        auth_token, "cli_logged_in", lambda cli, *_a, **_kw: cli == usable
    )
    worktree = tmp_path / "wt"
    worktree.mkdir()
    write_config(worktree, '[agent]\nauth = "subscription"\n')

    note = launch.agent_note(worktree, "reviewer")

    assert note.endswith(f" on the {usable} Agent CLI")


def test_specialist_check_rejects_an_invalid_choice_like_the_shell(capsys):
    with pytest.raises(SystemExit) as exit_info:
        launch.main(["specialist", "reviewer", "--", "--category", "x"])
    assert exit_info.value.code == 2
    assert "invalid choice" in capsys.readouterr().err
