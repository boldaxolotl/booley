"""Tests for secure retained-file opening."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from tests.conftest import symlink_or_skip

from booley.runtime.regular_file import open_regular_nofollow


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor traversal contract")
@pytest.mark.parametrize(
    ("relative", "match"),
    [(".", "regular file"), ("child/../evidence.json", "traversal")],
    ids=["directory", "parent-traversal"],
)
def test_open_regular_nofollow_refuses(tmp_path: Path, relative: str, match: str) -> None:
    with pytest.raises(OSError, match=match):
        open_regular_nofollow(tmp_path / relative)


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor traversal contract")
def test_open_regular_nofollow_rejects_booley_directory_entry(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    store = tmp_path / "store"
    (store / "runtime").mkdir(parents=True)
    record = store / "runtime" / "x.json"
    record.write_bytes(b"record")
    symlink_or_skip(project / ".booley", store, target_is_directory=True)
    entry = project / ".booley"
    through_entry = entry / "runtime" / "x.json"

    with pytest.raises(OSError):
        open_regular_nofollow(through_entry)
    with pytest.raises(TypeError):
        descriptor = open_regular_nofollow(through_entry, booley_dir=entry)  # type: ignore[call-arg]
        os.close(descriptor)
