"""Contracts for `.github/scripts/gh_api_read.py`: bounded retries of a read-only `gh api` call."""

from __future__ import annotations

import ast
import importlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from tests.path_tool_fake import PathToolFake
from tests.time_budget import hang_guard_s

_SCRIPTS = Path(__file__).parents[2] / ".github/scripts"
sys.path.insert(0, str(_SCRIPTS))


def _helper(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[float]]:
    """The helper module with its backoff recorded instead of waited; imported in the test body."""
    module = importlib.import_module("gh_api_read")
    recorded: list[float] = []
    # boundary: clock; the backoff must not wait
    monkeypatch.setattr(module, "sleep", recorded.append)
    return module, recorded


@pytest.fixture
def gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PathToolFake:
    return PathToolFake.install(tmp_path / "bin", "gh", monkeypatch)


def _read(module: Any, *, timeout: float) -> subprocess.CompletedProcess[bytes]:
    return module.read_gh_api(
        ["repos/o/r/pulls"], "list lookup", env=dict(os.environ), timeout=timeout
    )


def test_read_retries_a_failed_call_that_then_succeeds(
    gh: PathToolFake, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh.answer("api", returncode=1, stderr="secret body\ngh: Server Error (HTTP 502)\n")
    gh.answer("api", stdout="page\n")

    module, sleeps = _helper(monkeypatch)
    result = _read(module, timeout=10)

    assert (result.returncode, result.stdout) == (0, b"page\n")
    assert len(gh.calls()) == 2
    assert sleeps == [2]
    assert capsys.readouterr().err.splitlines() == [
        "NOTE: GitHub list lookup attempt 1 of 3 failed (HTTP 502); retrying in 2 s"
    ]


def test_read_gives_up_after_three_failed_calls(
    gh: PathToolFake, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh.answer("api", returncode=4, stderr="secret body\n")

    module, sleeps = _helper(monkeypatch)
    result = _read(module, timeout=10)

    assert result.returncode == 4
    assert len(gh.calls()) == 3
    assert sleeps == [2, 4]
    err = capsys.readouterr().err
    assert err.splitlines() == [
        "NOTE: GitHub list lookup attempt 1 of 3 failed (exit 4); retrying in 2 s",
        "NOTE: GitHub list lookup attempt 2 of 3 failed (exit 4); retrying in 4 s",
        "NOTE: GitHub list lookup attempt 3 of 3 failed (exit 4)",
    ]
    assert "secret body" not in err


def test_read_retries_a_timed_out_call(
    gh: PathToolFake, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh.answer("api", hang_s=hang_guard_s())

    module, sleeps = _helper(monkeypatch)
    with pytest.raises(subprocess.TimeoutExpired):
        _read(module, timeout=0.2)

    assert sleeps == [2, 4]
    assert capsys.readouterr().err.splitlines() == [
        "NOTE: GitHub list lookup attempt 1 of 3 failed (timed out); retrying in 2 s",
        "NOTE: GitHub list lookup attempt 2 of 3 failed (timed out); retrying in 4 s",
        "NOTE: GitHub list lookup attempt 3 of 3 failed (timed out)",
    ]


def test_helper_imports_only_the_standard_library() -> None:
    tree = ast.parse((_SCRIPTS / "gh_api_read.py").read_text(encoding="utf-8"))
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    assert imported <= set(sys.stdlib_module_names)
