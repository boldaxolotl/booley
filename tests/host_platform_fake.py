"""A fake of the host operating system for Booley code that branches on it.

The operating system is an external boundary. Booley reads it in three ways, so this module
has one function for each. Each patches nothing when the requested platform is the real
host's, so a test of the host's own platform runs unpatched. The host Python's pathlib is
a boundary too: ``use_python_311_windows_paths`` models one of its joins.
"""

from __future__ import annotations

import sys
from pathlib import PurePath, PureWindowsPath
from types import ModuleType, SimpleNamespace

import pytest

from booley.runtime import platform_paths

HOST_IS_WINDOWS = sys.platform == "win32"


def use_windows_paths(monkeypatch: pytest.MonkeyPatch, *, windows: bool) -> None:
    """Make code that reads ``platform_paths.IS_WINDOWS`` see a Windows or POSIX host."""
    if windows != HOST_IS_WINDOWS:
        monkeypatch.setattr(platform_paths, "IS_WINDOWS", windows)


def use_sys_platform(
    monkeypatch: pytest.MonkeyPatch, *, windows: bool | None = None, platform: str | None = None
) -> None:
    """Make code that reads ``sys.platform`` at call time see another host platform.

    Keep the patched block short: the standard library reads ``sys.platform`` too
    (``shutil.which`` calls ``_winapi`` when it says ``win32``).
    """
    if platform is not None:
        if sys.platform != platform:
            monkeypatch.setattr(sys, "platform", platform)
        return
    assert windows is not None
    if windows != HOST_IS_WINDOWS:
        monkeypatch.setattr(sys, "platform", "win32" if windows else "linux")


def use_windows_deadline_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Select ``run_captured_bounded``'s Windows deadline policy on any host.

    Only ``platform_paths`` sees ``win32``; process-group operations stay native.
    """
    monkeypatch.setattr(platform_paths, "sys", SimpleNamespace(platform="win32"))


class _Python311WindowsPath:
    """A Windows ``Path`` whose ``/`` joins a foreign pure path as Python 3.11 does (#7158).

    Python 3.11 re-reads the parts of a ``PurePath`` of another flavour, so the drive part of
    ``PurePosixPath("C:/a/b")`` becomes a drive-relative ``C:`` and the rest lands beneath the
    path again. Only a same-drive path is modelled; a string is joined as text.
    """

    def __init__(self, text: str) -> None:
        self._path = PureWindowsPath(text)

    def __truediv__(self, other: str | PurePath) -> _Python311WindowsPath:
        if isinstance(other, str):
            return _Python311WindowsPath(str(self._path / other))
        first, *rest = other.parts
        if first.endswith(":"):
            return _Python311WindowsPath(str(self._path.joinpath(*rest)))
        return _Python311WindowsPath(str(self._path.joinpath(*other.parts)))

    def as_posix(self) -> str:
        return self._path.as_posix()


def use_python_311_windows_paths(monkeypatch: pytest.MonkeyPatch, module: ModuleType) -> None:
    """Make *module*'s ``Path`` join like the native ``Path`` of Windows on Python 3.11.

    No host here runs Windows Python 3.11, and the join belongs to that interpreter's pathlib.
    """
    monkeypatch.setattr(  # boundary: the host Python's pathlib
        module, "Path", _Python311WindowsPath
    )
