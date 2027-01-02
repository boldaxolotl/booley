"""Every MCP surface that teaches waiting for Jobs teaches the argument-free poll (#2538)."""

from __future__ import annotations

import re

from booley.mcp import _job_dispatch, catalog, schema_extractor


def _plain(text: str) -> str:
    """Flatten wrapping and markup so wording checks ignore layout."""
    return re.sub(r"\s+", " ", re.sub(r"[`'\"*]", "", text))


def test_poll_surfaces_teach_argument_free_wait(monkeypatch):
    monkeypatch.setattr(_job_dispatch, "job_phase", lambda _run_id: "RUNNING")
    monkeypatch.setattr(_job_dispatch, "running_progress", lambda _run_id: None)
    poll = catalog.utility_tool_def(catalog.POLL_MCP_TOOL_NAME)
    surfaces = {
        "tool description": poll["description"],
        "hand-off": _job_dispatch.format_job_running("sim", "sim-1"),
        "RUNNING reply": _job_dispatch.format_job_running_poll("sim-1"),
    }
    for name, text in surfaces.items():
        plain = _plain(text)
        assert "no run_id" in plain, name
        assert "first" in plain, name
    # #8579: every reply that leaves a Job running, and the tool itself, say how to wait.
    surfaces["attached"] = _job_dispatch.format_job_attached("sim", "sim-1")
    surfaces["not-owned poll"] = _job_dispatch.format_job_running_poll("sim-1", owned=False)
    for name, text in surfaces.items():
        plain = _plain(text).lower()
        assert "one booley_poll call per message" in plain, name
        assert "do not wait longer" in plain and "never wait with sleep" in plain, name
    assert "Prefer few long polls" not in poll["description"]
    # e2a45fa2d: advising a fixed wait overrode the Sandbox's configured poll window.
    description = _plain(surfaces["tool description"])
    assert "omit wait_seconds" in description
    assert "wait_seconds=240" not in description
    assert "yield_time_ms" not in description
    assert "run_id=sim-1" in surfaces["hand-off"]
    assert "run_id=sim-1" in _job_dispatch.format_job_attached("sim", "sim-1")
    assert poll["schema"]["required"] == []
    # #7701: calls made back to back share one wait.
    assert "back to back" in description and "without a run_id" in description
    wait_property = _plain(schema_extractor.JOB_WAIT_SECONDS_PROPERTY["description"])
    for phrase in ("back to back", "what is left of it", "without a run_id"):
        assert phrase in wait_property
