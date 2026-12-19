"""Boundary tests for conservative process-liveness checks."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import symlink_or_skip
from tests.execution_test_support import wait_for
from tests.path_tool_fake import PathToolFake
from tests.time_budget import hang_guard_s
from tests.windows_job_fake import WindowsJobFake

from booley.runtime import pid as runtime_pid


def _write_proc_entry(
    root: Path, pid: int, *, state: str, start_ticks: int, namespace: str
) -> None:
    proc = root / str(pid)
    (proc / "ns").mkdir(parents=True, exist_ok=True)
    fields_4_through_21 = ["1", *(["0"] * 17)]
    stat = f"{pid} (python worker) {state} {' '.join(fields_4_through_21)} {start_ticks}\n"
    (proc / "stat").write_text(stat, encoding="utf-8")
    (proc / "ns" / "pid").unlink(missing_ok=True)
    (proc / "ns" / "pid").symlink_to(namespace)


@pytest.mark.parametrize(
    ("options", "alive"),
    [
        pytest.param({}, True, id="live"),
        pytest.param({"exit_codes": {1234: 0}}, False, id="exited"),
        pytest.param({"fail": "open"}, True, id="access-denied"),
        pytest.param({"gone": [1234]}, False, id="gone"),
    ],
)
def test_windows_liveness(
    monkeypatch: pytest.MonkeyPatch, options: dict[str, object], alive: bool
) -> None:
    WindowsJobFake.install(monkeypatch, **options)

    assert runtime_pid.is_pid_alive(1234) is alive


def test_windows_helpers_refuse_other_platforms(monkeypatch: pytest.MonkeyPatch) -> None:
    # private (both helpers): every caller checks the platform first, so no public entry point
    # reaches these guards.
    monkeypatch.setattr(runtime_pid.sys, "platform", "linux")

    with pytest.raises(OSError, match="Windows-only"):
        runtime_pid._windows_pid_alive(1234)
    with pytest.raises(OSError, match="Windows-only"):
        runtime_pid._windows_process_identity(1234)


def test_posix_permission_denied_is_conservatively_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(_pid: int, _signal: int) -> None:
        raise PermissionError

    monkeypatch.setattr(runtime_pid.sys, "platform", "linux")
    monkeypatch.setattr(runtime_pid.os, "kill", deny, raising=False)

    assert runtime_pid.is_pid_alive(1234) is True


def test_posix_zombie_is_not_alive() -> None:
    if sys.platform != "linux":
        pytest.skip("Linux /proc process states are required")
    # Kept on Popen: needs the exited-but-unreaped child to observe its zombie state.
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        stat = Path(f"/proc/{child.pid}/stat")
        wait_for(
            lambda: stat.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] == "Z",
            failure="child did not become a zombie",
        )

        assert runtime_pid.is_pid_alive(child.pid) is False
    finally:
        child.wait(timeout=hang_guard_s())


def test_observation_distinguishes_zombie_and_reused_pid(tmp_path: Path) -> None:
    (tmp_path / "self" / "ns").mkdir(parents=True, exist_ok=True)
    symlink_or_skip(tmp_path / "self" / "ns" / "pid", "pid:[10]")
    _write_proc_entry(tmp_path, 123, state="S", start_ticks=100, namespace="pid:[10]")
    identity = runtime_pid.capture_process_identity(123, proc_root=tmp_path)
    assert identity == runtime_pid.ProcessIdentity(
        pid=123, identity_scope="pid:[10]", start_token=100
    )
    assert runtime_pid.observe_process(identity, proc_root=tmp_path).state is runtime_pid.RUNNING

    (tmp_path / "123" / "stat").unlink()
    _write_proc_entry(tmp_path, 123, state="Z", start_ticks=100, namespace="pid:[10]")
    assert runtime_pid.observe_process(identity, proc_root=tmp_path).state is runtime_pid.ZOMBIE

    (tmp_path / "123" / "stat").unlink()
    (tmp_path / "123" / "ns" / "pid").unlink()
    _write_proc_entry(tmp_path, 123, state="S", start_ticks=101, namespace="pid:[10]")
    assert runtime_pid.observe_process(identity, proc_root=tmp_path).state is runtime_pid.REUSED

    (tmp_path / "123" / "stat").unlink()
    assert runtime_pid.observe_process(identity, proc_root=tmp_path).state is runtime_pid.DEAD


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("cross-namespace-missing-pid", id="cross-namespace-missing-pid"),
        pytest.param("cross-namespace-colliding-pid", id="cross-namespace-colliding-pid"),
        pytest.param("non-linux-default-proc", id="non-linux-default-proc"),
    ],
)
def test_procfs_cross_namespace_observer_returns_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "non-linux-default-proc":
        try:
            real_ns = str(Path("/proc/self/ns/pid").readlink())
        except OSError:
            real_ns = "pid:[10]"
        monkeypatch.setattr(runtime_pid.sys, "platform", "darwin")
        identity = runtime_pid.ProcessIdentity(
            pid=_NO_SUCH_PID, identity_scope=real_ns, start_token=100
        )
        assert runtime_pid.observe_process(identity).state is runtime_pid.UNKNOWN
        return

    (tmp_path / "self" / "ns").mkdir(parents=True, exist_ok=True)
    symlink_or_skip(tmp_path / "self" / "ns" / "pid", "pid:[20]")
    if case == "cross-namespace-colliding-pid":
        _write_proc_entry(tmp_path, 123, state="S", start_ticks=100, namespace="pid:[20]")
    identity = runtime_pid.ProcessIdentity(pid=123, identity_scope="pid:[10]", start_token=100)
    assert runtime_pid.observe_process(identity, proc_root=tmp_path).state is runtime_pid.UNKNOWN


def _identity_payload(**fields: object) -> dict[str, object]:
    return {"pid": 123, "pid_namespace": "pid:[10]", "start_ticks": 100, **fields}


def _kind_payload(kind: str) -> dict[str, object]:
    return {"pid": 123, "identity_kind": kind, "identity_scope": "pid:[10]", "start_token": 100}


_PROCFS_IDENTITY = runtime_pid.ProcessIdentity(pid=123, identity_scope="pid:[10]", start_token=100)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (_PROCFS_IDENTITY.to_payload(), _PROCFS_IDENTITY),
        (_identity_payload(), _PROCFS_IDENTITY),
        (_identity_payload(pid=True), None),
        (_kind_payload("unknown"), None),
        (
            _identity_payload(pid_namespace="windows"),
            runtime_pid.ProcessIdentity(123, "windows", 100, "windows-creation-time"),
        ),
        (
            _identity_payload(pid_namespace="ps:darwin"),
            runtime_pid.ProcessIdentity(123, "ps:darwin", 100, "posix-ps-start"),
        ),
        (_kind_payload("windows-creation-time"), None),
        (_kind_payload("posix-ps-start"), None),
    ],
)
def test_process_identity_owns_protocol_serialization(
    payload: dict[str, object], expected: runtime_pid.ProcessIdentity | None
) -> None:
    assert _PROCFS_IDENTITY.to_payload() == _kind_payload("linux-procfs-start")
    assert runtime_pid.ProcessIdentity.from_payload(payload) == expected


@pytest.mark.parametrize(
    ("change", "state"),
    [
        pytest.param(lambda fake: None, runtime_pid.RUNNING, id="unchanged"),
        pytest.param(lambda fake: fake.exit_codes.update({123: 0}), runtime_pid.DEAD, id="exited"),
        pytest.param(
            lambda fake: fake.created.update({123: 101}), runtime_pid.REUSED, id="reused"
        ),
        pytest.param(lambda fake: fake.gone.add(123), runtime_pid.DEAD, id="gone"),
        pytest.param(
            lambda fake: setattr(fake, "fail", "open"), runtime_pid.UNKNOWN, id="unreadable"
        ),
        pytest.param(None, runtime_pid.UNKNOWN, id="observed-on-another-platform"),
    ],
)
def test_windows_observation(
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[WindowsJobFake], object] | None,
    state: runtime_pid.ProcessState,
) -> None:
    fake = WindowsJobFake.install(monkeypatch, created={123: 100})
    identity = runtime_pid.capture_process_identity(123)
    assert identity == runtime_pid.ProcessIdentity(123, "windows", 100, "windows-creation-time")

    if change is None:
        monkeypatch.setattr(sys, "platform", "linux")
    else:
        change(fake)

    assert runtime_pid.observe_process(identity).state is state


_STARTED = "Mon Sep 11 12:00:00 2026\n"
_NO_SUCH_PID = 4_194_305  # above Linux's largest pid_max
_NEEDS_PS_LAUNCHER = pytest.mark.skipif(sys.platform == "win32", reason="POSIX ps and kill")


def _fake_ps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PathToolFake:
    """A ``ps`` on ``PATH`` for a host that has no ``/proc``."""
    ps = PathToolFake.install(tmp_path, "ps", monkeypatch)
    monkeypatch.setattr(sys, "platform", "darwin")
    return ps


@_NEEDS_PS_LAUNCHER
@pytest.mark.parametrize(
    ("pid", "later", "state"),
    [
        pytest.param(os.getpid(), {"stdout": _STARTED}, runtime_pid.RUNNING, id="running"),
        pytest.param(
            os.getpid(), {"stdout": "Tue Sep 12 12:00:00 2026\n"}, runtime_pid.REUSED, id="reused"
        ),
        pytest.param(os.getpid(), {"returncode": 1}, runtime_pid.UNKNOWN, id="unreadable"),
        pytest.param(_NO_SUCH_PID, {"returncode": 1}, runtime_pid.DEAD, id="dead"),
    ],
)
def test_portable_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pid: int,
    later: dict[str, Any],
    state: runtime_pid.ProcessState,
) -> None:
    ps = _fake_ps(tmp_path, monkeypatch)
    ps.answer("lstart=", stdout=_STARTED)
    ps.answer("lstart=", **later)

    identity = runtime_pid.capture_process_identity(pid)

    assert identity is not None
    assert (identity.identity_scope, identity.identity_kind) == ("ps:darwin", "posix-ps-start")
    assert runtime_pid.observe_process(identity).state is state


@_NEEDS_PS_LAUNCHER
@pytest.mark.parametrize("ps_found", [True, False], ids=["ps-fails", "no-ps"])
def test_portable_identity_capture_needs_a_usable_ps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ps_found: bool
) -> None:
    _fake_ps(tmp_path, monkeypatch).answer("lstart=", returncode=1)
    if not ps_found:
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))

    assert runtime_pid.capture_process_identity(123) is None
