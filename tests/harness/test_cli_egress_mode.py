"""Sandbox egress mode (`BOOLEY_EGRESS`) at the CLI entry point (#2132)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from booley.runtime.booley_dir import reset_cache
from booley.runtime.runtime_context import RuntimeLocation
from tests.harness.booley_cli_support import record_dispatch, run_booley
from tests.sandbox_venue_fake import place

_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")


@pytest.fixture
def sandbox_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Project inside a Sandbox with a clean proxy and egress environment."""
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    (project / ".git" / "HEAD").write_bytes(b"ref: refs/heads/main\n")
    (project / ".booley").mkdir()
    monkeypatch.chdir(project)
    for var in ("BOOLEY_DIR", "RTL_PROJECT_ROOT", "BOOLEY_EGRESS", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)
    # Empty rather than absent, so a proxy write is visible and undone.
    for var in _PROXY_VARS:
        monkeypatch.setenv(var, "")
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    reset_cache()


def _proxies() -> list[str | None]:
    return [os.environ.get(var) for var in _PROXY_VARS]


def test_unproxied_command_and_agents_inherit_no_proxy(sandbox_project, monkeypatch):
    monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")
    assert run_booley(monkeypatch, "resources") == 0
    assert _proxies() == [""] * 4


def test_invalid_mode_refuses_command(sandbox_project, monkeypatch, capsys):
    monkeypatch.setenv("BOOLEY_EGRESS", "bogus")
    assert run_booley(monkeypatch, "resources") == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("ERROR:")
    assert "`proxy`" in captured.err and "`unproxied`" in captured.err
    assert captured.out == ""


def test_invalid_mode_still_runs_doctor(sandbox_project, monkeypatch):
    monkeypatch.setenv("BOOLEY_EGRESS", "bogus")
    calls = record_dispatch(monkeypatch, "doctor")
    assert run_booley(monkeypatch, "doctor") == 0
    assert len(calls) == 1
    assert _proxies() == [""] * 4
