"""Retrying file primitives for Windows and host-remapped bind-mount sharing violations.

Shared host storage lives in ``booley.core`` so that ``PrivateStore`` can retry
without importing ``booley.runtime``.
"""

from __future__ import annotations

import errno
import logging
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from booley.core.sandbox_detection import remaps_ownership

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


# Windows refuses to rename onto a file that another handle holds open without
# FILE_SHARE_DELETE, which is how Python's open() opens files. A reader polling
# a protocol file therefore makes a concurrent atomic replace fail transiently,
# and the replace in flight makes a concurrent read fail the same way.
_WINDOWS_TRANSIENT_SHARING_ERRORS = frozenset({5, 32})  # ACCESS_DENIED, SHARING_VIOLATION
_SHARING_RETRY_DELAYS_SECONDS = (0.01, 0.02, 0.05, 0.1, 0.2, 0.25, 0.25, 0.25)
SHARING_RETRY_BUDGET_SECONDS = sum(_SHARING_RETRY_DELAYS_SECONDS)


def is_transient_sharing_error(exc: OSError, path: Path | None = None) -> bool:
    """Report whether ``exc`` is a transient file-sharing violation.

    Matches Windows ``ACCESS_DENIED`` / ``SHARING_VIOLATION`` errors directly,
    and on Linux matches bare ``EACCES`` when ``path`` sits on a host-remapped
    bind mount (where a Windows host reader surfaces as plain ``EACCES``).
    Callers that map "unreadable" to "absent" use this to tell a sharing error
    that outlasted the retry budget apart from every other ``OSError``.
    """
    if getattr(exc, "winerror", None) in _WINDOWS_TRANSIENT_SHARING_ERRORS:
        return True
    if (
        path is not None
        and sys.platform == "linux"
        and getattr(exc, "winerror", None) is None
        and exc.errno == errno.EACCES
    ):
        try:
            probe = path.parent if path.is_symlink() else path
        except OSError:
            probe = path
        return remaps_ownership(probe) is True
    return False


def is_transient_read_error(exc: OSError, path: Path | None = None) -> bool:
    """Match a sharing error raised by ``open()``, which goes through the C runtime.

    The Windows C runtime reports a sharing violation, or a file pending delete
    during a concurrent ``os.replace``, as plain ``EACCES`` without ``winerror``.
    On Linux, bare ``EACCES`` is also matched when ``path`` sits on a
    host-remapped bind mount; on native POSIX mounts a bare ``EACCES`` is a real
    permission error and is never retried.
    Callers that map "unreadable" to "absent" use this to tell a sharing error
    that outlasted the read retry budget apart from every other ``OSError``.
    """
    if is_transient_sharing_error(exc, path):
        return True
    return (
        sys.platform == "win32"
        and getattr(exc, "winerror", None) is None
        and exc.errno == errno.EACCES
    )


def replace_file(
    source: Path, destination: Path, *, sleep: Callable[[float], None] = time.sleep
) -> None:
    """Atomically replace ``destination`` with ``source``, tolerating Windows readers.

    Retries transient Windows sharing errors and, on Linux, bare ``EACCES`` on
    host-remapped bind mounts, with a bounded backoff of about 1.1 s in total;
    every other error, native POSIX ``EACCES``, and the last transient error
    propagate unchanged.
    """
    for delay in _SHARING_RETRY_DELAYS_SECONDS:
        try:
            source.replace(destination)
        except PermissionError as exc:
            if not is_transient_sharing_error(exc, destination):
                raise
            logger.debug("Retrying replace of %s after %s", destination, exc)
            sleep(delay)
        else:
            return
    source.replace(destination)


