"""Subcommand metavar and public registry contract tests (Issue #1106)."""

from __future__ import annotations

import re

import pytest

from booley.harness import booley as cli
from tests.harness.booley_cli_support import run_booley


def _words(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *route: str
) -> tuple[set[str], set[str]]:
    """The advertised and registered commands below *route*, from argparse's own refusal."""
    # Python 3.14 argparse colours its errors by itself; pin plain output.
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    assert run_booley(monkeypatch, *route, "no-such-command") == 2
    err = capsys.readouterr().err
    found = re.search(r"argument \{(.*?)\}: invalid choice: .*?\(choose from (.*?)\)", err)
    assert found, err
    advertised, registered = (set(re.findall(r"[\w-]+", group)) for group in found.groups())
    return advertised, registered


def test_top_level_metavar_is_the_command_catalog(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    advertised, registered = _words(monkeypatch, capsys)
    assert advertised == set(cli.command_locations())
    assert advertised == registered - {"shell", "feedback", "cleanup", "upgrade", "session"}


@pytest.mark.parametrize(
    ("route", "hidden"),
    [
        (("session",), {"prepare"}),  # Hidden lifecycle compatibility command.
        (("upgrade",), set()),
        (("projects",), set()),
        (("eda", "grant"), {"list"}),  # Deprecated alias for `booley projects`.
    ],
)
def test_audited_subcommand_metavars_match_public_subparsers(
    route: tuple[str, ...],
    hidden: set[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each audited subgroup must advertise all its registered public commands."""
    advertised, registered = _words(monkeypatch, capsys, *route)
    assert advertised == registered - hidden


def test_top_level_usage_is_short(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command listing replaces the choices list in the usage line."""
    # Python 3.14 argparse colours `usage:` by itself; pin plain output.
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("PYTHON_COLORS", raising=False)
    assert run_booley(monkeypatch, "--help") == 0
    assert capsys.readouterr().out.startswith("usage: booley [options] <command> [args]\n")
