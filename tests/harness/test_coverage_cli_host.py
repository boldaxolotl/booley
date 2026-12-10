"""Cases from ``test_coverage_cli.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import pytest

from tests.harness.test_coverage_cli import (
    _ALL_LINES,
    _run,
    host_command,  # noqa: F401  (fixture)
    persist_record,
)

pytestmark = pytest.mark.usefixtures("host_command")


def test_relative_path_with_parent_segments_is_read(tmp_path, monkeypatch, capsys) -> None:
    persist_record(tmp_path)
    (tmp_path / "rtl").mkdir()
    monkeypatch.chdir(tmp_path / "rtl")

    code, out, err = _run(
        monkeypatch, capsys, "../reports/sim/12/targets/sim_counter/coverage.json"
    )

    assert (code, err) == (0, "")
    assert out.splitlines()[:2] == _ALL_LINES[:2]
