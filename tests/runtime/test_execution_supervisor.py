"""Sandbox Attachment execution owns cancellation through complete tree exit."""

from __future__ import annotations

import contextlib
import json
import os
import select
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("Sandbox Attachment execution supervision requires Linux", allow_module_level=True)

import pty

from tests.execution_test_support import (
    non_zombie_alive,
    runtime_env,
    setsid_leader_command,
    start_supervisor_with_detached_descendant,
    wait_for,
)
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s, scaled

from booley.core.atomic_files import atomic_write_json
from booley.runtime.execution_records import (
    PROTOCOL_VERSION,
    ExecutionId,
    ExecutionPaths,
    execution_paths,
    read_json,
    request_cancellation,
)
from booley.runtime.process_group import new_group_kwargs
from booley.runtime.supervised_execution import SupervisedProcessSet


def _unique_execution_id() -> ExecutionId:
    """A per-test execution ID.

    Supervised commands carry their ID in the environment, and runtime recovery
    signals every host process carrying it, so a shared literal would let one
    xdist worker's recovery kill another worker's command.
    """
    return ExecutionId(uuid.uuid4().hex)


@dataclass(frozen=True)
class _Execution:
    booley_dir: Path
    id: ExecutionId
    paths: ExecutionPaths


@pytest.fixture
def execution(tmp_path: Path) -> _Execution:
    """A fresh execution directory."""
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    execution_id = _unique_execution_id()
    paths = execution_paths(execution_id, booley_dir=booley_dir)
    return _Execution(booley_dir, execution_id, paths)


def _supervisor_argv(
    execution_id: ExecutionId,
    command: list[str],
    *options: str,
    entry: tuple[str, ...] = ("-m", "booley.runtime.execution_supervisor"),
) -> list[str]:
    run = [sys.executable, *entry, "run", "--execution-id", execution_id]
    return [*run, *options, "--", *command]


def _heartbeat_generations(path: Path) -> list[int]:
    if not path.exists():
        return []
    return [int(line) for line in path.read_text(encoding="ascii").splitlines()]


def _start_supervisor_with_test_heartbeat(
    booley_dir: Path,
    execution_id: ExecutionId,
    heartbeat_path: Path,
    command: list[str],
    *,
    grace_seconds: float = scaled(0.25),
) -> subprocess.Popen[str]:
    bootstrap = (
        "from pathlib import Path\n"
        "import booley.runtime.execution_supervisor as supervisor\n"
        "import booley.runtime.heartbeat as reaper\n"
        f"heartbeat_path = Path({str(heartbeat_path)!r})\n"
        "generation = 0\n"
        "def touch():\n"
        "    global generation\n"
        "    generation += 1\n"
        "    with heartbeat_path.open('a', encoding='ascii') as stream:\n"
        "        stream.write(f'{generation}\\n')\n"
        # boundary: the Sandbox activity heartbeat file the idle reaper reads
        "reaper.touch_reaper_heartbeat = touch\n"
        "supervisor._EXECUTION_HEARTBEAT_SECONDS = 0.03\n"
        "raise SystemExit(supervisor.main())\n"
    )
    # Kept on Popen: the test waits on the supervisor itself.
    return subprocess.Popen(
        _supervisor_argv(
            execution_id, command, "--grace-seconds", str(grace_seconds), entry=("-c", bootstrap)
        ),
        stdin=subprocess.DEVNULL,
        env=runtime_env(booley_dir),
        text=True,
    )


def _run_command(execution: _Execution, command: list[str], *, path: str | None = None):
    env = runtime_env(execution.booley_dir)
    if path is not None:
        env["PATH"] = path
    result = run_bounded_child(
        _supervisor_argv(execution.id, command),
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=2 * hang_guard_s(),
    )
    return result, read_json(execution.paths.record)


