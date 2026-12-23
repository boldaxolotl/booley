"""Tests for host-wide Docker lifecycle serialization."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest

from booley.core.file_lock import LockContentionError, acquire_file_lock, release_file_lock
from booley.runtime import lifecycle_lock
from tests.file_lock_clock_fake import FileLockClock
from tests.lifecycle_lock_support import held_lifecycle_lock


@pytest.fixture
def lock_path(tmp_path: Path) -> Path:
    """The lock file under the config directory the autouse isolation fixture selects."""
    return tmp_path / "host-config" / "locks" / "docker-lifecycle.lock"


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode policy")
@pytest.mark.parametrize("root_exists", [True, False], ids=["existing-root", "missing-root"])
def test_host_lifecycle_lock_keeps_its_directories_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_exists: bool
) -> None:
    xdg_root = tmp_path / "config"
    if root_exists:
        xdg_root.mkdir(mode=0o755)
        xdg_root.chmod(0o755)
    booley_config = xdg_root / "booley"
    # The autouse config directory's parent always exists; this test chooses whether it does.
    monkeypatch.setattr(lifecycle_lock, "config_dir", lambda: booley_config)

    original_umask = os.umask(0o002)
    try:
        with lifecycle_lock.host_lifecycle_lock("session up"):
            pass
    finally:
        os.umask(original_umask)

    assert stat.S_IMODE(xdg_root.stat().st_mode) == (0o755 if root_exists else 0o700)
    assert stat.S_IMODE(booley_config.stat().st_mode) == 0o700
    assert stat.S_IMODE((booley_config / "locks").stat().st_mode) == 0o700


def test_host_lifecycle_lock_names_its_owner_after_the_grace_period(
    lock_path, monkeypatch, caplog
) -> None:
    clock = FileLockClock(monkeypatch)
    lock_path.parent.mkdir(parents=True)
    with lock_path.open("a+", encoding="utf-8") as holder:
        holder.write("pid=41 operation=booley init\n")
        holder.flush()
        acquire_file_lock(holder)
        early: list[str] = []
        clock.steps[1.5] = lambda: early.extend(caplog.messages or ["silent"])
        clock.steps[3.0] = lambda: release_file_lock(holder)
        with lifecycle_lock.host_lifecycle_lock("session up"):
            pass

    owner = "another Booley command" if os.name == "nt" else "pid=41 operation=booley init"
    assert early == ["silent"]
    assert caplog.messages == [f"host Docker lifecycle is busy ({owner}); waiting up to 120s"]
    assert lock_path.read_text(encoding="utf-8") == f"pid={os.getpid()} operation=session up\n"


def test_host_lifecycle_lock_does_not_reclassify_body_error() -> None:
    body_error = LockContentionError("inner resource is busy")

    with (
        pytest.raises(LockContentionError, match="inner resource is busy") as raised,
        lifecycle_lock.host_lifecycle_lock("session refresh"),
    ):
        raise body_error

    assert raised.value is body_error


@pytest.mark.parametrize(
    ("owner", "shown"),
    [
        pytest.param("pid=41 operation=booley init", "pid=41 operation=booley init", id="text"),
        pytest.param("\0pid=41 operation=booley init", "another Booley command", id="nul"),
    ],
)
def test_host_lifecycle_lock_timeout_names_readable_owner(
    lock_path: Path, owner: str, shown: str
) -> None:
    expected = "another Booley command" if os.name == "nt" else shown

    with (
        held_lifecycle_lock(lock_path, owner),
        pytest.raises(
            lifecycle_lock.LifecycleLockError,
            match=rf"\({re.escape(expected)}\).*timed out after waiting 0s",
        ),
        lifecycle_lock.host_lifecycle_lock("session command", wait_timeout_s=0),
    ):
        pass


def test_lock_owner_falls_back_when_contended_file_cannot_be_read() -> None:
    class UnreadableOwner:
        def seek(self, _offset: int) -> None:
            raise OSError("locked byte cannot be read")

    # Only a Windows byte-range lock makes the contended read raise; no POSIX run of
    # `host_lifecycle_lock` reaches this fallback.
    assert lifecycle_lock._lock_owner(UnreadableOwner()) == "another Booley command"
