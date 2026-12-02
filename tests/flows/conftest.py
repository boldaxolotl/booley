"""Fixtures for Booley Flow tests.

Stand-in: the Sandbox venue check.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.flows import endpoint_reporting


@pytest.fixture(autouse=True)
def _set_flow_project_root(pin_project_root):
    """Keep Flow tests independent of a locally initialized project and checkout."""


@pytest.fixture
def session_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A session runtime with no ambient state, identity or log variables."""
    from booley.runtime.runtime_context import RuntimeLocation
    from tests.sandbox_venue_fake import place

    monkeypatch.chdir(tmp_path)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    for name in ("BOOLEY_STATE_FILE", "BOOLEY_TICKET_FILE", "BOOLEY_LOGS_DIR", "BOOLEY_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / "runtime"))
    return tmp_path


class ReportClock:
    """A frozen monotonic clock far from zero, moved only by ``advance``."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def report_clock(monkeypatch: pytest.MonkeyPatch) -> ReportClock:
    """The endpoint report's clock, reading a host that has been up for a long time."""
    clock = ReportClock()
    # boundary: the endpoint report's clock
    monkeypatch.setattr(endpoint_reporting, "monotonic", clock)
    return clock
