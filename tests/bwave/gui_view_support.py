"""Shared Dashboard loopback probe helpers for `bwave gui` waveform-view tests."""

from __future__ import annotations

import pytest


def isolate_dashboard_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent unit tests from talking to any live Dashboard server on port 8090."""
    from booley.bwave import gui_view

    monkeypatch.setattr(  # boundary: isolate unit tests from any live Dashboard on port 8090
        gui_view, "probe_dashboard_waveform_flag", lambda *_a, **_kw: None
    )
