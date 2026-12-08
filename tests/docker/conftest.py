"""Shared fixtures for docker unit tests."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _set_booley_dir(tmp_path, monkeypatch):
    """Prevent Booley Directory selection from failing in docker tests."""
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path))
