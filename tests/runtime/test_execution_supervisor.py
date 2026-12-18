"""Sandbox Attachment execution owns cancellation through complete tree exit."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("Sandbox Attachment execution supervision requires Linux", allow_module_level=True)

import pty

from tests.execution_test_support import (
    runtime_env,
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
    force_cancellation_requested,
    read_json,
    request_cancellation,
    write_attachment_heartbeat,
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
    """A fresh execution whose Attachment has beaten once."""
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    execution_id = _unique_execution_id()
    paths = execution_paths(execution_id, booley_dir=booley_dir)
    write_attachment_heartbeat(paths, generation=1)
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
            execution_id,
            command,
            "--grace-seconds",
            str(grace_seconds),
            "--attachment-timeout-seconds",
            str(2 * hang_guard_s()),
            entry=("-c", bootstrap),
        ),
        env=runtime_env(booley_dir),
        text=True,
    )


def _run_command(execution: _Execution, command: list[str], *, path: str | None = None):
    env = runtime_env(execution.booley_dir)
    if path is not None:
        env["PATH"] = path
    result = run_bounded_child(
        _supervisor_argv(execution.id, command), env=env, timeout=2 * hang_guard_s()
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

    assert force_cancellation_requested(paths) is True
    assert read_json(paths.cancel)["force"] is True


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


def _non_zombie_alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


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


def test_default_attachment_timeout_matches_budget_invariant() -> None:
    from booley.core import sharing_retry
    from booley.runtime import execution_records, execution_supervisor
    from booley.runtime.session import runtime_attachment

    argv = ["run", "--execution-id", "a" * 32, "--", "true"]
    timeout = execution_supervisor._parser().parse_args(argv).attachment_timeout_seconds
    assert timeout == execution_records.ATTACHMENT_TIMEOUT_SECONDS
    assert timeout > 2 * sharing_retry.SHARING_RETRY_BUDGET_SECONDS
    assert timeout < runtime_attachment._RECOVERY_LIMIT_SECONDS


@pytest.mark.parametrize("unreadable_heartbeat", [False, True], ids=["quiet", "sharing-error"])
def test_attachment_heartbeat_expiry_cancels_execution(
    execution: _Execution, unreadable_heartbeat: bool
) -> None:
    mount_point = os.path.realpath(execution.booley_dir).replace(" ", "\\040")
    mountinfo = execution.booley_dir.parent / "mountinfo"
    mountinfo.write_text(
        f"3 0 0:1 / {mount_point} rw - virtiofs /dev/x rw\n", encoding="utf-8", newline="\n"
    )
    bootstrap = (
        "from pathlib import Path\n"
        "import booley.core.sandbox_detection as sd, booley.core.sharing_retry as sr\n"
        "import booley.runtime.execution_supervisor as sup\n"
        f"sd._MOUNTINFO = Path({str(mountinfo)!r})  # boundary: host-remapped bind mount\n"
        "# private: no public input shortens retry delays inside the child supervisor\n"
        "sr._SHARING_RETRY_DELAYS_SECONDS, real_open, calls = (0.0,), Path.open, [0]\n"
        "def open_with_holds(self, *a, **kw):\n"
        "    if self.name == 'attachment-heartbeat':\n"
        "        calls[0] += 1\n"
        "        if calls[0] % 3 in (1, 2):\n"
        "            raise PermissionError(13, 'Permission denied')\n"
        "    return real_open(self, *a, **kw)\n"
        "Path.open = open_with_holds; raise SystemExit(sup.main())\n"
    )
    timeout = scaled(0.2) if unreadable_heartbeat else scaled(0.1)
    extra = {"entry": ("-c", bootstrap)} if unreadable_heartbeat else {}
    wait_timeout = scaled(4.0) if unreadable_heartbeat else hang_guard_s()
    # Kept on Popen: the test waits on the supervisor itself.
    supervisor = subprocess.Popen(
        _supervisor_argv(
            execution.id,
            ["sleep", "120"],
            "--grace-seconds",
            "0.1",
            "--attachment-timeout-seconds",
            str(timeout),
            **extra,
        ),
        env=runtime_env(execution.booley_dir),
    )
    try:
        assert supervisor.wait(timeout=wait_timeout) == 130
        payload = json.loads(execution.paths.record.read_text(encoding="utf-8"))
        assert payload["state"] == "terminal"
        assert payload["terminal_cause"] == "attachment_expired"
        assert payload["tree_terminal"] is True
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
        supervisor.wait(timeout=hang_guard_s())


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


def _beat(paths: ExecutionPaths, ready: threading.Event) -> None:
    """Change the attachment heartbeat until *ready*; it then expires."""
    generation = 1
    while not ready.wait(0.1):
        generation += 1
        write_attachment_heartbeat(paths, generation=generation)


@pytest.mark.parametrize(
    "ending", ["exited", "cancelled", "force_cancelled", "attachment_expired"]
)
def test_released_worker_outlives_the_attachment(
    tmp_path: Path, execution: _Execution, ending: str
) -> None:
    """A detached worker and its adopted grandchild survive; every other descendant ends."""
    booley_dir, execution_id, paths = execution.booley_dir, execution.id, execution.paths
    expired = ending == "attachment_expired"
    command = _write_scenario(tmp_path, exit_after_ready=ending == "exited")
    # Kept on Popen: the test cancels and waits on the supervisor itself.
    supervisor = subprocess.Popen(
        _supervisor_argv(
            execution_id,
            command,
            "--grace-seconds",
            str(scaled(0.1)),
            "--attachment-timeout-seconds",
            str(scaled(1.0) if expired else 2 * hang_guard_s()),
        ),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        env=runtime_env(booley_dir, execution_id),
    )
    ready = threading.Event()
    heartbeat = threading.Thread(target=_beat, args=(paths, ready))
    try:
        if expired:
            heartbeat.start()
        wait_for(
            lambda: len(_recorded_pids(tmp_path)) == len(_RELEASED_PROCESSES),
            failure="the scenario did not start every process",
        )
        ready.set()
        if ending == "cancelled":
            request_cancellation(paths)
        elif ending == "force_cancelled":
            request_cancellation(paths, force=True)
        expected = 0 if ending == "exited" else 130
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
        ready.set()
        if supervisor.poll() is None:
            supervisor.kill()
        # Kept on Popen: reaps the supervisor the test drives itself.
        supervisor.communicate(timeout=hang_guard_s())
        for pid in _recorded_pids(tmp_path).values():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def test_unrecordable_release_token_starts_no_worker(
    tmp_path: Path, execution: _Execution
) -> None:
    """A release token that cannot be recorded makes the spawn raise before any worker starts."""
    (execution.paths.root / "release-tokens").mkdir()
    command = _write_scenario(tmp_path, exit_after_ready=True)

    result = run_bounded_child(
        _supervisor_argv(execution.id, command),
        env=runtime_env(execution.booley_dir, execution.id),
        timeout=2 * hang_guard_s(),
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "refused").exists()
    assert _recorded_pids(tmp_path) == {}
