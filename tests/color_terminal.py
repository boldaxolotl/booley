"""A color terminal for tests of styled console output."""

from __future__ import annotations

import io
import sys

import pytest

from booley.presentation import colors

#: Final verdict words as a color terminal shows them (ECMA-48 codes; amber is palette 208).
VERDICTS = {
    "PASS": "\x1b[32mPASS\x1b[0m",
    "FAIL": "\x1b[31mFAIL\x1b[0m",
    "ERROR": "\x1b[31mERROR\x1b[0m",
    "WARN": "\x1b[38;5;208mWARN\x1b[0m",
    "INCONCLUSIVE": "\x1b[38;5;208mINCONCLUSIVE\x1b[0m",
}


class TtyOut(io.StringIO):
    """In-memory output stream that claims to be a terminal (never read from the host)."""

    def isatty(self) -> bool:
        return True


def attach_color_terminal(monkeypatch: pytest.MonkeyPatch) -> TtyOut:
    """Make stdout and stderr one color terminal. Call it in the test: capture resets a fixture's."""
    terminal = TtyOut()
    monkeypatch.setattr(sys, "stdout", terminal)
    monkeypatch.setattr(sys, "stderr", terminal)
    monkeypatch.setattr(colors, "COLORS_ENABLED", True)  # boundary: the host terminal
    return terminal
