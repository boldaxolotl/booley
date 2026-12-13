"""A Snapshot never copies below a symbolic link in the destination."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name == "nt", reason="needs symlinks")
def test_copy_snapshot_refuses_a_destination_link_that_aliases_the_source(tmp_path: Path) -> None:
    from booley.runtime.worktrees import SnapshotError, copy_snapshot

    source, destination = tmp_path / "data", tmp_path / "copy"
    record = source / "coverage" / "waivers" / "W1.toml"
    record.parent.mkdir(parents=True)
    record.write_text("keep\n", encoding="utf-8", newline="\n")
    (source / "config").mkdir(parents=True, exist_ok=True)
    (source / "config" / "booley.toml").write_text(
        '[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "coverage/waivers"\n',
        encoding="utf-8",
        newline="\n",
    )
    destination.mkdir()
    (destination / "coverage").symlink_to(source / "coverage")

    with pytest.raises(SnapshotError, match="symbolic link"):
        copy_snapshot(source, destination)

    assert record.read_text(encoding="utf-8") == "keep\n"
