"""Shared POSIX helper to simulate Windows reparse-point metadata on real filesystem paths."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import Any, cast

import pytest


def _norm_key(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(str(Path(path).absolute()))


def _stat_with_reparse(
    info: os.stat_result, *, reparse_tag: int, file_attributes: int
) -> os.stat_result:
    attrs = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
    attrs["st_file_attributes"] = (
        int(getattr(info, "st_file_attributes", 0) or 0) | file_attributes
    )
    attrs["st_reparse_tag"] = reparse_tag
    return cast(os.stat_result, SimpleNamespace(**attrs))


class _ReparseDirEntry:
    def __init__(self, entry: Any, *, reparse_tag: int, file_attributes: int) -> None:
        self._entry = entry
        self._reparse_tag = reparse_tag
        self._file_attributes = file_attributes
        self.name: str = entry.name
        self.path: str = entry.path

    def __fspath__(self) -> str:
        return str(self._entry.path)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._entry, name)

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        info: os.stat_result = self._entry.stat(follow_symlinks=follow_symlinks)
        if not follow_symlinks:
            return _stat_with_reparse(
                info, reparse_tag=self._reparse_tag, file_attributes=self._file_attributes
            )
        return info


class _ScandirProxy:
    def __init__(
        self, scan: Any, keys: set[str], *, reparse_tag: int, file_attributes: int
    ) -> None:
        self._scan = scan
        self._keys = keys
        self._reparse_tag = reparse_tag
        self._file_attributes = file_attributes

    def __enter__(self) -> _ScandirProxy:
        self._scan.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        return cast(bool | None, self._scan.__exit__(exc_type, exc, tb))

    def close(self) -> None:
        self._scan.close()

    def __iter__(self) -> _ScandirProxy:
        return self

    def __next__(self) -> Any:
        entry = next(self._scan)
        if _norm_key(entry.path) in self._keys:
            return _ReparseDirEntry(
                entry, reparse_tag=self._reparse_tag, file_attributes=self._file_attributes
            )
        return entry


def mark_reparse_points(
    monkeypatch: pytest.MonkeyPatch,
    paths: Iterable[Path],
    *,
    reparse_tag: int = 0xA0000003,
    file_attributes: int = 0x400,
) -> None:
    """Wrap stdlib ``os.scandir`` and ``Path.lstat`` to tag *paths* as Windows reparse points."""
    keys = {
        key
        for path in paths
        for key in (
            (_norm_key(path), _norm_key(path.parent.resolve() / path.name))
            if path.parent.exists()
            else (_norm_key(path),)
        )
    }
    real_scandir, real_lstat = os.scandir, Path.lstat

    def wrapped_scandir(path: Any = ".") -> Any:
        scan = real_scandir(path)
        return (
            scan
            if isinstance(path, int)
            else _ScandirProxy(
                scan, keys, reparse_tag=reparse_tag, file_attributes=file_attributes
            )
        )

    def wrapped_lstat(self: Path) -> os.stat_result:
        info = real_lstat(self)
        if _norm_key(self) in keys:
            return _stat_with_reparse(
                info, reparse_tag=reparse_tag, file_attributes=file_attributes
            )
        return info

    monkeypatch.setattr(os, "scandir", wrapped_scandir)
    monkeypatch.setattr(Path, "lstat", wrapped_lstat)