def unlink_file(
    path: Path, *, missing_ok: bool = False, sleep: Callable[[float], None] = time.sleep
) -> None:
    """Remove ``path``, tolerating a concurrent reader on Windows or a remapped mount.

    Counterpart of :func:`replace_file`: a reader holding the file open without
    FILE_SHARE_DELETE makes the unlink fail transiently. Retries transient
    Windows sharing errors and, on Linux, bare ``EACCES`` on host-remapped bind
    mounts with the same bounded backoff (about 1.1 s in total); the last
    transient error, native POSIX ``EACCES``, and every other ``OSError``
    propagate unchanged. ``missing_ok`` has the meaning it has for
    ``Path.unlink``: when false, ``FileNotFoundError`` propagates.
    """
    for delay in _SHARING_RETRY_DELAYS_SECONDS:
        try:
            path.unlink(missing_ok=missing_ok)
        except PermissionError as exc:
            if not is_transient_sharing_error(exc, path):
                raise
            logger.debug("Retrying unlink of %s after %s", path, exc)
            sleep(delay)
        else:
            return
    path.unlink(missing_ok=missing_ok)


def link_file(target: Path, source: Path, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """Hard-link ``target`` to ``source``, tolerating a Windows sharing violation.

    Counterpart of :func:`replace_file`: retries only the transient Windows
    sharing errors, with the same bounded backoff (about 1.1 s in total). The
    last transient error and every other one, including ``FileExistsError``,
    propagate unchanged.
    """
    for delay in _SHARING_RETRY_DELAYS_SECONDS:
        try:
            target.hardlink_to(source)
        except PermissionError as exc:
            if not is_transient_sharing_error(exc):
                raise
            logger.debug("Retrying link of %s after %s", target, exc)
            sleep(delay)
        else:
            return
    target.hardlink_to(source)


def write_file_text(path: Path, text: str, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """Create or truncate ``path`` with ``text`` as UTF-8, retrying its refused open.

    A sharing violation of a write surfaces at the open, so this retries the
    errors and the bound of :func:`open_with_sharing_retry`.
    """
    open_with_sharing_retry(lambda: path.write_text(text, encoding="utf-8"), path, sleep=sleep)


def read_file_bytes(path: Path, *, sleep: Callable[[float], None] = time.sleep) -> bytes:
    """Read ``path``, tolerating a concurrent atomic replace on Windows or remapped mounts.

    Counterpart of :func:`replace_file`: retries transient Windows sharing
    errors (including the bare ``EACCES`` the C runtime raises from ``open()``)
    and, on Linux, bare ``EACCES`` on host-remapped bind mounts, with the same
    bounded backoff (about 1.1 s in total). A real permission denial on Windows
    or a remapped mount therefore raises after that backoff. The last transient
    error, native POSIX ``EACCES``, ``FileNotFoundError`` and every other
    ``OSError`` propagate unchanged, so an unreadable file is never reported as
    absent.
    """
    for delay in _SHARING_RETRY_DELAYS_SECONDS:
        try:
            return _read_all(path)
        except PermissionError as exc:
            if not is_transient_read_error(exc, path):
                raise
            logger.debug("Retrying read of %s after %s", path, exc)
            sleep(delay)
    return _read_all(path)


def open_with_sharing_retry(
    open_once: Callable[[], _T], path: Path, *, sleep: Callable[[float], None] = time.sleep
) -> _T:
    """Call ``open_once`` and retry it while Windows or a remapped mount reports a sharing error.

    The ``os.open``-level counterpart of :func:`read_file_bytes` for openers
    that cannot use it: no-follow opens, bounded head reads and
    :func:`write_file_text`. Retries only
    the transient errors :func:`is_transient_read_error` matches, with the same
    bounded backoff (about 1.1 s in total). The last transient error and every
    other error, including ``FileNotFoundError`` and a native POSIX ``EACCES``,
    propagate unchanged.
    """
    for delay in _SHARING_RETRY_DELAYS_SECONDS:
        try:
            return open_once()
        except PermissionError as exc:
            if not is_transient_read_error(exc, path):
                raise
            logger.debug("Retrying open of %s after %s", path, exc)
            sleep(delay)
    return open_once()


def _read_all(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read()
