"""A Snapshot never copies below a symbolic link in the destination."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name == "nt", reason="needs symlinks")
def test_copy_snapshot_refuses_a_destination_link_that_aliases_the_source(tmp_path: Path) -> None:
    from booley.runtime.worktrees import copy_snapshot

    source, destination = tmp_path / "data", tmp_path / "copy"
    record = source / "config" / "coverage" / "waivers" / "W1.toml"
    record.parent.mkdir(parents=True)
    record.write_text("keep\n", encoding="utf-8", newline="\n")
    (source / "config" / "booley.toml").write_text(
        '[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "coverage/waivers"\n',
        encoding="utf-8",
        newline="\n",
    )
    stale = source / "coverage" / "waivers" / "old.toml"
    stale.parent.mkdir(parents=True)
    stale.write_text("old\n", encoding="utf-8", newline="\n")
    (destination / "config").mkdir(parents=True)
    (destination / "config" / "coverage").symlink_to(source / "config" / "coverage")

    unclassified = copy_snapshot(source, destination)

    assert not (destination / "config" / "coverage").is_symlink()
    assert (destination / "config" / "coverage" / "waivers" / "W1.toml").read_text(
        encoding="utf-8"
    ) == "keep\n"
    assert record.read_text(encoding="utf-8") == "keep\n"
    assert not (destination / "coverage").exists()
    assert unclassified == ["coverage"]
