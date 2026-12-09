"""Cases from ``test_test_profiles.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from tests.ci.test_test_profiles import _run_suite

from booley.dev_support import test_profiles as profiles


@pytest.mark.parametrize(
    "case", ["directory", "permission", "wrapper", "broken", "timeout", "wrong-version", "healthy"]
)
def test_native_probe_checks_launchability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    binary = profiles.native_test_binary(tmp_path)
    binary.parent.mkdir(parents=True)
    if case == "directory":
        binary.mkdir()
    else:
        binary.write_bytes(b"#!/usr/bin/python\n" if case == "wrapper" else b"native executable")
    monkeypatch.setattr(profiles.os, "access", lambda *_: case != "permission")
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if case == "timeout":
            raise subprocess.TimeoutExpired(argv, 5)
        return subprocess.CompletedProcess(
            argv,
            int(case == "broken"),
            "other 1.0" if case == "wrong-version" else "bwave 1.0\n",
            "",
        )

    monkeypatch.setattr(profiles.subprocess, "run", run)
    problem = profiles.native_test_problem(tmp_path)
    if case == "permission" and os.name == "nt":
        assert problem is None
        return
    assert (problem is None) == (case == "healthy")
    if calls:
        argv, kwargs = calls[0]
        assert argv == [str(binary), "--version"]
        assert kwargs["cwd"] == tmp_path.resolve()
        assert kwargs["timeout"] == 5
        assert "shell" not in kwargs


_FAILED = ("Full profile requires native test execution", "1 failed, 1 passed")


_FIFO = pytest.ExitCode.TESTS_FAILED if os.name == "posix" else 0


_NONE = pytest.ExitCode.NO_TESTS_COLLECTED


_FULL, _PYTHON = ["--test-profile", "full"], ["--test-profile", "python"]


# case: (options, native preflight ready, native test body, exit code, expected stdout text)
_SELECTION = {
    "unprofiled": ([], False, None, 0, ("1 passed, 1 skipped",)),
    "python": (_PYTHON, False, None, 0, ("1 passed, 1 deselected",)),
    "python-native": ([*_PYTHON, "-m", "native_bwave"], False, None, _NONE, ("2 deselected",)),
    "native-filter": (["-m", "native_bwave"], False, None, 0, ("1 skipped, 1 deselected",)),
    "full-skip": ([*_FULL, "-n", "2"], True, None, pytest.ExitCode.TESTS_FAILED, _FAILED),
    "full-help": ([*_FULL, "--help"], False, None, 0, ("--test-profile",)),
    "xfail": (_FULL, True, "pytest.xfail('expected')", 0, ("1 passed, 1 xfailed",)),
    "fifo": (_FULL, True, "pytest.skip('FIFO requires POSIX')", _FIFO, ()),
}


@pytest.mark.parametrize("case", _SELECTION)
def test_profile_selection_and_preflight(tmp_path, case):
    options, ready, body, code, texts = _SELECTION[case]
    kwargs = {"native_body": body} if body else {}
    result = _run_suite(tmp_path, options, preflight_ready=ready, **kwargs)
    assert result.returncode == code, result.stdout + result.stderr
    assert all(text in result.stdout for text in texts)