@pytest.mark.parametrize(
    ("kind", "exit_code", "diagnostic"),
    [
        pytest.param("name", 127, "command not found", id="missing-name"),
        pytest.param("path", 127, "command not found", id="missing-path"),
        pytest.param("permission", 126, "permission denied", id="permission-denied"),
    ],
)
def test_spawn_failure_is_terminal(
    tmp_path: Path, execution: _Execution, kind, exit_code, diagnostic
) -> None:
    executable = "booley-test-missing-command-1572"
    if kind != "name":
        executable = str(tmp_path / "command")
    if kind == "permission":
        Path(executable).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        Path(executable).chmod(0o644)

    result, payload = _run_command(execution, [executable, "private-argument"], path=str(tmp_path))

    assert result.returncode == exit_code
    assert result.stderr == f"{diagnostic}: {executable}\n"
    assert result.stdout == ""
    assert payload["schema_version"] == PROTOCOL_VERSION
    assert (payload["state"], payload["exit_code"], payload["tree_terminal"]) == (
        "terminal",
        exit_code,
        True,
    )
    assert payload["leader"] is None
    assert payload["supervisor"]
    assert payload["terminal_cause"] == "spawn_error"


def test_force_cancellation_is_monotonic(tmp_path: Path) -> None:
    paths = execution_paths(_unique_execution_id(), booley_dir=tmp_path)
    request_cancellation(paths, force=True)
    request_cancellation(paths, force=False)

    assert read_json(paths.cancel)["force"] is True
    assert [p.name for p in paths.root.iterdir()] == ["cancel.json"]


