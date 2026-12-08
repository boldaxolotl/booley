"""A fake of the process-control boundary: an operating-system process a patched ``Popen`` returns."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from typing import Any

import pytest


@dataclass(eq=False)  # hashed by identity, as a ``Popen`` is
class FakeProcess:
    """A ``Popen`` stand-in for a Flow child that never existed: ``wait`` ends it at once.

    It records the signals sent to it. Its PID is above the kernel's limit.
    """

    returncode: int | None = None
    signals: list[int] = field(default_factory=list)
    pid: int = 4_194_305

    def poll(self) -> int | None:
        return self.returncode

    def send_signal(self, signum: int) -> None:
        self.signals.append(signum)

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


def record_module_launches(monkeypatch: pytest.MonkeyPatch, module: str) -> list[list[str]]:
    """Record each ``python -m <module>`` launch instead of starting it; other commands run."""
    launches: list[list[str]] = []
    real = subprocess.Popen

    def popen(args: Any, **kwargs: Any) -> Any:
        if list(args[1:3]) != ["-m", module]:
            return real(args, **kwargs)
        launches.append(list(args))
        return FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", popen)
    return launches
