"""Cases from ``test_coverage_cli.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from booley.flows.sim import coverage_sqlite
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


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions exist only on Windows")
def test_coverage_record_swapped_for_a_junction_is_refused(tmp_path, monkeypatch, capsys) -> None:
    """A junction swapped in after the lexical checks is refused when the record is opened."""
    assert sys.platform == "win32"
    import _winapi

    record = persist_record(tmp_path)
    target = record.parent
    moved = target.with_name(f"{target.name}-real")
    lexical_check = coverage_sqlite.report_link_ancestor

    def check_then_swap(path: Path) -> Path | None:
        """Run the real check, then race a junction into the checked path before the open."""
        found = lexical_check(path)
        if not moved.exists() and path == record.absolute():
            target.rename(moved)
            _winapi.CreateJunction(str(moved), str(target))
        return found

    monkeypatch.setattr(coverage_sqlite, "report_link_ancestor", check_then_swap)
    try:
        code, out, err = _run(monkeypatch, capsys, str(record))
    finally:
        if moved.exists() and target.exists():
            target.rmdir()  # removes the junction, not its target

    assert moved.exists(), "the junction was never swapped in"
    assert (code, out) == (2, "")
    assert f"Cannot open retained regular file: {record}" in err
    assert "SQLite store path contains a link" not in err
