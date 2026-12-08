"""Owned subprocess-group lifecycle contracts."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from tests.time_budget import hang_guard_s, scaled
from tests.windows_job_fake import JOB, FakeLeader, WindowsJobFake

from booley.runtime import platform_paths, process_group

_SIGTERM, _SIGKILL, _GROUP, _EMPTY = 15, 9, 417, 418


@pytest.fixture
def killpg_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """A POSIX host, even on Windows, whose ``os.killpg`` records ``(group, signal)``."""
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(process_group.signal, "SIGTERM", _SIGTERM, raising=False)
    monkeypatch.setattr(process_group.signal, "SIGKILL", _SIGKILL, raising=False)
    monkeypatch.setattr(process_group.sys, "platform", "linux")

    def killpg(pgid: int, sig: int) -> None:
        calls.append((pgid, sig))
        if (pgid, sig) == (_EMPTY, 0):
            raise ProcessLookupError

    monkeypatch.setattr(process_group.os, "killpg", killpg, raising=False)
    return calls


def test_windows_spawn_uses_new_process_group() -> None:
    assert process_group.new_group_kwargs(is_windows=True) == {"creationflags": 0x200}
    # An owned child also starts suspended (0x4), until it is in its job.
    assert process_group.owned_group_kwargs(is_windows=True) == {"creationflags": 0x204}


@pytest.mark.parametrize("job", ["none", "create", "assign"])
@pytest.mark.parametrize("taskkill_returncode", [0, 1])
def test_windows_termination_targets_tree_after_leader_exit_or_taskkill_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    taskkill_returncode: int,
    job: str,
) -> None:
    """Without a job, whether none was asked for or none could be had, the tree is walked."""
    caplog.set_level(logging.DEBUG, logger=process_group.__name__)
    fake = WindowsJobFake.install(monkeypatch, fail=job, taskkill_returncode=taskkill_returncode)
    process = FakeLeader(417, returncode=0)
    group = process_group.ProcessGroup(417)
    if job != "none":
        group = process_group.own_process_group(process)

    process_group.terminate_process_group(process, group, is_windows=True)

    assert fake.taskkills == [
        (["taskkill", "/T", "/PID", "417"], 10),
        (["taskkill", "/F", "/T", "/PID", "417"], 10),
    ]
    if job != "none":
        assert fake.resumed == [417]
        assert f"could not {job} " in caplog.text


@pytest.mark.parametrize(
    ("options", "requested", "terminated"),
    [
        pytest.param({}, [], False, id="members-exited"),
        pytest.param({"members": [501, 502]}, ["501", "502"], True, id="members-running"),
        pytest.param(
            {"members": [501, 502], "outsiders": [502]}, ["501"], True, id="outsider-listed"
        ),
        pytest.param(
            {"members": [501], "on_request": lambda fake: fake.members.clear()},
            ["501"],
            False,
            id="members-exit-on-request",
        ),
        pytest.param({"members": [501], "fail": "truncate"}, ["501"], True, id="list-truncated"),
        pytest.param({"members": [501], "fail": "query"}, [], True, id="job-unreadable"),
        pytest.param({"members": [501], "fail": "terminate"}, ["501"], True, id="kill-refused"),
    ],
)
def test_windows_job_stops_its_members_and_reports_an_emptied_tree(
    monkeypatch: pytest.MonkeyPatch,
    options: dict[str, object],
    requested: list[str],
    terminated: bool,
) -> None:
    fake = WindowsJobFake.install(monkeypatch, **options)
    process = FakeLeader(501, returncode=0)
    group = process_group.own_process_group(process)
    assert fake.events[:2] == ["assign", "resume"], "the child ran before it was in the job"
    assert process_group.capture_process_group(process) is group

    process_group.terminate_process_group(process, group, grace_seconds=0.1, is_windows=True)

    arguments = [part for pid in requested for part in ("/PID", pid)]
    assert [command for command, _ in fake.taskkills] == (
        [["taskkill", *arguments]] if requested else []
    )
    assert ("terminate" in fake.events) is terminated
    process_group.release_process_group(process)
    assert fake.events[-1] == f"close {JOB}"
    assert process_group.capture_process_group(process) == process_group.ProcessGroup(501)


def test_windows_job_released_during_a_stop_closes_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = FakeLeader(501, returncode=0)
    fake = WindowsJobFake.install(
        monkeypatch,
        members=[501],
        on_request=lambda _: process_group.release_process_group(process),
    )
    group = process_group.own_process_group(process)

    process_group.terminate_process_group(process, group, grace_seconds=0, is_windows=True)

    assert fake.events.index("terminate") < fake.events.index(f"close {JOB}")
    closed = list(fake.events)
    # A late stop on the closed job touches no handle and sends nothing more.
    process_group.terminate_process_group(process, group, grace_seconds=0, is_windows=True)
    process_group.force_group_termination(process, group, is_windows=True)
    assert fake.events == closed
    assert len(fake.taskkills) == 1


@pytest.mark.parametrize("fail", ["open", "resume"])
def test_a_windows_child_that_cannot_be_resumed_is_killed(
    monkeypatch: pytest.MonkeyPatch, fail: str, tmp_path
) -> None:
    fake = WindowsJobFake.install(monkeypatch, fail=fail)
    process = FakeLeader(501)
    with (tmp_path / "out").open("wb") as pipe:
        process.stdout = pipe

        with pytest.raises(OSError, match=f"could not {fail} process 501"):
            process_group.own_process_group(process)

        assert process.killed and pipe.closed
    assert (f"close {JOB}" in fake.events) is (fail == "resume"), "the unused job leaked"


def test_force_signal_uses_captured_group_after_direct_child_exit(
    killpg_calls: list[tuple[int, int]],
) -> None:
    process = type("Process", (), {"pid": 999, "returncode": 0, "kill": lambda self: None})()

    process_group.force_async_process_group_now(process, process_group.ProcessGroup(_GROUP))

    assert killpg_calls == [(_GROUP, _SIGKILL)]


def test_uncertain_posix_group_liveness_is_treated_as_alive(
    monkeypatch: pytest.MonkeyPatch, killpg_calls: list[tuple[int, int]]
) -> None:
    process = type("Process", (), {"poll": lambda self: 0})()

    def killpg(pgid: int, sig: int) -> None:
        killpg_calls.append((pgid, sig))
        if sig == 0:
            raise PermissionError

    monkeypatch.setattr(process_group.os, "killpg", killpg, raising=False)

    process_group.terminate_process_group(
        process, process_group.ProcessGroup(_GROUP), is_windows=False
    )

    assert killpg_calls == [(_GROUP, _SIGTERM), (_GROUP, 0), (_GROUP, _SIGKILL)]


def test_sync_timeout_forces_group_and_reaps_direct_child(
    killpg_calls: list[tuple[int, int]],
) -> None:

    class Process:
        def __init__(self) -> None:
            self.waits: list[float] = []

        def poll(self) -> None:
            return None

        def wait(self, *, timeout: float) -> int:
            self.waits.append(timeout)
            if len(self.waits) == 1:
                raise subprocess.TimeoutExpired("leader", timeout)
            return 0

    process = Process()

    process_group.terminate_process_group(
        process, process_group.ProcessGroup(_GROUP), grace_seconds=0.25, is_windows=False
    )

    assert process.waits == [0.25, 5]
    assert killpg_calls == [(_GROUP, _SIGTERM), (_GROUP, 0), (_GROUP, _SIGKILL)]


@pytest.mark.asyncio
async def test_async_graceful_termination_uses_captured_group(
    killpg_calls: list[tuple[int, int]],
) -> None:
    class Process:
        pid = 999
        returncode = None

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    await process_group.terminate_async_process_group(
        Process(), process_group.ProcessGroup(_GROUP)
    )

    assert killpg_calls == [(_GROUP, _SIGTERM), (_GROUP, 0), (_GROUP, _SIGKILL)]


async def _tree_with_sigterm_ignoring_grandchild(
    tmp_path: Path, *, leader_waits: bool
) -> tuple[asyncio.subprocess.Process, process_group.ProcessGroup, Path]:
    """A group whose grandchild ignores SIGTERM and writes the returned file unless killed.

    The leader keeps running when *leader_waits*, else it exits at once.
    """
    ready, survived = tmp_path / "ready", tmp_path / "survived"
    grandchild = (
        "import pathlib, signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"pathlib.Path({str(ready)!r}).write_text('ready'); "
        f"time.sleep({scaled(1)}); "
        f"pathlib.Path({str(survived)!r}).write_text('survived')"
    )
    wait = "; time.sleep(30)" if leader_waits else ""
    leader = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        f"import subprocess, time; subprocess.Popen({[sys.executable, '-c', grandchild]!r}){wait}",
        **process_group.new_group_kwargs(),
    )
    group = process_group.capture_process_group(leader)
    if not leader_waits:
        await leader.wait()
    deadline = time.monotonic() + hang_guard_s()
    while not ready.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    if not ready.exists():
        await process_group.terminate_adopted_process_group(group, grace_seconds=0)
        raise AssertionError("grandchild never started")
    return leader, group, survived


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group semantics")
@pytest.mark.asyncio
async def test_async_termination_kills_descendant_after_leader_exits(tmp_path: Path) -> None:
    leader, group, survived = await _tree_with_sigterm_ignoring_grandchild(
        tmp_path, leader_waits=True
    )
    try:
        await process_group.terminate_async_process_group(leader, group, grace_seconds=scaled(0.1))
        await asyncio.sleep(scaled(1.1))

        assert not survived.exists()
    finally:
        await process_group.force_async_process_group(leader, group)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group semantics")
@pytest.mark.asyncio
async def test_adopted_group_termination_kills_descendant_after_leader_exit(
    tmp_path: Path,
) -> None:
    _leader, group, survived = await _tree_with_sigterm_ignoring_grandchild(
        tmp_path, leader_waits=False
    )
    try:
        await process_group.terminate_adopted_process_group(group, grace_seconds=scaled(0.1))
        await asyncio.sleep(scaled(1.1))

        assert not survived.exists()
    finally:
        await process_group.terminate_adopted_process_group(group, grace_seconds=0)


@pytest.mark.asyncio
async def test_adopted_group_termination_escalates_by_group_identity(
    killpg_calls: list[tuple[int, int]],
) -> None:
    await process_group.terminate_adopted_process_group(
        process_group.ProcessGroup(_GROUP), grace_seconds=0
    )

    assert killpg_calls == [(_GROUP, _SIGTERM), (_GROUP, 0), (_GROUP, 0), (_GROUP, _SIGKILL)]


def test_an_owned_tree_runs_on_after_its_launcher_exits_until_the_tree_kill() -> None:
    sleeper = [sys.executable, "-c", f"import time; time.sleep({hang_guard_s()})"]
    # An explicit stdout makes Windows hand the pipe on to the descendant.
    start = f"import subprocess as s, sys; s.Popen({sleeper!r}, stdout=sys.stdout)"
    process = subprocess.Popen(
        [sys.executable, "-c", start], stdout=subprocess.PIPE, **process_group.owned_group_kwargs()
    )
    process_group.own_process_group(process)
    try:
        process.wait(timeout=hang_guard_s())  # the launcher exited; its descendant holds stdout
        assert process_group.owned_tree_running(process)
        platform_paths.kill_process_tree(process)
        try:
            process.communicate(timeout=scaled(10))  # end of file: the descendant is gone
        except subprocess.TimeoutExpired:
            pytest.fail("the descendant survived the tree kill")
    finally:
        platform_paths.kill_process_tree(process)
        process_group.release_process_group(process)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group semantics")
def test_a_zombie_posix_leader_alone_leaves_no_tree_running() -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "pass"], **process_group.owned_group_kwargs()
    )
    group = process_group.own_process_group(process)
    try:
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)  # exited, still a zombie
        assert not process_group.owned_tree_running(process)
    finally:
        process_group.terminate_process_group(process, group, grace_seconds=0)


def test_an_emptied_posix_tree_is_never_probed_again(killpg_calls: list[tuple[int, int]]) -> None:
    process = FakeLeader(_EMPTY, returncode=0)
    assert not process_group.owned_tree_running(process)
    assert not process_group.owned_tree_running(process)
    assert killpg_calls == [(_EMPTY, 0)]


@pytest.mark.parametrize(
    ("options", "running"),
    [({"fail": "create"}, False), ({}, False), ({"members": [502]}, True)],
    ids=["no-job", "job-emptied", "member-running"],
)
def test_an_exited_windows_leader_runs_on_only_through_its_job(
    monkeypatch: pytest.MonkeyPatch, options: dict[str, object], running: bool
) -> None:
    WindowsJobFake.install(monkeypatch, **options)
    process = FakeLeader(501, returncode=0)
    process_group.own_process_group(process)
    assert process_group.owned_tree_running(process) is running
    process_group.release_process_group(process)


class _TaskkillProcess:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.killed = False
        self.waits = 0

    async def wait(self) -> int:
        self.waits += 1
        return self.returncode

    def kill(self) -> None:
        self.killed = True


@pytest.mark.asyncio
async def test_windows_taskkill_failure_still_escalates_to_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[tuple[str, ...]] = []

    async def create_taskkill(*command, **_kwargs):
        commands.append(command)
        return _TaskkillProcess(255)

    leader = type("Process", (), {"returncode": 0})()
    monkeypatch.setattr(process_group.sys, "platform", "win32")
    monkeypatch.setattr(process_group.asyncio, "create_subprocess_exec", create_taskkill)

    await process_group.terminate_async_process_group(leader, process_group.ProcessGroup(_GROUP))

    assert commands == [("taskkill", "/T", "/PID", "417"), ("taskkill", "/F", "/T", "/PID", "417")]


@pytest.mark.asyncio
async def test_windows_hung_taskkill_is_stopped_and_reaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killers: list[_TaskkillProcess] = []

    async def create_taskkill(*_args, **_kwargs):
        killers.append(_TaskkillProcess())
        return killers[-1]

    async def bounded_wait(awaitable, *, timeout):
        if timeout == 10:
            awaitable.close()
            raise TimeoutError
        return await awaitable

    leader = type("Process", (), {"pid": 999, "returncode": 0})()
    monkeypatch.setattr(process_group.sys, "platform", "win32")
    monkeypatch.setattr(process_group.asyncio, "create_subprocess_exec", create_taskkill)
    monkeypatch.setattr(process_group.asyncio, "wait_for", bounded_wait)

    await process_group.terminate_async_process_group(leader, process_group.ProcessGroup(_GROUP))

    assert len(killers) == 2
    assert all(killer.killed for killer in killers)
    assert all(killer.waits == 1 for killer in killers)
