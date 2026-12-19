"""Tests for secure retained-file opening."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from tests.conftest import symlink_or_skip

from booley.runtime.regular_file import (
    open_dir_from_pinned_root,
    open_from_pinned_root,
    open_regular_nofollow,
    pin_trusted_root,
)


@pytest.mark.parametrize(
    ("relative", "match"),
    [(".", "regular file"), ("child/../evidence.json", "traversal")],
    ids=["directory", "parent-traversal"],
)
def test_open_regular_nofollow_refuses(tmp_path: Path, relative: str, match: str) -> None:
    with pytest.raises(OSError, match=match):
        open_regular_nofollow(tmp_path / relative)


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


@pytest.mark.skipif(os.name == "nt", reason="pinned roots use POSIX directory descriptors")
def test_pinned_root_refuses_symlinks(tmp_path: Path) -> None:
    real, outside = tmp_path / "real", tmp_path / "outside"
    (real / "sub").mkdir(parents=True)
    (outside / "nested").mkdir(parents=True)
    (real / "sub" / "f.txt").write_bytes(b"ok")
    (outside / "f.txt").write_bytes(b"secret")
    symlink_or_skip(tmp_path / "linked", real, target_is_directory=True)
    for root in (tmp_path / "linked", tmp_path / "linked" / "sub"):
        with pytest.raises(OSError):
            pin_trusted_root(root)

    root_fd = pin_trusted_root(real)
    try:
        os.close(open_from_pinned_root(root_fd, Path("sub/f.txt"))[0])
        (real / "sub" / "f.txt").unlink()
        (real / "sub").rmdir()
        symlink_or_skip(real / "sub", outside, target_is_directory=True)
        with pytest.raises(OSError):
            open_from_pinned_root(root_fd, Path("sub/f.txt"))
        with pytest.raises(OSError):
            open_dir_from_pinned_root(root_fd, Path("sub/nested"))
    finally:
        os.close(root_fd)
