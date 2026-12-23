"""Boundary tests for cross-platform runtime file locking."""

from __future__ import annotations

import errno
import gc
import io
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.file_lock_clock_fake import FileLockClock
from tests.file_lock_probe import invocation_lock_paths
from tests.subprocess_budget import run_bounded_child

from booley.core import file_lock


class _MemoryFile(io.StringIO):
    def fileno(self) -> int:
        return 7


def _install_fake_lock_module(
    monkeypatch: pytest.MonkeyPatch, platform: str, name: str, module: SimpleNamespace
) -> None:
    """Swap the platform lock module after finalizing locks leaked by earlier tests.

    The fake is process-wide, so a leaked lock generator collected while it is
    installed would release through the fake and fail inside this test.
    """
    gc.collect()
    monkeypatch.setattr(file_lock.sys, "platform", platform)
    monkeypatch.setitem(sys.modules, name, module)


class _MemoryBinaryFile(io.BytesIO):
    def fileno(self) -> int:
        return 7


@pytest.mark.parametrize(
    ("new_handle", "seed"),
    [(_MemoryFile, "\0"), (_MemoryBinaryFile, b"\0")],
    ids=["text", "binary"],  # a binary-mode lock file (``open("a+b")``) gets a byte seed
)
def test_windows_lock_seeds_empty_file_and_uses_byte_zero(
    monkeypatch: pytest.MonkeyPatch,
    new_handle: type[_MemoryFile] | type[_MemoryBinaryFile],
    seed: str | bytes,
) -> None:
    handle = new_handle()
    calls: list[tuple[int, int, int, int]] = []

    def locking(fd: int, mode: int, count: int) -> None:
        calls.append((fd, mode, count, handle.tell()))

    fake_msvcrt = SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=locking)
    _install_fake_lock_module(monkeypatch, "win32", "msvcrt", fake_msvcrt)

    with file_lock.nonblocking_file_lock(handle):
        assert handle.getvalue() == seed
        assert handle.tell() == 0

    assert calls == [(7, 1, 1, 0), (7, 2, 1, 0)]


def test_windows_has_no_shared_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_msvcrt = SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=lambda *_: pytest.fail("locked"))
    _install_fake_lock_module(monkeypatch, "win32", "msvcrt", fake_msvcrt)

    assert not file_lock.shared_locks_supported()
    with pytest.raises(OSError, match="not supported"):
        file_lock.acquire_file_lock(_MemoryBinaryFile(), shared=True)


@pytest.mark.parametrize(
    ("code", "expected"),
    [(errno.EAGAIN, file_lock.LockContentionError), (errno.EIO, OSError)],
    ids=["contention", "unrelated"],
)
def test_flock_error_is_contention_or_propagates(
    monkeypatch: pytest.MonkeyPatch, code: int, expected: type[OSError]
) -> None:
    error = OSError(code, "flock failed")

    def flock(_fd: int, _flags: int) -> None:
        raise error

    fake_fcntl = SimpleNamespace(LOCK_EX=1, LOCK_NB=2, LOCK_UN=4, flock=flock)
    _install_fake_lock_module(monkeypatch, "linux", "fcntl", fake_fcntl)

    with pytest.raises(expected) as raised:
        file_lock.acquire_file_lock(_MemoryFile("x"))

    assert (raised.value is error) is (expected is OSError)


def test_try_lock_does_not_swallow_errors_from_the_protected_body(tmp_path) -> None:
    path = tmp_path / "lock"
    with (
        path.open("a+", encoding="utf-8") as handle,
        pytest.raises(file_lock.LockContentionError, match="body failure"),
        file_lock.try_file_lock(handle) as acquired,
    ):
        assert acquired
        raise file_lock.LockContentionError("body failure")


@pytest.mark.parametrize("timeout_s", [-1.0, float("inf"), float("nan")])
def test_wait_rejects_invalid_timeout(timeout_s: float) -> None:
    with pytest.raises(ValueError, match="finite and non-negative"):
        file_lock.wait_for_file_lock(_MemoryFile("x"), timeout_s=timeout_s)


