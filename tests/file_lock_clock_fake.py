"""The clock of the shared file-lock wait, moved by the wait's own sleeps."""

from __future__ import annotations

from collections.abc import Callable
from types import ModuleType, SimpleNamespace

import pytest

from booley.core import file_lock


class FileLockClock:
    """Replaces ``wait_for_file_lock``'s clock and sleep, and those of *callers* that time it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *callers: ModuleType) -> None:
        self.now = 0.0
        self.steps: dict[float, Callable[[], object]] = {}  # run once the clock reaches the key
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self._sleep)
        monkeypatch.setattr(file_lock, "monotonic", clock.monotonic)  # boundary: the clock
        for module in (file_lock, *callers):
            monkeypatch.setattr(module, "time", clock)  # boundary: the clock

    def _sleep(self, seconds: float) -> None:
        self.now += seconds
        for due in [at for at in self.steps if at <= self.now]:
            self.steps.pop(due)()
