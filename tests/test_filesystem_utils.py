"""Tests for ``booley.core.directories`` and ``booley.core.sharing_retry``."""

from __future__ import annotations

import errno
import os
import stat
import sys
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from booley.core.directories import RemovedDirectoryError, make_directories, run_roots, safe_rmtree
from booley.core.sharing_retry import (
    is_transient_sharing_error,
    link_file,
    open_with_sharing_retry,
    read_file_bytes,
    replace_file,
    unlink_file,
    write_file_text,
)
from tests.host_platform_fake import use_sys_platform
from tests.sandbox_venue_fake import mount_booley_dir
from tests.sharing_error_support import flaky
from tests.time_budget import hang_guard_s

# ---------------------------------------------------------------------------
# safe_rmtree
# ---------------------------------------------------------------------------


class TestSafeRmtree:
    def test_removes_a_nested_tree_with_read_only_files_and_ignores_a_missing_path(
        self, tmp_path: Path
    ):
        d = tmp_path / "target"
        (d / "sub").mkdir(parents=True)
        (d / "sub" / "nested.txt").write_text("world")
        locked = d / "readonly.txt"  # read-only files (e.g. git objects) still go
        locked.write_text("locked")
        locked.chmod(stat.S_IREAD)
        (d / "sub").chmod(0o555)  # a read-only folder (a pinned Simulation generation) goes too
        if os.access(d / "sub", os.W_OK):
            (d / "sub").chmod(0o755)
            pytest.skip("this host does not enforce permission bits")

        safe_rmtree(str(d))
        assert not d.exists()
        safe_rmtree(str(d))

    def test_refuses_a_git_root_unless_protection_is_off(self, tmp_path: Path):
        d = tmp_path / "repo"
        git = d / ".git"
        git.mkdir(parents=True)
        (git / "HEAD").write_text("ref: refs/heads/main")

        with pytest.raises(ValueError, match="refusing to remove git root"):
            safe_rmtree(d)
        assert d.exists()

        safe_rmtree(d, protect_git_root=False)
        assert not d.exists()

    @pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX symlinks")
    def test_error_handler_never_chmods_a_symlink_target(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A failed unlink of a link must not change the mode of what it points at."""
        real = tmp_path / "real-login"
        real.write_text("secret")
        real.chmod(0o600)
        d = tmp_path / "target"
        d.mkdir()
        link = d / "auth.json"
        link.symlink_to(real)

        def failing_rmtree(path, onerror):
            onerror(Path.unlink, str(link), None)

        monkeypatch.setattr("booley.core.directories.shutil.rmtree", failing_rmtree)
        # The handler retries ``func`` (unlink), which removes the link itself.
        safe_rmtree(d)

        assert stat.S_IMODE(real.stat().st_mode) == 0o600
        assert real.exists()

    def test_error_handler_never_chmods_a_simulated_windows_junction(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from tests.reparse_point_support import mark_reparse_points

        d = tmp_path / "target"
        junction = d / "junction_dir"
        junction.mkdir(parents=True)
        # Keep the simulated junction non-empty so Windows pre-strip rmdir() fails
        # with OSError and safe_rmtree exercises the _on_error junction guard.
        (junction / "inside.txt").write_bytes(b"target")
        mark_reparse_points(monkeypatch, [junction], reparse_tag=0xA0000003)

        chmod_calls: list[Path] = []
        retried: list[str] = []
        monkeypatch.setattr(Path, "chmod", lambda self, mode: chmod_calls.append(self))

        def failing_rmtree(path, onerror):
            onerror(retried.append, str(junction), None)

        monkeypatch.setattr("booley.core.directories.shutil.rmtree", failing_rmtree)
        with monkeypatch.context() as windows:
            use_sys_platform(windows, windows=True)
            safe_rmtree(d)

        assert chmod_calls == []
        assert retried == [str(junction)]


# ---------------------------------------------------------------------------
# replace_file
# ---------------------------------------------------------------------------


class TestMakeDirectories:
    def test_creates_subdirectories_in_an_existing_booley_directory(self, tmp_path):
        booley_dir = tmp_path / "checkout" / ".booley"
        booley_dir.mkdir(parents=True)
        target = booley_dir / "build" / "flow-reports" / "lint" / "1"

        with run_roots(tmp_path / "checkout", booley_dir):
            make_directories(target)

        assert target.is_dir()

    def test_creates_a_booley_directory_inside_an_existing_checkout(self, tmp_path):
        target = tmp_path / "checkout" / ".booley" / "build" / "edalize"
        target.parent.parent.parent.mkdir()

        make_directories(target)

        assert target.is_dir()

    def test_refuses_to_recreate_a_removed_checkout(self, tmp_path):
        checkout = tmp_path / "checkout"

        with pytest.raises(RemovedDirectoryError) as caught:
            make_directories(checkout / ".booley" / "build" / "flow-reports")

        assert caught.value.directory == checkout
        assert str(checkout) in str(caught.value)
        assert not checkout.exists()

    def test_refuses_a_removed_run_root_only_while_the_run_lasts(self, tmp_path):
        checkout = tmp_path / "checkout"
        booley_dir = checkout / "data"
        checkout.mkdir()

        with run_roots(checkout, booley_dir), pytest.raises(RemovedDirectoryError) as caught:
            make_directories(booley_dir / "build" / "flow-reports")

        assert caught.value.directory == booley_dir
        assert not booley_dir.exists()
        make_directories(booley_dir / "build" / "flow-reports")
        assert (booley_dir / "build" / "flow-reports").is_dir()

    def test_durable_publication_refuses_to_recreate_a_removed_checkout(self, tmp_path):
        from booley.flows.artifact_durability import durable_create

        checkout = tmp_path / "checkout"

        with pytest.raises(RemovedDirectoryError):
            durable_create(checkout / ".booley" / "build" / "flow-reports" / "run.log", b"x")

        assert not checkout.exists()

    def test_a_file_in_the_way_still_fails(self, tmp_path):
        (tmp_path / "taken").write_bytes(b"")

        with pytest.raises(FileExistsError):
            make_directories(tmp_path / "taken")


def _windows_permission_error(winerror: int) -> PermissionError:
    """Build the PermissionError Windows raises; POSIX lacks the winerror field."""
    exc = PermissionError(13, "Access is denied")
    exc.winerror = winerror  # type: ignore[attr-defined]
    return exc


def _fail_first(
    monkeypatch: pytest.MonkeyPatch, method: str, path: Path, failures: list[OSError]
) -> list[int]:
    """Make ``Path.<method>`` on *path* raise each of *failures* in turn, then run for real.

    Returns one entry per call made on *path*.
    """
    real = getattr(Path, method)
    calls: list[int] = []

    # A plain function so Path binds it as a method.
    def flaky_method(self: Path, *args: object, **kwargs: object):
        if self != path:
            return real(self, *args, **kwargs)
        calls.append(1)
        if len(calls) <= len(failures):
            raise failures[len(calls) - 1]
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, flaky_method)
    return calls


def _operation(
    op: str, tmp_path: Path, delays: list[float]
) -> tuple[str, Path, Callable[[], object], Callable[[object], bool]]:
    """Return the ``Path`` method *op* uses, the path it runs on, the call, and its effect check."""
    if op == "replace":
        source, destination = tmp_path / "new", tmp_path / "record.json"
        source.write_bytes(b"new")
        return (
            "replace",
            source,
            lambda: replace_file(source, destination, sleep=delays.append),
            lambda _: destination.read_bytes() == b"new",
        )
    if op == "unlink":
        entry = tmp_path / "entry"
        entry.write_bytes(b"x")
        return (
            "unlink",
            entry,
            lambda: unlink_file(entry, sleep=delays.append),
            lambda _: not entry.exists(),
        )
    record = tmp_path / "record.json"
    if op == "write":
        return (
            "write_text",
            record,
            lambda: write_file_text(record, "payload", sleep=delays.append),
            lambda _: record.read_bytes() == b"payload",
        )
    record.write_bytes(b"payload")
    if op == "link":
        target = tmp_path / "gate"
        return (
            "hardlink_to",
            target,
            lambda: link_file(target, record, sleep=delays.append),
            lambda _: target.read_bytes() == b"payload",
        )
    return (
        "open",
        record,
        lambda: read_file_bytes(record, sleep=delays.append),
        lambda result: result == b"payload",
    )


OPERATIONS = pytest.mark.parametrize("op", ["replace", "unlink", "read", "write", "link"])


@OPERATIONS
def test_retries_transient_sharing_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str
):
    delays: list[float] = []
    method, path, run, effect = _operation(op, tmp_path, delays)
    errors = [_windows_permission_error(code) for code in (5, 32, 32)]
    calls = _fail_first(monkeypatch, method, path, errors)

    assert effect(run())
    assert len(calls) == 4
    assert len(delays) == 3


@OPERATIONS
def test_gives_up_after_bounded_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str):
    delays: list[float] = []
    method, path, run, _ = _operation(op, tmp_path, delays)
    calls = _fail_first(monkeypatch, method, path, [_windows_permission_error(32)] * 100)

    with pytest.raises(PermissionError):
        run()
    assert len(calls) == len(delays) + 1
    assert sum(delays) < 2.0


@OPERATIONS
def test_does_not_retry_posix_permission_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str
):
    delays: list[float] = []
    method, path, run, _ = _operation(op, tmp_path, delays)
    calls = _fail_first(monkeypatch, method, path, [PermissionError(13, "Permission denied")])

    with monkeypatch.context() as host:
        if sys.platform != "win32":
            mount_booley_dir(host, tmp_path, "ext4")
        if op in ("read", "write"):
            # On Windows, open paths treat a bare EACCES as a transient C-runtime
            # sharing error; on POSIX native mounts, none of the primitives retry it.
            use_sys_platform(host, windows=False)
        with pytest.raises(PermissionError):
            run()
    assert len(calls) == 1
    assert delays == []


def test_read_file_bytes_keeps_a_missing_file_missing(tmp_path: Path):
    delays: list[float] = []
    with pytest.raises(FileNotFoundError):
        read_file_bytes(tmp_path / "missing.json", sleep=delays.append)
    assert delays == []


def test_retries_bare_eacces_from_the_windows_c_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Windows open() goes through the C runtime, which reports a sharing
    violation as plain EACCES with no winerror (#2352)."""
    path = tmp_path / "record.json"
    path.write_bytes(b"payload")
    bare = PermissionError(errno.EACCES, "Permission denied")
    delays: list[float] = []
    with monkeypatch.context() as windows:
        use_sys_platform(windows, windows=True)
        calls = _fail_first(windows, "open", path, [bare] * 3)
        assert read_file_bytes(path, sleep=delays.append) == b"payload"
    assert len(calls) == 4
    assert len(delays) == 3

    delays.clear()
    with monkeypatch.context() as windows:
        use_sys_platform(windows, windows=True)
        persistent = _fail_first(windows, "open", path, [bare] * 100)
        with pytest.raises(PermissionError):
            read_file_bytes(path, sleep=delays.append)
    assert len(persistent) == len(delays) + 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing semantics only")
def test_waits_out_a_real_open_reader_on_windows(tmp_path: Path):
    source, destination = tmp_path / "new", tmp_path / "record.json"
    source.write_text("new")
    destination.write_text("old")
    reader = destination.open("rb")
    closer = threading.Timer(0.1, reader.close)
    closer.start()
    try:
        replace_file(source, destination)
    finally:
        closer.join(timeout=hang_guard_s())
        reader.close()
    assert destination.read_text() == "new"


def test_open_with_sharing_retry_retries_transient_errors():
    opener, calls = flaky(lambda: "handle", 3)
    delays: list[float] = []
    assert open_with_sharing_retry(opener, Path("held.json"), sleep=delays.append) == "handle"
    assert calls == [4]
    assert len(delays) == 3


def test_open_with_sharing_retry_raises_lasting_error_and_keeps_other_errors(
    monkeypatch: pytest.MonkeyPatch,
):
    path = Path("held.json")
    opener, calls = flaky(lambda: "handle", 1000)
    delays: list[float] = []
    with pytest.raises(PermissionError) as lasting:
        open_with_sharing_retry(opener, path, sleep=delays.append)
    assert lasting.value.winerror == 32  # type: ignore[attr-defined]
    assert calls[0] == len(delays) + 1 > 1

    use_sys_platform(monkeypatch, windows=False)
    for error in (
        FileNotFoundError(errno.ENOENT, "missing"),
        OSError(errno.ELOOP, "symlink"),
        PermissionError(errno.EACCES, "Permission denied"),
    ):
        attempts: list[int] = []

        def failing(error: OSError = error, attempts: list[int] = attempts):
            attempts.append(1)
            raise error

        with pytest.raises(type(error)):
            open_with_sharing_retry(failing, path, sleep=delays.append)
        assert attempts == [1]


def test_unlink_file_missing_ok_ignores_absent_path(tmp_path: Path):
    absent = tmp_path / "absent"
    unlink_file(absent, missing_ok=True)
    with pytest.raises(FileNotFoundError):
        unlink_file(absent)


_REMAPPED_FILESYSTEMS = (
    "9p",
    "virtiofs",
    "grpcfuse",
    "fuse.grpcfuse",
    "osxfs",
    "fuse.osxfs",
    "fakeowner",
    "drvfs",
)


_REMAPPED_EACCES_OPS = pytest.mark.parametrize("op", ["replace", "unlink", "write", "read"])


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX mount table names POSIX paths")
@_REMAPPED_EACCES_OPS
@pytest.mark.parametrize("filesystem", _REMAPPED_FILESYSTEMS)
def test_retries_bare_eacces_on_remapped_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str, filesystem: str
):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    mount_booley_dir(monkeypatch, work_dir, filesystem)
    use_sys_platform(monkeypatch, platform="linux")
    delays: list[float] = []
    method, path, run, effect = _operation(op, work_dir, delays)
    bare = PermissionError(errno.EACCES, "Permission denied")
    calls = _fail_first(monkeypatch, method, path, [bare, bare])

    assert effect(run())
    assert len(calls) == 3
    assert len(delays) == 2


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX mount table names POSIX paths")
@pytest.mark.parametrize("op", ["replace", "unlink"])
def test_retries_bare_eacces_for_symlink_on_remapped_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str
):
    native_dir = tmp_path / "native"
    remapped_dir = tmp_path / "remapped"
    native_dir.mkdir()
    remapped_dir.mkdir()
    target = native_dir / "real.json"
    target.write_bytes(b"real")
    link = remapped_dir / "link.json"
    link.symlink_to(target)

    mount_booley_dir(monkeypatch, remapped_dir, "9p")
    use_sys_platform(monkeypatch, platform="linux")
    delays: list[float] = []
    bare = PermissionError(errno.EACCES, "Permission denied")
    if op == "replace":
        source = remapped_dir / "staged.json"
        source.write_bytes(b"updated")
        calls = _fail_first(monkeypatch, "replace", source, [bare, bare])
        replace_file(source, link, sleep=delays.append)
        assert not link.is_symlink()
        assert link.read_bytes() == b"updated"
    else:
        calls = _fail_first(monkeypatch, "unlink", link, [bare, bare])
        unlink_file(link, sleep=delays.append)
        assert not link.exists() and not link.is_symlink()
    assert len(calls) == 3
    assert len(delays) == 2


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX mount table names POSIX paths")
@_REMAPPED_EACCES_OPS
def test_exhausted_bare_eacces_raises_on_remapped_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str
):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    mount_booley_dir(monkeypatch, work_dir, "9p")
    use_sys_platform(monkeypatch, platform="linux")
    delays: list[float] = []
    method, path, run, _ = _operation(op, work_dir, delays)
    bare = PermissionError(errno.EACCES, "Permission denied")
    calls = _fail_first(monkeypatch, method, path, [bare] * 100)

    with pytest.raises(PermissionError):
        run()
    assert len(calls) == len(delays) + 1 > 1
    assert sum(delays) < 2.0


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX mount table names POSIX paths")
@_REMAPPED_EACCES_OPS
@pytest.mark.parametrize(
    ("filesystem", "err_no"),
    [("ext4", errno.EACCES), ("tmpfs", errno.EACCES), (None, errno.EACCES), ("9p", errno.EPERM)],
    ids=["ext4-eacces", "tmpfs-eacces", "unreadable-eacces", "9p-eperm"],
)
def test_does_not_retry_bare_eacces_on_native_or_unknown_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str, filesystem: str | None, err_no: int
):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    mount_booley_dir(monkeypatch, work_dir, filesystem)
    use_sys_platform(monkeypatch, platform="linux")
    delays: list[float] = []
    method, path, run, _ = _operation(op, work_dir, delays)
    calls = _fail_first(monkeypatch, method, path, [PermissionError(err_no, "denied")])

    with pytest.raises(PermissionError):
        run()
    assert len(calls) == 1
    assert delays == []


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="requires non-root POSIX directory search permissions",
)
def test_unsearchable_parent_preserves_original_error_in_classifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    locked = tmp_path / "locked"
    locked.mkdir()
    destination = locked / "target.json"
    source = tmp_path / "staged.json"
    source.write_bytes(b"payload")
    mount_booley_dir(monkeypatch, tmp_path, "ext4")
    use_sys_platform(monkeypatch, platform="linux")
    original = PermissionError(errno.EACCES, "original-replace-denied")
    locked.chmod(0o600)
    try:
        assert is_transient_sharing_error(original, destination) is False
        _fail_first(monkeypatch, "replace", source, [original])
        with pytest.raises(PermissionError) as exc_info:
            replace_file(source, destination, sleep=lambda _: None)
        assert exc_info.value is original
    finally:
        locked.chmod(0o700)
