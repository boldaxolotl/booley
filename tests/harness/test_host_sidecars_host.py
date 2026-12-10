"""Cases from ``test_host_sidecars.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

import pytest

from booley.harness import host_sidecars as sidecars
from booley.runtime.images.image_lifecycle import Intent
from tests.fake_docker_executable import FakeDocker
from tests.harness.session_support import isolate_session_cli, run_cli
from tests.harness.test_host_sidecars import (
    _NETWORK,
    _UNPROXIED,
    _leftover_egress,
    docker,  # noqa: F401  (fixture)
)


def _windows_argv(command: str) -> list[str]:
    """Split *command* as a Windows program receives it, with ``CommandLineToArgvW``."""
    assert sys.platform == "win32"
    import ctypes
    from ctypes import wintypes

    shell32, kernel32 = ctypes.windll.shell32, ctypes.windll.kernel32
    shell32.CommandLineToArgvW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel32.LocalFree.argtypes = (wintypes.HLOCAL,)
    kernel32.LocalFree.restype = wintypes.HLOCAL
    count = ctypes.c_int()
    argv = shell32.CommandLineToArgvW(command, ctypes.byref(count))
    if not argv:
        raise ctypes.WinError()
    try:
        return [argv[index] for index in range(count.value)]
    finally:
        kernel32.LocalFree(ctypes.cast(argv, wintypes.HLOCAL))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows command-line parsing runs there")
def test_recovery_command_round_trips_a_spaced_project_path_through_windows_parsing(
    monkeypatch: pytest.MonkeyPatch,
    docker: FakeDocker,  # noqa: F811 -- shared fixture keeps its required name
    tmp_path: Path,
) -> None:
    _leftover_egress(docker, reaper=False)
    root = tmp_path / "deleted project"
    root.mkdir()
    canonical = root.resolve()
    name = docker.add_headless_session(root, networks=(_NETWORK,))
    shutil.rmtree(root)
    isolate_session_cli(monkeypatch, tmp_path)
    docker.answer("exec", "python3", stdout='{"running": [], "unreadable": []}')  # no Job

    blocked = sidecars.reconcile_sidecars(_UNPROXIED, Intent.ENSURE)

    hint = next(finding.detail for finding in blocked.findings if "session down" in finding.detail)
    command = re.search(r"`(booley session down [^`]+)`", hint)
    assert command, hint
    argv = _windows_argv(command.group(1))
    assert argv[:4] == ["booley", "session", "down", "--project"], argv
    assert len(argv) == 5, argv
    assert Path(argv[4]) == canonical
    assert run_cli(monkeypatch, argv[1:]) == 0
    assert name not in docker.containers, "session down must remove the deleted Project's Session"
