"""Cases from ``test_colors.py`` that exercise the Windows console branch on a Windows host."""

from __future__ import annotations

import ctypes
import importlib
import sys
from types import SimpleNamespace

import pytest

from booley.presentation import colors

_STD_OUTPUT_HANDLE = -11
_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
_STARTING_MODE = 0x3


class _FakeKernel32:
    """The console-mode calls of ``kernel32``: CI runners have no interactive console."""

    def __init__(self) -> None:
        self.handle = object()
        self.handles: list[int] = []
        self.modes_set: list[tuple[object, int]] = []

    def GetStdHandle(self, which: int) -> object:  # noqa: N802 -- the Win32 API's name
        self.handles.append(which)
        return self.handle

    def GetConsoleMode(self, handle: object, mode: object) -> int:  # noqa: N802
        assert handle is self.handle
        ctypes.cast(mode, ctypes.POINTER(ctypes.c_ulong)).contents.value = _STARTING_MODE
        return 1

    def SetConsoleMode(self, handle: object, mode: int) -> int:  # noqa: N802
        self.modes_set.append((handle, mode))
        return 1


@pytest.mark.skipif(sys.platform != "win32", reason="the console-mode branch runs on Windows")
def test_import_enables_virtual_terminal_on_a_windows_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(colors.sys.stdout, "isatty", lambda: True, raising=False)
    kernel32 = _FakeKernel32()
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel32), raising=False)

    original = colors.COLORS_ENABLED
    try:
        enabled = importlib.reload(colors).COLORS_ENABLED
    finally:
        colors.COLORS_ENABLED = original  # the reload re-ran the import-time decision

    assert enabled is True
    assert kernel32.handles == [_STD_OUTPUT_HANDLE]
    assert kernel32.modes_set == [
        (kernel32.handle, _STARTING_MODE | _ENABLE_VIRTUAL_TERMINAL_PROCESSING)
    ]
