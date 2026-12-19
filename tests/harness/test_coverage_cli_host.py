"""Cases from ``test_coverage_cli.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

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


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions exist only on Windows")
def test_coverage_record_swapped_for_a_junction_is_refused(tmp_path, monkeypatch, capsys) -> None:
    """A junction swapped in after the lexical checks is refused when the record is opened."""
    assert sys.platform == "win32"
    import _winapi

    record = persist_record(tmp_path)
    target = record.parent
    moved = target.with_name(f"{target.name}-real")
    real_open = os.open

    def open_after_swap(
        file: str | os.PathLike[str], flags: int, *args: Any, **kwargs: Any
    ) -> int:
        """Race a junction into the record's path just before the OS opens it."""
        if not moved.exists() and Path(file) == record.absolute():
            target.rename(moved)
            _winapi.CreateJunction(str(moved), str(target))
        return real_open(file, flags, *args, **kwargs)

    # Every lexical link check has passed when the record is opened, so only the open's
    # own final-path comparison can see a junction that appears in between.
    monkeypatch.setattr(os, "open", open_after_swap)
    try:
        code, out, err = _run(monkeypatch, capsys, str(record))
    finally:
        if moved.exists() and target.exists():
            target.rmdir()  # removes the junction, not its target

    assert moved.exists(), "the junction was never swapped in"
    assert (code, out) == (2, "")
    assert f"Cannot open retained regular file: {record}" in err
    assert "SQLite store path contains a link" not in err
