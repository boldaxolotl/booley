"""Public-predicate tests for ``booley.core.path_links.is_link_or_junction``."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from tests.conftest import symlink_or_skip

from booley.core.path_links import is_link_or_junction


def _stat_info(**attrs: int) -> os.stat_result:
    return cast(os.stat_result, SimpleNamespace(**attrs))


def test_is_link_or_junction_classifies_real_paths_and_symlinks(tmp_path: Path) -> None:
    regular_file = tmp_path / "file.txt"
    regular_file.write_text("x", encoding="utf-8")
    regular_dir = tmp_path / "dir"
    regular_dir.mkdir()
    file_link = tmp_path / "file_link"
    dir_link = tmp_path / "dir_link"
    dangling_link = tmp_path / "dangling"
    symlink_or_skip(file_link, regular_file)
    symlink_or_skip(dir_link, regular_dir, target_is_directory=True)
    symlink_or_skip(dangling_link, tmp_path / "missing_target")

    assert is_link_or_junction(regular_file) is False
    assert is_link_or_junction(regular_dir) is False
    assert is_link_or_junction(tmp_path / "does_not_exist") is False
    assert is_link_or_junction(file_link) is True
    assert is_link_or_junction(dir_link) is True
    assert is_link_or_junction(dangling_link) is True

    with os.scandir(tmp_path) as entries:
        by_name = {entry.name: entry for entry in entries}
        assert is_link_or_junction(by_name["file.txt"]) is False
        assert is_link_or_junction(by_name["dir"]) is False
        assert is_link_or_junction(by_name["dir_link"]) is True


def test_is_link_or_junction_classifies_windows_reparse_tags() -> None:
    for tag in (0xA0000003, 0xA000000C, 0xA000001D):
        info = _stat_info(st_mode=0o40755, st_file_attributes=0x400, st_reparse_tag=tag)
        assert is_link_or_junction(info) is True
        assert is_link_or_junction(info, any_reparse_point=True) is True

    onedrive = _stat_info(st_mode=0o40755, st_file_attributes=0x400, st_reparse_tag=0x9000001A)
    assert is_link_or_junction(onedrive) is False
    assert is_link_or_junction(onedrive, any_reparse_point=True) is True

    unknown_reparse = _stat_info(st_mode=0o40755, st_file_attributes=0x400, st_reparse_tag=0)
    assert is_link_or_junction(unknown_reparse) is True
    assert is_link_or_junction(unknown_reparse, any_reparse_point=True) is True


def test_is_link_or_junction_respects_fail_closed_on_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    denied = tmp_path / "denied"
    denied.mkdir()
    real_lstat = Path.lstat

    def deny_lstat(self: Path) -> os.stat_result:
        if self == denied:
            raise PermissionError("access denied")
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", deny_lstat)
    assert is_link_or_junction(denied) is True
    assert is_link_or_junction(denied, fail_closed=False) is False


def test_mark_reparse_points_scandir_proxy_implements_iterator_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python 3.11's ``os.walk`` calls ``next()`` directly on the ``os.scandir`` result."""
    from tests.reparse_point_support import mark_reparse_points

    junction = tmp_path / "junction_dir"
    junction.mkdir()
    regular = tmp_path / "regular_dir"
    regular.mkdir()
    mark_reparse_points(monkeypatch, [junction], reparse_tag=0xA0000003)

    seen: dict[str, bool] = {}
    with os.scandir(tmp_path) as scan:
        assert iter(scan) is scan
        while True:
            try:
                entry = next(scan)
            except StopIteration:
                break
            seen[entry.name] = is_link_or_junction(entry)

    assert seen == {"junction_dir": True, "regular_dir": False}