@pytest.mark.parametrize(
    "request_cancel",
    [
        pytest.param(
            lambda paths: request_cancellation(paths, signum=signal.SIGINT), id="requested"
        ),
        # A boolean protocol signal must not become signal 1.
        pytest.param(
            lambda paths: atomic_write_json(
                paths.cancel, {"force": False, "reason": "cancelled", "signum": True}
            ),
            id="boolean-signal",
        ),
    ],
)
def test_cancellation_before_start_never_launches_the_command(
    tmp_path: Path, execution: _Execution, request_cancel
) -> None:
    marker = tmp_path / "command-started"
    request_cancel(execution.paths)

    result, payload = _run_command(
        execution, [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
    )

    assert result.returncode == 130
    assert not marker.exists()
    assert (payload["state"], payload["tree_terminal"]) == ("terminal", True)
    assert payload["leader"] is None


_non_zombie_alive = non_zombie_alive


def test_cancellation_reaps_descendant_that_created_a_new_session(
    tmp_path: Path, execution: _Execution
) -> None:
    """Cancellation remains scoped and complete across a descendant's setsid()."""
    booley_dir, execution_id, paths = execution.booley_dir, execution.id, execution.paths
    descendant_pid_file = tmp_path / "descendant.pid"
    # Kept on Popen: the test cancels and waits on the supervisor itself.
    supervisor = start_supervisor_with_detached_descendant(
        booley_dir, execution_id, descendant_pid_file
    )
    descendant_pid: int | None = None
    try:
        wait_for(
            lambda: paths.record.exists() and descendant_pid_file.exists(),
            failure="supervisor and descendant did not become ready",
        )
        descendant_pid = int(descendant_pid_file.read_text(encoding="utf-8"))

        cancel = subprocess.run(
            [
                sys.executable,
                "-m",
                "booley.runtime.execution_supervisor",
                "cancel",
                "--execution-id",
                execution_id,
            ],
            capture_output=True,
            text=True,
            check=False,
            env=runtime_env(booley_dir),
        )
        assert cancel.returncode == 0, cancel.stderr

        assert supervisor.wait(timeout=hang_guard_s()) == 130
        wait_for(
            lambda: descendant_pid is not None and not _non_zombie_alive(descendant_pid),
            failure="detached descendant did not stop",
        )
        payload = json.loads(paths.record.read_text(encoding="utf-8"))
        assert (payload["state"], payload["exit_code"], payload["tree_terminal"]) == (
            "terminal",
            130,
            True,
        )
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
        # Kept on Popen: reaps the supervisor the test drives itself.
        supervisor.communicate(timeout=hang_guard_s())
        if descendant_pid is not None and _non_zombie_alive(descendant_pid):
            os.killpg(descendant_pid, signal.SIGKILL)


def test_supervisor_refreshes_reaper_heartbeat_until_normal_exit(
    tmp_path: Path, execution: _Execution
) -> None:
    booley_dir, execution_id, paths = execution.booley_dir, execution.id, execution.paths
    heartbeat_path = tmp_path / "reaper-heartbeat"
    supervisor = _start_supervisor_with_test_heartbeat(
        booley_dir,
        execution_id,
        heartbeat_path,
        [sys.executable, "-c", "import time; time.sleep(0.3); raise SystemExit(7)"],
    )
    try:
        wait_for(
            lambda: len(_heartbeat_generations(heartbeat_path)) >= 2,
            failure="supervisor did not refresh its reaper heartbeat",
        )
        assert supervisor.wait(timeout=hang_guard_s()) == 7
        payload = read_json(paths.record)
        assert (payload["state"], payload["exit_code"], payload["tree_terminal"]) == (
            "terminal",
            7,
            True,
        )
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
        supervisor.wait(timeout=hang_guard_s())


def test_supervisor_refreshes_reaper_heartbeat_during_cancellation(
    tmp_path: Path, execution: _Execution
) -> None:
    booley_dir, execution_id, paths = execution.booley_dir, execution.id, execution.paths
    heartbeat_path = tmp_path / "reaper-heartbeat"
    child_starting = tmp_path / "child-starting"
    child_ready = tmp_path / "child-ready"
    command = [
        sys.executable,
        "-c",
        "import signal,sys,time; from pathlib import Path; "
        "signal.signal(signal.SIGINT, lambda *_: sys.exit(1)); "
        f"Path({str(child_starting)!r}).touch(); time.sleep(0.3); "
        "signal.signal(signal.SIGINT, signal.SIG_IGN); "
        f"Path({str(child_ready)!r}).touch(); time.sleep(10)",
    ]
    supervisor = _start_supervisor_with_test_heartbeat(
        booley_dir, execution_id, heartbeat_path, command
    )
    try:
        wait_for(
            lambda: len(_heartbeat_generations(heartbeat_path)) >= 2,
            failure="supervisor did not start its reaper heartbeat",
        )
        wait_for(child_starting.exists, failure="child did not begin startup")
        wait_for(child_ready.exists, failure="child did not finish startup")
        before_cancel = len(_heartbeat_generations(heartbeat_path))
        request_cancellation(paths, signum=signal.SIGINT)
        assert supervisor.wait(timeout=hang_guard_s()) == 130
        after_cancel = len(_heartbeat_generations(heartbeat_path))
        assert after_cancel > before_cancel
        payload = read_json(paths.record)
        assert (payload["state"], payload["tree_terminal"]) == ("terminal", True)
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
        supervisor.wait(timeout=hang_guard_s())


_setsid_leader_command = setsid_leader_command


def _wait_pid_exit(pid: int, *, timeout_s: float) -> int:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        waited, status = os.waitpid(pid, os.WNOHANG)
        if waited == pid:
            return os.waitstatus_to_exitcode(status)
        time.sleep(0.01)
    raise AssertionError(f"process {pid} did not exit within {timeout_s:g} s")


def _run_pipe_stdin_eof(
    execution: _Execution, command: list[str], descendant_pid_file: Path, env: dict[str, str]
) -> None:
    descendant_pid: int | None = None
    supervisor = subprocess.Popen(
        _supervisor_argv(execution.id, command, "--grace-seconds", str(scaled(0.1))),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:
        wait_for(
            lambda: (
                (execution.paths.record.exists() and descendant_pid_file.exists())
                or supervisor.poll() is not None
            ),
            failure="supervisor and descendant did not become ready",
        )
        assert supervisor.poll() is None, (
            f"supervisor exited before stdin EOF: {supervisor.returncode}"
        )
        descendant_pid = int(descendant_pid_file.read_text(encoding="utf-8"))
        assert supervisor.stdin is not None
        supervisor.stdin.close()
        assert supervisor.wait(timeout=hang_guard_s()) == 143
        assert not _non_zombie_alive(descendant_pid)
    finally:
        if supervisor.stdin is not None and not supervisor.stdin.closed:
            supervisor.stdin.close()
        if supervisor.poll() is None:
            supervisor.kill()
        supervisor.wait(timeout=hang_guard_s())
        if descendant_pid is not None and _non_zombie_alive(descendant_pid):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(descendant_pid, signal.SIGKILL)


def _cleanup_tty_attach(
    attach: subprocess.Popen[bytes],
    child_pid: int | None,
    pty_master: int | None,
    descendant_pid: int | None,
) -> None:
    for stream in (attach.stdin, attach.stdout, attach.stderr):
        if stream is not None and not stream.closed:
            stream.close()
    if child_pid is not None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(child_pid, signal.SIGKILL)
        with contextlib.suppress(ChildProcessError):
            os.waitpid(child_pid, 0)
    if pty_master is not None:
        with contextlib.suppress(OSError):
            os.close(pty_master)
    if attach.poll() is None:
        attach.kill()
    attach.wait(timeout=hang_guard_s())
    if descendant_pid is not None and _non_zombie_alive(descendant_pid):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(descendant_pid, signal.SIGKILL)


def _run_tty_attach_stdin_eof(
    execution: _Execution, command: list[str], descendant_pid_file: Path, env: dict[str, str]
) -> None:
    attach = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "booley.runtime.execution_supervisor",
            "attach",
            "--execution-id",
            execution.id,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    child_pid: int | None = None
    pty_master: int | None = None
    descendant_pid: int | None = None
    try:
        assert attach.stdout is not None and attach.stdin is not None
        ready, _, _ = select.select([attach.stdout], [], [], hang_guard_s())
        ready_line = attach.stdout.readline() if ready else b""
        assert ready_line == b"ready\n", f"attach did not report ready (code={attach.poll()})"

        argv = _supervisor_argv(
            execution.id, command, "--grace-seconds", str(scaled(0.1)), "--tty", "--attach-channel"
        )
        pid, pty_master = pty.fork()
        if pid == 0:
            os.execve(sys.executable, argv, env)
        child_pid = pid
        exited_early: list[int] = []

        def _ready_or_exited() -> bool:
            if execution.paths.record.exists() and descendant_pid_file.exists():
                return True
            waited, status = os.waitpid(pid, os.WNOHANG)
            if waited == pid:
                exited_early.append(os.waitstatus_to_exitcode(status))
                return True
            return False

        wait_for(_ready_or_exited, failure="tty supervisor and descendant did not become ready")
        assert not exited_early, f"tty supervisor exited before attach EOF: {exited_early[0]}"
        descendant_pid = int(descendant_pid_file.read_text(encoding="utf-8"))

        # Keep pty_master open throughout teardown, modeling containerd-shim holding the PTY.
        attach.stdin.close()
        exit_code = _wait_pid_exit(pid, timeout_s=hang_guard_s())
        child_pid = None
        assert exit_code == 143
        assert attach.wait(timeout=hang_guard_s()) == 0
        assert not _non_zombie_alive(descendant_pid)
    finally:
        _cleanup_tty_attach(attach, child_pid, pty_master, descendant_pid)


@pytest.mark.parametrize("mode", ["pipe", "tty-attach"])
def test_stdin_eof_cancels_command_and_setsid_descendants(
    tmp_path: Path, execution: _Execution, mode: str
) -> None:
    descendant_pid_file = tmp_path / "descendant.pid"
    command = _setsid_leader_command(descendant_pid_file)
    env = runtime_env(execution.booley_dir, execution.id)
    if mode == "pipe":
        _run_pipe_stdin_eof(execution, command, descendant_pid_file, env)
    else:
        _run_tty_attach_stdin_eof(execution, command, descendant_pid_file, env)

    payload = json.loads(execution.paths.record.read_text(encoding="utf-8"))
    assert payload["state"] == "terminal"
    assert payload["terminal_cause"] == "transport_lost"
    assert payload["exit_code"] == 143
    assert payload["tree_terminal"] is True


def test_tty_child_owns_the_foreground_process_group(execution: _Execution) -> None:
    child_check = (
        "import os,sys; sys.exit(0 if os.isatty(0) and os.tcgetpgrp(0) == os.getpgrp() else 9)"
    )
    argv = _supervisor_argv(execution.id, [sys.executable, "-c", child_check], "--tty")
    pid, fd = pty.fork()
    if pid == 0:
        os.execve(sys.executable, argv, runtime_env(execution.booley_dir))
    try:
        _waited, status = os.waitpid(pid, 0)
    finally:
        os.close(fd)

    assert os.waitstatus_to_exitcode(status) == 0
    payload = json.loads(execution.paths.record.read_text(encoding="utf-8"))
    assert payload["tree_terminal"] is True


# Forks a middle process that forks a short-lived grandchild and exits, so the
# grandchild is adopted by the supervisor; then waits for its /proc entry to go.
_ORPHAN_THEN_WAIT_PREFIX = """
import os, sys, time
read_fd, write_fd = os.pipe()
middle = os.fork()
if middle == 0:
    grandchild = os.fork()
    if grandchild == 0:
        time.sleep({orphan_lifetime})
        os._exit(0)
    os.write(write_fd, str(grandchild).encode())
    os._exit(0)
grandchild = int(os.read(read_fd, 32))
os.waitpid(middle, 0)
deadline = time.monotonic() + {deadline_s}
while os.path.exists(f"/proc/{{grandchild}}"):
    if time.monotonic() > deadline:
        sys.exit(9)
    time.sleep(0.01)
"""


@pytest.mark.parametrize(
    ("orphan_lifetime", "suffix", "exit_code"),
    [
        # An adopted orphan is reaped while the command runs, not only after it ends.
        pytest.param(0.2, "", 0, id="reaped-while-running"),
        # A signal exit keeps its status: reaping never collects the direct child behind Popen.
        pytest.param(
            0, "import signal\nos.kill(os.getpid(), signal.SIGTERM)\n", 143, id="signal-status"
        ),
    ],
)
def test_orphan_reaping_while_the_command_runs(
    execution: _Execution, orphan_lifetime: float, suffix: str, exit_code: int
) -> None:
    script = _ORPHAN_THEN_WAIT_PREFIX.format(
        orphan_lifetime=orphan_lifetime, deadline_s=hang_guard_s()
    )

    result, payload = _run_command(execution, [sys.executable, "-c", script + suffix])

    assert (result.returncode, result.stdout, result.stderr) == (exit_code, "", "")
    assert (payload["state"], payload["exit_code"], payload["tree_terminal"]) == (
        "terminal",
        exit_code,
        True,
    )


def test_orphan_reaping_leaves_uncollected_direct_child(tmp_path: Path) -> None:
    """The peek stops at an exited-but-uncollected direct child instead of reaping it."""
    bootstrap = (
        "import os, subprocess, sys, time\n"
        "from booley.runtime import execution_supervisor as supervisor\n"
        "proc = subprocess.Popen([sys.executable, '-c', 'import os; os._exit(3)'])\n"
        "def state():\n"
        "    stat = open(f'/proc/{proc.pid}/stat').read()\n"
        "    return stat.rsplit(')', 1)[1].split()[0]\n"
        f"deadline = time.monotonic() + {hang_guard_s()}\n"
        "while state() != 'Z' and time.monotonic() < deadline:\n"
        "    time.sleep(0.01)\n"
        "class Racing:\n"
        "    pid = proc.pid\n"
        "    returncode = None\n"
        "    def poll(self):\n"
        "        return None\n"
        "supervisor._reap_adopted(Racing())\n"
        "print(state())\n"
        "print(os.waitpid(proc.pid, 0)[1] >> 8)\n"
    )

    result = run_bounded_child(
        [sys.executable, "-c", bootstrap], env=runtime_env(tmp_path), timeout=2 * hang_guard_s()
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["Z", "3"]


def test_orphan_exiting_after_direct_child_is_reaped_by_end(
    tmp_path: Path, execution: _Execution
) -> None:
    """An orphan that is still a zombie when the direct child is collected is reaped."""
    grandchild_file = tmp_path / "grandchild.pid"
    marker = tmp_path / "ordered"
    # A middle process forks the grandchild and exits, so the supervisor adopts it.
    command_script = (
        "import os, time\n"
        "middle = os.fork()\n"
        "if middle == 0:\n"
        "    if os.fork() == 0:\n"
        f"        open({str(grandchild_file)!r}, 'w').write(str(os.getpid()))\n"
        "        os._exit(0)\n"
        "    os._exit(0)\n"
        "os.waitpid(middle, 0)\n"
    )
    bootstrap = (
        "import os, time\n"
        "from pathlib import Path\n"
        "import booley.runtime.execution_supervisor as supervisor\n"
        f"grandchild_file = Path({str(grandchild_file)!r})\n"
        f"marker = Path({str(marker)!r})\n"
        "original = supervisor._wait_until_stop\n"
        "def zombie(pid):\n"
        "    try:\n"
        "        stat = Path(f'/proc/{pid}/stat').read_text()\n"
        "    except OSError:\n"
        "        return False\n"
        "    return stat.rsplit(')', 1)[1].split()[0] == 'Z'\n"
        "def wait_until_stop(child, *args):\n"
        f"    deadline = time.monotonic() + {hang_guard_s()}\n"
        "    while time.monotonic() < deadline:\n"
        "        if grandchild_file.exists() and grandchild_file.read_text():\n"
        "            grandchild = int(grandchild_file.read_text())\n"
        "            adopted = Path(f'/proc/{grandchild}/stat').read_text().rsplit(')', 1)[1].split()[1]\n"
        "            if zombie(child.pid) and zombie(grandchild) and int(adopted) == os.getpid():\n"
        "                marker.write_text('ordered')\n"
        "                break\n"
        "        time.sleep(0.005)\n"
        "    return original(child, *args)\n"
        "supervisor._wait_until_stop = wait_until_stop\n"
        "raise SystemExit(supervisor.main())\n"
    )
    result = run_bounded_child(
        _supervisor_argv(
            execution.id,
            [sys.executable, "-c", command_script],
            "--grace-seconds",
            "0.25",
            entry=("-c", bootstrap),
        ),
        env=runtime_env(execution.booley_dir),
        stdin=subprocess.DEVNULL,
        timeout=2 * hang_guard_s(),
    )

    payload = read_json(execution.paths.record)
    assert marker.exists(), "never reached direct child and orphan both zombie"
    assert result.returncode == 0, result.stderr
    assert payload["exit_code"] == 0
    assert (payload["state"], payload["tree_terminal"]) == ("terminal", True)
    assert not Path(f"/proc/{int(grandchild_file.read_text())}").exists()


def test_register_on_a_terminal_record_keeps_it_and_kills_the_process(tmp_path: Path) -> None:
    execution_id = ExecutionId(uuid.uuid4().hex)
    paths = execution_paths(execution_id, booley_dir=tmp_path)
    terminal = {
        "schema_version": 1,
        "state": "terminal",
        "runtime_identity": None,
        "supervisor": None,
        "leader": None,
        "exit_code": 125,
        "tree_terminal": True,
        "terminal_cause": "orphan_recovered",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    atomic_write_json(paths.record, terminal)
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], **new_group_kwargs()
    )
    try:
        SupervisedProcessSet(execution_id, tmp_path, lambda: False).register(child)

        assert read_json(paths.record) == terminal
        assert child.wait(timeout=hang_guard_s()) != 0
    finally:
        child.kill()
        child.wait()


_FORGED_TOKEN = "f" * 32
_RELEASED_PROCESSES = ("worker", "grandchild", "worker_forged", "plain", "forged")
_SLEEPER = """\
import os, sys, time
from pathlib import Path
pid_file = Path(sys.argv[1])
pid_file.with_suffix(".tmp").write_text(str(os.getpid()), encoding="utf-8")
pid_file.with_suffix(".tmp").replace(pid_file)
time.sleep(float(sys.argv[2]))
"""
# The intermediate exits at once, so the supervisor adopts the grandchild.
_WORKER = """\
import os, subprocess, sys
from pathlib import Path
sleeper, seconds, root = sys.argv[1], sys.argv[2], Path(sys.argv[3])
subprocess.run(
    [sys.executable, "-c", "import subprocess, sys; subprocess.Popen(sys.argv[1:])",
     sys.executable, sleeper, str(root / "grandchild.pid"), seconds],
    check=True,
)
forged = dict(os.environ, BOOLEY_RELEASE_TOKEN=sys.argv[4])
subprocess.Popen([sys.executable, sleeper, str(root / "worker_forged.pid"), seconds], env=forged)
os.execv(sys.executable, [sys.executable, sleeper, str(root / "worker.pid"), seconds])
"""
_COMMAND = """\
import os, subprocess, sys, time
from pathlib import Path
from booley.runtime import detached_job
root, worker, sleeper, seconds, forged_token, mode = sys.argv[1:7]
root = Path(root)
try:
    detached_job.spawn(
        [sys.executable, worker, sleeper, seconds, str(root), forged_token],
        root / "job.log",
        jobs_root=root / "jobs",
        run_id="released-1",
    )
except OSError:
    try:
        os.waitpid(-1, os.WNOHANG)
    except ChildProcessError:  # the refused spawn left no child behind
        (root / "refused").write_text("1", encoding="utf-8")
    sys.exit(0)
subprocess.Popen(
    [sys.executable, sleeper, str(root / "plain.pid"), seconds], start_new_session=True
)
forged = dict(os.environ, BOOLEY_RELEASE_TOKEN=forged_token)
subprocess.Popen(
    [sys.executable, sleeper, str(root / "forged.pid"), seconds],
    start_new_session=True,
    env=forged,
)
names = ("worker", "grandchild", "worker_forged", "plain", "forged")
while not all((root / f"{name}.pid").exists() for name in names):
    time.sleep(0.02)
if mode == "exit":
    sys.exit(0)
time.sleep(float(seconds))
"""


def _write_scenario(tmp_path: Path, *, exit_after_ready: bool) -> list[str]:
    """The supervised command that spawns a released worker and unreleased descendants.

    The worker starts a grandchild whose parent has exited and a child with a
    forged release token. The command itself starts a plain ``setsid``
    descendant and a forged-token one.
    """
    (tmp_path / "jobs").mkdir(exist_ok=True)
    scripts = {"command": _COMMAND, "worker": _WORKER, "sleeper": _SLEEPER}
    for name, source in scripts.items():
        (tmp_path / f"{name}.py").write_bytes(source.encode())
    return [
        sys.executable,
        str(tmp_path / "command.py"),
        str(tmp_path),
        str(tmp_path / "worker.py"),
        str(tmp_path / "sleeper.py"),
        str(2 * hang_guard_s()),
        _FORGED_TOKEN,
        "exit" if exit_after_ready else "sleep",
    ]


def _recorded_pids(tmp_path: Path) -> dict[str, int]:
    return {
        name: int((tmp_path / f"{name}.pid").read_text(encoding="utf-8"))
        for name in _RELEASED_PROCESSES
        if (tmp_path / f"{name}.pid").exists()
    }


def _start_attach_watcher(
    execution_id: ExecutionId, env: dict[str, str]
) -> subprocess.Popen[bytes]:
    attach = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "booley.runtime.execution_supervisor",
            "attach",
            "--execution-id",
            execution_id,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert attach.stdout is not None and attach.stdin is not None
    ready, _, _ = select.select([attach.stdout], [], [], hang_guard_s())
    ready_line = attach.stdout.readline() if ready else b""
    assert ready_line == b"ready\n", f"attach did not report ready (code={attach.poll()})"
    return attach


def _close_attach_watcher(attach: subprocess.Popen[bytes] | None) -> None:
    if attach is None:
        return
    for stream in (attach.stdin, attach.stdout, attach.stderr):
        if stream is not None and not stream.closed:
            stream.close()
    if attach.poll() is None:
        attach.kill()
    attach.wait(timeout=hang_guard_s())


def _trigger_attachment_ending(
    ending: str,
    paths: ExecutionPaths,
    supervisor: subprocess.Popen[str],
    attach: subprocess.Popen[bytes] | None,
) -> int:
    if ending == "cancelled":
        request_cancellation(paths)
        return 130
    if ending == "force_cancelled":
        request_cancellation(paths, force=True)
        return 130
    if ending == "stdin_eof":
        assert supervisor.stdin is not None
        supervisor.stdin.close()
        return 143
    if ending == "attach_eof":
        assert attach is not None and attach.stdin is not None
        attach.stdin.close()
        return 143
    return 0


@pytest.mark.parametrize(
    "ending", ["exited", "cancelled", "force_cancelled", "stdin_eof", "attach_eof"]
)
def test_released_worker_outlives_the_attachment(
    tmp_path: Path, execution: _Execution, ending: str
) -> None:
    """A detached worker and its adopted grandchild survive; every other descendant ends."""
    booley_dir, execution_id, paths = execution.booley_dir, execution.id, execution.paths
    command = _write_scenario(tmp_path, exit_after_ready=ending == "exited")
    env = runtime_env(booley_dir, execution_id)
    attach = _start_attach_watcher(execution_id, env) if ending == "attach_eof" else None
    extra = ("--attach-channel",) if ending == "attach_eof" else ()
    # Kept on Popen: the test cancels and waits on the supervisor itself.
    supervisor = subprocess.Popen(
        _supervisor_argv(execution_id, command, "--grace-seconds", str(scaled(0.1)), *extra),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        env=env,
    )
    try:
        wait_for(
            lambda: (
                len(_recorded_pids(tmp_path)) == len(_RELEASED_PROCESSES)
                or supervisor.poll() is not None
            ),
            failure="the scenario did not start every process",
        )
        assert len(_recorded_pids(tmp_path)) == len(_RELEASED_PROCESSES), (
            f"supervisor exited before processes became ready: {supervisor.returncode}"
        )
        expected = _trigger_attachment_ending(ending, paths, supervisor, attach)
        assert supervisor.wait(timeout=hang_guard_s()) == expected

        pids = _recorded_pids(tmp_path)
        for name in ("plain", "forged", "worker_forged"):
            wait_for(
                lambda name=name: not _non_zombie_alive(pids[name]),
                failure=f"the {name} descendant did not stop",
            )
        assert _non_zombie_alive(pids["worker"])
        assert _non_zombie_alive(pids["grandchild"])
        record = json.loads(paths.record.read_text(encoding="utf-8"))
        assert set(record) == {
            "schema_version",
            "state",
            "runtime_identity",
            "supervisor",
            "leader",
            "exit_code",
            "tree_terminal",
            "terminal_cause",
            "updated_at",
        }
        assert (record["state"], record["tree_terminal"]) == ("terminal", True)
        assert record["exit_code"] == expected
    finally:
        _close_attach_watcher(attach)
        if supervisor.stdin is not None and not supervisor.stdin.closed:
            supervisor.stdin.close()
        if supervisor.poll() is None:
            supervisor.kill()
        # Not communicate(): it flushes the closed stdin and raises before Python 3.12.
        supervisor.wait(timeout=hang_guard_s())
        for pid in _recorded_pids(tmp_path).values():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def test_unrecordable_release_token_starts_no_worker(
    tmp_path: Path, execution: _Execution
) -> None:
    """A release token that cannot be recorded makes the spawn raise before any worker starts."""
    (execution.paths.root / "release-tokens").mkdir(parents=True)
    command = _write_scenario(tmp_path, exit_after_ready=True)

    result = run_bounded_child(
        _supervisor_argv(execution.id, command),
        env=runtime_env(execution.booley_dir, execution.id),
        stdin=subprocess.DEVNULL,
        timeout=2 * hang_guard_s(),
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "refused").exists()
    assert _recorded_pids(tmp_path) == {}
