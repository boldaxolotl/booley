"""Test fixtures for endpoints tests."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Ensure package is importable (fallback when not installed via pip install -e .)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "src"))


@pytest.fixture(autouse=True)
def _set_booley_dir(pin_project_root):
    """Run each endpoint test in tmp_path as the Booley Directory and Project Root."""


@pytest.fixture(autouse=True)
def _agent_clis_signed_in(monkeypatch):
    """Count every Agent CLI as signed in and start each test with no cached agent settings.

    A scripted agent stands in for the provider, and a Specialist launch checks for a
    usable CLI before its first model call, so neither host sign-ins nor the CLI an
    earlier test picked may decide these tests. A test that needs fewer sign-ins
    patches again.
    """
    from booley.runtime import auth_token
    from booley.runtime.agents import set_backend_config

    monkeypatch.setattr(  # boundary: the host's Agent CLI sign-ins
        auth_token, "cli_logged_in", lambda *_a, **_kw: True
    )
    set_backend_config(None)
    yield
    set_backend_config(None)


@pytest.fixture
def fresh_evidence_session(monkeypatch):
    """Start with no bound evidence session: the tool binds one module-global per process."""
    from booley.mcp import coverage_evidence

    # Private, both: no public reset exists; the module binds one session per process
    # and latches that session's failure.
    monkeypatch.setattr(coverage_evidence, "_ACTIVE_SESSION", None)
    monkeypatch.setattr(coverage_evidence, "_TERMINAL_ERROR", None)
