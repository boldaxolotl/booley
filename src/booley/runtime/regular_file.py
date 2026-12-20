"""Open files and directories without following path indirection."""

from __future__ import annotations

import errno
import os
import stat
import sys
from pathlib import Path


def _windows_path_from_handle(descriptor: int) -> str:  # pragma: no cover
    """Resolve a Windows descriptor; exercised by the native Windows CI shards."""
    if sys.platform != "win32":
        raise OSError("_windows_path_from_handle is Windows-only")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    final_path = ctypes.windll.kernel32.GetFinalPathNameByHandleW
    final_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    final_path.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    length = final_path(msvcrt.get_osfhandle(descriptor), buffer, len(buffer), 0)
    if length == 0 or length >= len(buffer):
        raise ctypes.WinError()
    value = buffer.value
    if value.startswith("\\\\?\\UNC\\"):
        return f"\\\\{value[8:]}"
    return value.removeprefix("\\\\?\\")


def windows_directory_path(descriptor: int) -> Path:  # pragma: no cover
    """The final path of a Windows directory descriptor, every link resolved."""
    return Path(_windows_path_from_handle(descriptor))


def pin_directory_windows(path: Path, *, follow: bool) -> int:  # pragma: no cover
    """Open directory *path* on Windows as a descriptor whose handle denies delete and rename.

    Without ``FILE_SHARE_DELETE`` no one can rename, replace or delete the directory,
    nor an ancestor of it, while the descriptor is open. Unless *follow*, a link or
    junction is opened itself (``FILE_FLAG_OPEN_REPARSE_POINT``) so the caller sees it.
    """
    if sys.platform != "win32":
        raise OSError("pin_directory_windows is Windows-only")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.restype = ctypes.c_void_p
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    close = kernel32.CloseHandle
    close.restype = wintypes.BOOL
    close.argtypes = [ctypes.c_void_p]
    # Windows skips share-mode checks for a handle that asks only for attribute access,
    # so listing the directory is what makes the missing FILE_SHARE_DELETE deny a rename.
    list_directory, read_attributes = 0x1, 0x80
    share_read_write, open_existing = 0x1 | 0x2, 3
    backup_semantics, open_reparse_point = 0x02000000, 0x00200000
    handle = create(
        str(path),
        list_directory | read_attributes,
        share_read_write,
        None,
        open_existing,
        backup_semantics | (0 if follow else open_reparse_point),
        None,
    )
    if handle in {None, ctypes.c_void_p(-1).value}:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except OSError:
        close(handle)
        raise


def _open_windows(path: Path) -> int:  # pragma: no cover
    """Reject Windows reparse-point traversal; exercised by native Windows CI."""
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    accepted = False
    try:
        expected = os.path.normcase(str(Path(os.path.normpath(path)).absolute()))
        actual = os.path.normcase(_windows_path_from_handle(descriptor))
        if actual != expected:
            raise OSError(errno.ELOOP, "path resolves through a reparse point", path)
        accepted = True
        return descriptor
    finally:
        if not accepted:
            os.close(descriptor)


def _open_posix(path: Path) -> int:
    absolute = path.absolute()
    if ".." in absolute.parts:
        raise OSError(errno.EINVAL, "path contains traversal", path)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(absolute.anchor, directory_flags)
    try:
        for part in absolute.parts[1:-1]:
            child = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        # O_NONBLOCK: a FIFO must reach the regular-file check, not wait for a writer.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        return os.open(absolute.name, flags, dir_fd=directory)
    finally:
        os.close(directory)


def open_regular_nofollow(path: Path) -> int:
    """Return a descriptor for a regular file reached without following links."""
    descriptor = _open_windows(path) if os.name == "nt" else _open_posix(path)
    if stat.S_ISREG(os.fstat(descriptor).st_mode):
        return descriptor
    os.close(descriptor)
    raise OSError(errno.EINVAL, "path does not name a regular file", path)


def pin_trusted_root(root: Path) -> int:
    """Open *root* on POSIX by walking every component from ``/`` with ``O_NOFOLLOW``."""
    if not root.is_absolute() or ".." in root.parts:
        raise OSError(errno.EINVAL, "trusted root must be an absolute path without '..'", root)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(root.anchor, flags)
    try:
        for part in root.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except OSError:
        os.close(fd)
        raise


def open_from_pinned_root(root_fd: int, relative: Path) -> tuple[int, os.stat_result]:
    """Open regular file *relative* under pinned *root_fd* without following symlinks."""
    parts = relative.parts
    if not parts or relative.is_absolute() or any(p in {"", ".", ".."} for p in parts):
        raise OSError(errno.EINVAL, "invalid relative path", relative)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    file_flags = (
        os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    cur = root_fd
    try:
        for part in parts[:-1]:
            nxt = os.open(part, dir_flags, dir_fd=cur)
            if cur != root_fd:
                os.close(cur)
            cur = nxt
        file_fd = os.open(parts[-1], file_flags, dir_fd=cur)
    finally:
        if cur != root_fd:
            os.close(cur)
    st = os.fstat(file_fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(file_fd)
        raise OSError(errno.EINVAL, "not a regular file", relative)
    return file_fd, st


def open_dir_from_pinned_root(root_fd: int, relative: Path) -> int:
    """Open directory *relative* under pinned *root_fd* without following symlinks."""
    parts = relative.parts
    if not parts or relative.is_absolute() or any(p in {"", ".", ".."} for p in parts):
        raise OSError(errno.EINVAL, "invalid relative path", relative)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    cur = root_fd
    try:
        for part in parts:
            nxt = os.open(part, dir_flags, dir_fd=cur)
            if cur != root_fd:
                os.close(cur)
            cur = nxt
        return cur
    except OSError:
        if cur != root_fd:
            os.close(cur)
        raise
