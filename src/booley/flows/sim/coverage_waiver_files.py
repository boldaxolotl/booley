"""Path-based, no-follow filesystem access for approved coverage waivers.

Every traversed path component is checked with ``lstat`` to refuse symlinks
(including in-tree symlinks), Windows reparse points, non-regular files, and
paths escaping the Project Root.

Dropping POSIX ``O_DIRECTORY | O_NOFOLLOW`` descriptor chains and Windows
reparse-point handle walking explicitly gives up TOCTOU protection against
concurrent path replacement between validation and read/enumeration, matching
ADR 0097 (Waiver Set approval is enforced by pull-request merge review rather
than host-side TOCTOU defense inside the Sandbox).
"""

from __future__ import annotations

import errno
import os
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

PathProblemKind = Literal["missing", "symlink", "invalid", "unreadable"]
PathEntryKind = Literal["directory", "file"]
_REPARSE_POINT_ATTR = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


@dataclass(frozen=True)
class SecureFile:
    """One regular file read after path-based containment validation."""

    relative_path: str
    raw: bytes


@dataclass(frozen=True)
class SecurePathProblem:
    """One entry that could not be traversed without following links."""

    relative_path: str
    kind: PathProblemKind
    entry_kind: PathEntryKind


@dataclass(frozen=True)
class SecureFileScan:
    """Files and problems from one contained directory traversal."""

    files: tuple[SecureFile, ...]
    problems: tuple[SecurePathProblem, ...]


class SecurePathError(OSError):
    """A requested path failed containment, link, or file-type validation."""

    relative_path: str
    kind: PathProblemKind
    entry_kind: PathEntryKind

    def __init__(
        self, relative_path: str, kind: PathProblemKind, entry_kind: PathEntryKind
    ) -> None:
        self.relative_path = relative_path
        self.kind = kind
        self.entry_kind = entry_kind
        super().__init__(f"{entry_kind} {relative_path!r} is {kind}")


def _parts(relative: str, entry_kind: PathEntryKind) -> tuple[str, ...]:
    if not relative or "\\" in relative or "\x00" in relative:
        raise SecurePathError(relative, "invalid", entry_kind)
    path = PurePosixPath(relative)
    if not path.parts or path.is_absolute() or path.as_posix() != relative:
        raise SecurePathError(relative, "invalid", entry_kind)
    if any(part in {"", ".", ".."} or bool(PureWindowsPath(part).drive) for part in path.parts):
        raise SecurePathError(relative, "invalid", entry_kind)
    return path.parts


def _problem_kind(exc: OSError) -> PathProblemKind:
    if exc.errno in {errno.ENOENT}:
        return "missing"
    if exc.errno in {errno.ELOOP}:
        return "symlink"
    if exc.errno in {errno.ENOTDIR, errno.EISDIR}:
        return "invalid"
    return "unreadable"


def _is_link_or_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT_ATTR
    )


def _lstat(path: Path, relative: str, entry_kind: PathEntryKind) -> os.stat_result:
    try:
        return path.lstat()
    except OSError as exc:
        raise SecurePathError(relative, _problem_kind(exc), entry_kind) from exc


def _require_contained(path: Path, root: Path, relative: str, entry_kind: PathEntryKind) -> None:
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise SecurePathError(relative, _problem_kind(exc), entry_kind) from exc
    if resolved == root or not resolved.is_relative_to(root):
        raise SecurePathError(relative, "invalid", entry_kind)


class SecureTree:
    """Expose contained, no-follow path validation and reads under one root."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._resolved_root: Path | None = None

    def __enter__(self) -> SecureTree:
        info = _lstat(self._root, ".", "directory")
        if _is_link_or_reparse(info):
            raise SecurePathError(".", "symlink", "directory")
        if not stat.S_ISDIR(info.st_mode):
            raise SecurePathError(".", "invalid", "directory")
        try:
            self._resolved_root = self._root.resolve(strict=True)
        except OSError as exc:
            raise SecurePathError(".", _problem_kind(exc), "directory") from exc
        return self

    def __exit__(self, *_args: object) -> None:
        assert self._resolved_root is not None
        self._resolved_root = None

    def _require_root(self) -> Path:
        assert self._resolved_root is not None
        return self._resolved_root

    def _walk_directories(self, root: Path, parts: tuple[str, ...]) -> Path:
        current = root
        traversed: list[str] = []
        for part in parts:
            traversed.append(part)
            current = current / part
            joined = PurePosixPath(*traversed).as_posix()
            info = _lstat(current, joined, "directory")
            if _is_link_or_reparse(info):
                raise SecurePathError(joined, "symlink", "directory")
            if not stat.S_ISDIR(info.st_mode):
                raise SecurePathError(joined, "invalid", "directory")
        if parts:
            _require_contained(current, root, PurePosixPath(*parts).as_posix(), "directory")
        return current

    def read_file(self, relative: str) -> bytes:
        root = self._require_root()
        parts = _parts(relative, "file")
        parent = self._walk_directories(root, parts[:-1])
        path = parent / parts[-1]
        info = _lstat(path, relative, "file")
        if _is_link_or_reparse(info):
            raise SecurePathError(relative, "symlink", "file")
        if not stat.S_ISREG(info.st_mode):
            raise SecurePathError(relative, "invalid", "file")
        _require_contained(path, root, relative, "file")
        try:
            return path.read_bytes()
        except OSError as exc:
            raise SecurePathError(relative, _problem_kind(exc), "file") from exc

    def scan_files(self, relative: str) -> SecureFileScan:
        root = self._require_root()
        parts = _parts(relative, "directory")
        directory = self._walk_directories(root, parts)
        try:
            entries = sorted(directory.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            raise SecurePathError(relative, _problem_kind(exc), "directory") from exc
        files: list[SecureFile] = []
        problems: list[SecurePathProblem] = []
        for entry in entries:
            self._scan_entry(entry, PurePosixPath(), files, problems)
        return SecureFileScan(
            files=tuple(sorted(files, key=lambda item: item.relative_path)),
            problems=tuple(sorted(problems, key=lambda item: item.relative_path)),
        )

    def _scan_directory(
        self,
        directory: Path,
        prefix: PurePosixPath,
        files: list[SecureFile],
        problems: list[SecurePathProblem],
    ) -> None:
        try:
            entries = sorted(directory.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            problems.append(SecurePathProblem(prefix.as_posix(), _problem_kind(exc), "directory"))
            return
        for entry in entries:
            self._scan_entry(entry, prefix, files, problems)

    def _scan_entry(
        self,
        entry: Path,
        prefix: PurePosixPath,
        files: list[SecureFile],
        problems: list[SecurePathProblem],
    ) -> None:
        relative = (prefix / entry.name).as_posix()
        try:
            info = entry.lstat()
        except OSError as exc:
            problems.append(SecurePathProblem(relative, _problem_kind(exc), "file"))
            return
        if _is_link_or_reparse(info):
            entry_kind: PathEntryKind = "file" if entry.name.endswith(".toml") else "directory"
            problems.append(SecurePathProblem(relative, "symlink", entry_kind))
        elif stat.S_ISDIR(info.st_mode):
            self._scan_directory(entry, prefix / entry.name, files, problems)
        elif stat.S_ISREG(info.st_mode):
            try:
                raw = entry.read_bytes()
            except OSError as exc:
                problems.append(SecurePathProblem(relative, _problem_kind(exc), "file"))
            else:
                files.append(SecureFile(relative, raw))
        else:
            problems.append(SecurePathProblem(relative, "invalid", "file"))