def test_wait_shorter_than_the_grace_period_times_out_without_a_report(tmp_path: Path) -> None:
    reports: list[bool] = []
    path = tmp_path / "lock"

    # Two handles of one process contend under both flock and msvcrt.locking.
    with (
        path.open("a+", encoding="utf-8") as holder,
        path.open("a+", encoding="utf-8") as waiter,
        file_lock.nonblocking_file_lock(holder),
        pytest.raises(file_lock.LockTimeoutError, match="remained busy"),
    ):
        file_lock.wait_for_file_lock(waiter, timeout_s=0.0, on_wait=lambda: reports.append(True))

    assert reports == []


@pytest.mark.parametrize(("released_at", "expected"), [(1.5, []), (40.0, [2, 32])])
def test_wait_reports_after_the_grace_period_then_every_30_seconds(
    tmp_path, monkeypatch, released_at, expected
) -> None:
    clock = FileLockClock(monkeypatch)
    reports: list[int] = []
    path = tmp_path / "lock"
    with path.open("a+", encoding="utf-8") as holder, path.open("a+", encoding="utf-8") as waiter:
        file_lock.acquire_file_lock(holder)
        clock.steps[released_at] = lambda: file_lock.release_file_lock(holder)
        file_lock.wait_for_file_lock(
            waiter, timeout_s=60.0, on_wait=lambda: reports.append(int(clock.now))
        )
        file_lock.release_file_lock(waiter)

    assert reports == expected


def test_invocation_lock_probe_prunes_git_internals(tmp_path) -> None:
    expected = tmp_path / "run" / ".invocation-1.lock"
    ignored = tmp_path / ".git" / "objects" / "8d" / ".invocation-object.lock"
    expected.parent.mkdir()
    ignored.parent.mkdir(parents=True)
    expected.touch()
    ignored.touch()

    assert list(invocation_lock_paths(tmp_path)) == [expected]


@pytest.mark.parametrize("binary", [False, True])
def test_windows_preserved_empty_lock_uses_byte_zero_without_padding(monkeypatch, binary):
    handle = _MemoryBinaryFile() if binary else _MemoryFile()
    calls = []
    adapter = SimpleNamespace(
        LK_NBLCK=1,
        LK_UNLCK=2,
        locking=lambda fd, mode, count: calls.append((fd, mode, count, handle.tell())),
    )
    _install_fake_lock_module(monkeypatch, "win32", "msvcrt", adapter)
    file_lock.wait_for_file_lock(handle, timeout_s=0, preserve_contents=True)
    file_lock.release_file_lock(handle)
    assert handle.getvalue() == (b"" if binary else "")
    assert calls == [(7, 1, 1, 0), (7, 2, 1, 0)]


def test_preserved_empty_lock_contends_across_processes(tmp_path):
    path = tmp_path / "existing.lock"
    path.touch()
    probe = """
import sys
sys.path.insert(0, sys.argv[2])
from booley.core.file_lock import acquire_file_lock, release_file_lock, LockContentionError
with open(sys.argv[1], 'r+') as handle:
    try:
        acquire_file_lock(handle, preserve_contents=True)
    except LockContentionError:
        print('busy')
    else:
        release_file_lock(handle)
        print('acquired')
"""
    command = [
        sys.executable,
        "-c",
        probe,
        str(path),
        str(Path(__file__).resolve().parents[2] / "src"),
    ]
    with path.open("r+") as handle:
        file_lock.wait_for_file_lock(handle, timeout_s=0, preserve_contents=True)
        blocked = run_bounded_child(command, check=True)
        assert blocked.stdout.strip() == "busy"
        file_lock.release_file_lock(handle)
    available = run_bounded_child(command, check=True)
    assert available.stdout.strip() == "acquired"
    assert path.read_bytes() == b""
