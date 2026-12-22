"""Tests for packaged console entry points."""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

import pytest


def test_package_ships_no_bwave_wrapper(monkeypatch: pytest.MonkeyPatch):
    """`bwave` is the native binary in the Sandbox; pip installs no Python wrapper."""
    root = Path(__file__).resolve().parent.parent
    pyproject = tomllib.loads((root / "pyproject.toml").read_text())

    assert "bwave" not in pyproject["project"]["scripts"]

    monkeypatch.syspath_prepend(str(root / "src"))
    assert importlib.util.find_spec("booley.bwave.cli") is None
