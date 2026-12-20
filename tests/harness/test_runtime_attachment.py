"""Host Sandbox Attachment drives the in-runtime execution lifecycle."""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from booley.runtime import execution_records, job_slots
from booley.runtime.pid import RUNNING, UNKNOWN, ProcessIdentity, observe_process
from booley.runtime.session import runtime_attachment
from tests.execution_test_support import non_zombie_alive, setsid_leader_command
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.sharing_error_support import hold_opens
from tests.time_budget import hang_guard_s

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="Sandbox Attachment execution supervision requires Linux"
)


@pytest.fixture
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    return install_fake_docker(tmp_path / "docker", monkeypatch, {}, images={})


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker) -> Path:
    """A Project root whose Sandbox `session-name` runs `docker exec` on this host."""
    docker.containers["session-name"] = {"Image": "sha256:session"}
    root = tmp_path / "project"
    (root / ".booley").mkdir(parents=True)
    monkeypatch.setenv("BOOLEY_DIR", str(root / ".booley"))  # the Sandbox's Booley Directory
    return root


def _attach(root: Path, script: str, **kwargs) -> runtime_attachment.ExecutionResult:
    """Run a Python *script* in the Sandbox through the attachment, without a terminal."""
    return runtime_attachment.run_command(
        root, "session-name", [sys.executable, "-c", script], tty=False, **kwargs
    )


def _wait_for_execution_leader_exit(project: Path, *, timeout_s: float = hang_guard_s()) -> bool:
    deadline = time.monotonic() + timeout_s
    executions = project / "common" / ".runtime" / "executions"
    while time.monotonic() < deadline:
        for record in executions.glob("*/record.json"):
            payload = execution_records.read_json(record)
            leader = ProcessIdentity.from_payload(
                payload.get("leader") if payload is not None else None
            )
            if leader is not None and observe_process(leader).state not in {RUNNING, UNKNOWN}:
                return True
        time.sleep(0.01)
    return False


def _signal_when(
    predicate: Callable[[], object],
    signum: int = signal.SIGINT,
    *,
    timeout_s: float = hang_guard_s(),
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            os.kill(os.getpid(), signum)
            return
        time.sleep(0.01)


def _signal_in_thread(
    predicate: Callable[[], object], signum: int = signal.SIGINT
) -> threading.Thread:
    thread = threading.Thread(target=lambda: _signal_when(predicate, signum), daemon=True)
    thread.start()
    return thread


@pytest.mark.parametrize(
    ("denied", "exit_code", "diagnostic"),
    [
        pytest.param(False, 127, "command not found", id="missing-command"),
        pytest.param(True, 126, "permission denied", id="permission-denied"),
    ],
)
def test_spawn_failure_preserves_command_status(
    project: Path, tmp_path: Path, capfd, caplog, denied, exit_code, diagnostic
) -> None:
    executable = str(tmp_path / "missing-command")
    if denied:
        command = tmp_path / "command"
        command.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        command.chmod(0o644)
        executable = str(command)

    result = runtime_attachment.run_command(
        project, "session-name", [executable, "private-argument"], tty=False
    )

    assert result.exit_code == exit_code
    captured = capfd.readouterr()
    assert captured.err == f"{diagnostic}: {executable}\n"
    assert captured.out == ""
    assert caplog.records == []


def test_explicit_environment_reaches_attached_command(project: Path, tmp_path: Path) -> None:
    observed = tmp_path / "proxy.txt"
    script = (
        f"import os, pathlib; pathlib.Path({str(observed)!r}).write_text(os.environ['HTTPS_PROXY'])\n"
        "raise SystemExit(7)"
    )

    result = _attach(project, script, env={"HTTPS_PROXY": "http://booley-proxy:8080"})

    assert (result.exit_code, result.state, result.tree_terminal) == (7, "terminal", True)
    assert observed.read_text(encoding="utf-8") == "http://booley-proxy:8080"


@pytest.mark.parametrize(
    ("handler", "signum", "exit_code"),
    [
        pytest.param("", signal.SIGINT, 130, id="sigint"),
        pytest.param("", signal.SIGTERM, 143, id="sigterm"),
        pytest.param(
            "signal.signal(signal.SIGINT,lambda *_args: sys.exit(0))\n",
            signal.SIGINT,
            0,
            id="handled-sigint-exits-zero",
        ),
    ],
)
def test_host_signal_cancels_command_keeping_its_exit_status(
    project: Path, tmp_path: Path, handler: str, signum: int, exit_code: int
) -> None:
    ready = tmp_path / "command-ready"
    script = (
        f"import signal,sys,time\n{handler}open({str(ready)!r}, 'w').close()\ntime.sleep(120)\n"
    )
    interrupter = _signal_in_thread(ready.exists, signum)

    result = _attach(project, script)
    interrupter.join(timeout=hang_guard_s())

    assert ready.exists()
    assert (result.exit_code, result.terminal_cause, result.tree_terminal, result.host_signal) == (
        exit_code,
        "cancelled",
        True,
        signum,
    )


def test_second_sigint_forces_cleanup(project: Path, tmp_path: Path) -> None:
    ready = tmp_path / "handlers-ready"
    script = (
        "import signal,time\n"
        "time.sleep(0.3)\n"
        "signal.signal(signal.SIGINT,signal.SIG_IGN)\n"
        "signal.signal(signal.SIGTERM,signal.SIG_IGN)\n"
        f"open({str(ready)!r}, 'w').close()\n"
        "time.sleep(120)\n"
    )

    second_interrupt_sent = threading.Event()

    def interrupt_twice() -> None:
        _signal_when(ready.exists)
        if not ready.exists():
            return
        time.sleep(0.05)
        os.kill(os.getpid(), signal.SIGINT)
        second_interrupt_sent.set()

    interrupter = threading.Thread(target=interrupt_twice, daemon=True)
    interrupter.start()
    result = _attach(project, script)

    interrupter.join(timeout=hang_guard_s())
    assert ready.exists()
    assert second_interrupt_sent.is_set()
    assert result.exit_code == 130
    assert result.tree_terminal is True
    executions = project / ".booley" / "common" / ".runtime" / "executions"
    assert list(executions.glob("*/force-cancel")) == []
    assert list(executions.glob("*/cancel.json")) == []
    assert list(executions.glob("*/attachment-heartbeat")) == []


def test_sigint_after_root_exit_cancels_surviving_descendant(
    project: Path, tmp_path: Path
) -> None:
    descendant_pid_file = tmp_path / "descendant.pid"
    descendant_ready = tmp_path / "descendant.ready"
    descendant = (
        "import signal,time\n"
        "signal.signal(signal.SIGINT,signal.SIG_IGN)\n"
        "signal.signal(signal.SIGTERM,signal.SIG_IGN)\n"
        f"open({str(descendant_ready)!r},'w').close()\n"
        "time.sleep(120)\n"
    )
    command = (
        "import pathlib,subprocess,sys,time\n"
        f"p=subprocess.Popen([sys.executable,'-c',{descendant!r}],start_new_session=True)\n"
        f"open({str(descendant_pid_file)!r},'w').write(str(p.pid))\n"
        f"ready=pathlib.Path({str(descendant_ready)!r})\n"
        "while not ready.exists(): time.sleep(0.01)\n"
    )

    interrupter = _signal_in_thread(lambda: _wait_for_execution_leader_exit(project / ".booley"))
    result = _attach(project, command)
    interrupter.join(timeout=hang_guard_s())

    assert result.exit_code == 130
    assert result.terminal_cause == "cancelled"
    assert result.tree_terminal is True


def test_sigint_during_slot_queue_wait_withdraws_waiter(project: Path) -> None:
    slots = project / ".booley" / "common" / "runtime" / "jobs" / "slots"
    alone = job_slots.MemoryClaim(budget_mb=1024, run_alone=True)
    holder_store = job_slots.SlotStore(slots)
    holder = holder_store.acquire(job_slots.CLASS_MEMORY, pid=os.getpid(), memory=alone)
    command = (
        "import os\n"
        "from booley.runtime import job_slots\n"
        "from booley.core.booley_dir import BooleyPaths\n"
        "root=BooleyPaths.from_ambient().checkout_dir/'common'/'runtime'/'jobs'/'slots'\n"
        "store=job_slots.SlotStore(root)\n"
        "alone=job_slots.MemoryClaim(budget_mb=1024,run_alone=True)\n"
        "store.acquire(job_slots.CLASS_MEMORY,pid=os.getpid(),poll_interval=0.02,memory=alone)\n"
    )
    _signal_in_thread(lambda: bool(holder_store.snapshot(job_slots.CLASS_MEMORY)[1]))
    try:
        result = _attach(project, command)
        assert result.exit_code == 130
        assert holder_store.snapshot(job_slots.CLASS_MEMORY)[1] == []
    finally:
        holder_store.release(holder)


def test_sigint_after_promotion_allows_repeated_slot_cleanup(
    project: Path, tmp_path: Path
) -> None:
    promoted = tmp_path / "promoted"
    command = (
        "import os,time\n"
        "from booley.runtime import job_slots\n"
        "from booley.core.booley_dir import BooleyPaths\n"
        "root=BooleyPaths.from_ambient().checkout_dir/'common'/'runtime'/'jobs'/'slots'\n"
        "store=job_slots.SlotStore(root)\n"
        "alone=job_slots.MemoryClaim(budget_mb=1024,run_alone=True)\n"
        "store.acquire(job_slots.CLASS_MEMORY,pid=os.getpid(),poll_interval=0.02,memory=alone)\n"
        f"open({str(promoted)!r},'w').close()\n"
        "time.sleep(120)\n"
    )
    _signal_in_thread(promoted.exists)
    result = _attach(project, command)
    store = job_slots.SlotStore(project / ".booley" / "common" / "runtime" / "jobs" / "slots")

    assert result.exit_code == 130
    assert len(store.reap(job_slots.CLASS_MEMORY)) == 1
    assert store.reap(job_slots.CLASS_MEMORY) == []


_NO_SUPERVISOR = ("exec", "booley.runtime.execution_supervisor")  # a Sandbox without the protocol


def test_missing_container_protocol_fails_fast_with_actionable_message(
    project: Path, docker: FakeDocker, caplog
) -> None:
    docker.answer(*_NO_SUPERVISOR, code=127)
    name = docker.add_headless_session(project)

    result = runtime_attachment.run_command(project, name, ["true"], tty=False)

    assert result.exit_code == 125
    assert result.terminal_cause == "protocol_unavailable"
    assert [record.getMessage() for record in caplog.records] == [
        "Sandbox execution protocol is unavailable or incompatible; "
        "run `booley session refresh` on the host"
    ]


def test_protocol_version_mismatch_fails_closed(
    project: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    real_read = runtime_attachment.read_json

    def mismatched_record(path: Path):
        payload = real_read(path)
        if payload is not None:
            return {**payload, "schema_version": execution_records.PROTOCOL_VERSION + 1}
        return None

    # The shipped supervisor always writes this Booley's protocol version, so a Sandbox
    # image from another version is simulated by rewriting the record the host reads.
    monkeypatch.setattr(runtime_attachment, "read_json", mismatched_record)
    result = _attach(project, "pass")

    assert result.exit_code == 125
    assert result.tree_terminal is False
    assert result.terminal_cause == "protocol_mismatch"
    assert "execution protocol" in caplog.text


def test_cwd_disappearing_at_startup_is_not_reported_as_image_defect(
    project: Path, docker: FakeDocker, tmp_path: Path, caplog
) -> None:
    docker.answer(*_NO_SUPERVISOR, code=127)
    runtime_attachment.run_command(project, "session-name", ["pwd"], tty=False, cwd=str(tmp_path))
    assert f"selected directory {str(tmp_path)!r}" in caplog.text
    assert "published image" not in caplog.text


# --- Windows sharing errors on the record poll (#2187) ------------------------------


class _ExitedTransport:
    """A transport process that has already exited."""

    stdin = None

    def poll(self) -> int:
        return 0


# A sharing violation matters only on a record poll after the transport exited, and
# `run_command` draws a random execution id, so no public call can hold that record's
# open at that moment: these tests drive the poll loop directly.
def _drive_with_held_record(tmp_path: Path, monkeypatch, held_opens: int):
    """Drive a terminal record whose first ``held_opens`` opens hit a sharing violation."""
    paths = execution_records.execution_paths("e" * 32, booley_dir=tmp_path)
    paths.root.mkdir(parents=True)
    execution_records.atomic_write_json(
        paths.record,
        {
            "schema_version": execution_records.PROTOCOL_VERSION,
            "state": "terminal",
            "exit_code": 7,
            "tree_terminal": True,
            "terminal_cause": "exited",
        },
    )
    hold_opens(monkeypatch, {paths.record: held_opens})
    return runtime_attachment._drive_execution(
        _ExitedTransport(),  # type: ignore[arg-type]
        _ExitedTransport(),  # type: ignore[arg-type]
        paths,
        runtime_attachment._PendingSignals(),
    )


@pytest.mark.parametrize(
    ("held", "logged"),
    [pytest.param(1, False, id="transient"), pytest.param(3, True, id="outlasts-one-poll")],
)
def test_record_poll_survives_sharing_error(
    tmp_path: Path, monkeypatch, caplog, held: int, logged: bool
) -> None:
    result = _drive_with_held_record(tmp_path, monkeypatch, held)
    assert (result.exit_code, result.terminal_cause) == (7, "exited")
    assert ("Cannot read execution record" in caplog.text) is logged


# In-Sandbox script tails that lose the command; killing the supervisor also ends the
# transport, as a Sandbox stop does.
_KILL = "os.kill(os.getppid(), signal.SIGKILL)\n"
_CANCEL = "r.request_cancellation(paths, signum=signal.SIGTERM, reason={!r})\ntime.sleep(60)\n"
_RECOVERED = (
    # Wait out the supervisor's own `running` write, so it cannot replace this record.
    f"end = time.monotonic() + {hang_guard_s()}\n"
    "while (r.read_json(paths.record) or {}).get('state') != 'running' and time.monotonic() < end:\n"
    "    time.sleep(0.01)\n"
    "r.atomic_write_json(paths.record, dict(schema_version=r.PROTOCOL_VERSION, state='terminal',"
    " exit_code=125, tree_terminal=True, terminal_cause='orphan_recovered'))\n"
) + _KILL
_TRANSPORT = "transport_lost"
_LEASE = "lease_recovery"
# case: (the Sandbox afterwards, script tail, exit code, recorded cause, message facts)
_LOSSES = {
    "stopped": ("stopped", _KILL, 125, "recovery_timeout", ["stopped", "`booley session up`"]),
    "replaced": ("replaced", _KILL, 125, "recovery_timeout", ["was replaced"]),
    "still-running": (
        "same",
        _KILL,
        125,
        "recovery_timeout",
        ["still running", "recovery timeout"],
    ),
    "cannot-inspect": ("unknown", _KILL, 125, "recovery_timeout", ["cannot inspect"]),
    "transport-lost": ("same", _CANCEL.format(_TRANSPORT), 143, _TRANSPORT, ["`docker exec`"]),
    "unknown-cause": ("same", _CANCEL.format(_LEASE), 143, _LEASE, ["cause lease_recovery"]),
    "orphan-recovered": ("same", _RECOVERED, 125, "orphan_recovered", ["supervisor died"]),
}


@pytest.mark.parametrize("case", list(_LOSSES))
def test_lost_execution_names_its_cause(
    project: Path,
    docker: FakeDocker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
) -> None:
    after, tail, exit_code, cause, facts = _LOSSES[case]
    started_id = "c" * 64
    # The command ran in `started_id`; this sets up the Project's Sandbox as found after the loss.
    name = docker.add_headless_session(project, running=after != "stopped")
    if after == "same":
        del docker.containers["session-name"]
        docker.containers[name] = docker.containers[name] | {"Id": started_id}
    else:
        docker.containers["session-name"] = {"Id": started_id, "Image": "sha256:session"}
    if after == "unknown":
        docker.answer("ps", code=1, stderr="Cannot connect to the Docker daemon")
    monkeypatch.setattr(  # boundary: the recovery deadline (clock); no setting shortens the 12 s
        runtime_attachment, "_RECOVERY_LIMIT_SECONDS", 0.5
    )
    interrupt = signal.getsignal(signal.SIGINT)
    inspecting: list[object] = []

    def observe() -> None:
        docker.wait_until_paused()
        inspecting.append(signal.getsignal(signal.SIGINT))
        docker.resume()

    script = (
        "import os,signal,time\nfrom booley.runtime import execution_records as r\n"
        "paths = r.execution_paths(os.environ[r.RUNTIME_EXECUTION_ENV])\n"
    ) + tail

    with ThreadPoolExecutor(1) as observer:  # joins the observer on every exit
        if cause == "recovery_timeout":  # hold the inspection to see its Ctrl-C handler
            docker.pause_after("ps")
            observer.submit(observe)
        result = runtime_attachment.run_command(
            project, started_id, [sys.executable, "-c", script], tty=False, sandbox_name="lost-box"
        )

    assert (result.exit_code, result.terminal_cause) == (exit_code, cause)
    [message] = [record.getMessage() for record in caplog.records]
    assert all(fact in message for fact in ["'lost-box'", *facts]), message
    # A hung inspection after the loss must stay interruptible by Ctrl-C.
    assert inspecting == ([interrupt] if cause == "recovery_timeout" else [])
    assert [call[0] for call in docker.calls].count("ps") == len(inspecting)


_TRANSPORT_PROXY = """\
import os, signal, subprocess, sys
from pathlib import Path
pid_file = Path(sys.argv[1])
child = subprocess.Popen(sys.argv[2:], start_new_session=True)
signal.signal(signal.SIGINT, signal.SIG_DFL)
pending = pid_file.with_suffix(".tmp")
pending.write_text(str(os.getpid()), encoding="utf-8")
pending.replace(pid_file)
raise SystemExit(child.wait())
"""


def _install_run_transport_proxy(monkeypatch: pytest.MonkeyPatch, pid_file: Path) -> None:
    real_exec_argv = runtime_attachment.exec_argv

    def proxied_exec_argv(container: str, command: list[str], **kwargs):
        argv = real_exec_argv(container, command, **kwargs)
        if "run" in command and "attach" not in command:
            return [sys.executable, "-c", _TRANSPORT_PROXY, str(pid_file), *argv]
        return argv

    monkeypatch.setattr(  # boundary: the docker exec transport process
        runtime_attachment, "exec_argv", proxied_exec_argv
    )


def test_abrupt_transport_termination_triggers_stdin_eof_cleanup(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrapper_pid_file = tmp_path / "wrapper.pid"
    descendant_pid_file = tmp_path / "descendant.pid"
    _install_run_transport_proxy(monkeypatch, wrapper_pid_file)
    leader_script = setsid_leader_command(descendant_pid_file)[2]
    stop = threading.Event()

    def kill_transport() -> None:
        deadline = time.monotonic() + hang_guard_s()
        while not stop.is_set() and time.monotonic() < deadline:
            if wrapper_pid_file.exists() and descendant_pid_file.exists():
                wrapper_pid = int(wrapper_pid_file.read_text(encoding="utf-8"))
                os.kill(wrapper_pid, signal.SIGKILL)
                return
            stop.wait(0.01)

    killer = threading.Thread(target=kill_transport, daemon=True)
    killer.start()
    descendant_alive_after: bool | None = None
    try:
        result = _attach(project, leader_script)
        descendant_pid = int(descendant_pid_file.read_text(encoding="utf-8"))
        descendant_alive_after = non_zombie_alive(descendant_pid)
    finally:
        stop.set()
        killer.join(timeout=hang_guard_s())
        if descendant_pid_file.exists():
            desc_pid = int(descendant_pid_file.read_text(encoding="utf-8"))
            if non_zombie_alive(desc_pid):
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(desc_pid, signal.SIGKILL)

    assert result == runtime_attachment.ExecutionResult(143, "terminal", True, "transport_lost")
    assert descendant_alive_after is False
    executions = project / ".booley" / "common" / ".runtime" / "executions"
    assert list(executions.glob("*/attachment-heartbeat")) == []
    assert list(executions.glob("*/cancel.json")) == []


def test_terminal_ctrl_c_hitting_transport_still_cancels_cleanly(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    wrapper_pid_file = tmp_path / "wrapper.pid"
    ready = tmp_path / "command-ready"
    _install_run_transport_proxy(monkeypatch, wrapper_pid_file)

    script = (
        "import signal,sys,time\n"
        "signal.signal(signal.SIGINT,lambda *_args: sys.exit(0))\n"
        f"open({str(ready)!r}, 'w').close()\n"
        "time.sleep(120)\n"
    )
    stop = threading.Event()

    def interrupt_both() -> None:
        deadline = time.monotonic() + hang_guard_s()
        while not stop.is_set() and time.monotonic() < deadline:
            if wrapper_pid_file.exists() and ready.exists():
                wrapper_pid = int(wrapper_pid_file.read_text(encoding="utf-8"))
                os.kill(os.getpid(), signal.SIGINT)
                os.kill(wrapper_pid, signal.SIGINT)
                return
            stop.wait(0.01)

    interrupter = threading.Thread(target=interrupt_both, daemon=True)
    interrupter.start()
    try:
        result = _attach(project, script)
    finally:
        stop.set()
        interrupter.join(timeout=hang_guard_s())

    assert result == runtime_attachment.ExecutionResult(
        0, "terminal", True, "cancelled", signal.SIGINT
    )
    assert caplog.records == []
    executions = project / ".booley" / "common" / ".runtime" / "executions"
    assert list(executions.glob("*/attachment-heartbeat")) == []
    assert list(executions.glob("*/cancel.json")) == []


def test_sigint_before_supervisor_starts_cancels_without_recovery_timeout(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    real_exec_argv = runtime_attachment.exec_argv
    pid_file = tmp_path / "transport.pid"

    def prestart_exit_argv(container: str, command: list[str], **kwargs):
        if "run" in command and "attach" not in command:
            script = (
                "import os,signal,time\n"
                "from pathlib import Path\n"
                "signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
                f"p = Path({str(pid_file)!r})\n"
                "p.with_suffix('.tmp').write_text(str(os.getpid()), encoding='utf-8')\n"
                "p.with_suffix('.tmp').replace(p)\n"
                "time.sleep(30)\n"
            )
            return [sys.executable, "-c", script]
        return real_exec_argv(container, command, **kwargs)

    monkeypatch.setattr(  # boundary: docker exec client killed before supervisor starts
        runtime_attachment, "exec_argv", prestart_exit_argv
    )
    stop = threading.Event()

    def send_sigint() -> None:
        deadline = time.monotonic() + hang_guard_s()
        while not stop.is_set() and time.monotonic() < deadline:
            if pid_file.exists():
                transport_pid = int(pid_file.read_text(encoding="utf-8"))
                os.kill(os.getpid(), signal.SIGINT)
                os.kill(transport_pid, signal.SIGINT)
                return
            stop.wait(0.01)

    interrupter = threading.Thread(target=send_sigint, daemon=True)
    interrupter.start()
    t0 = time.monotonic()
    try:
        result = _attach(project, "pass")
    finally:
        stop.set()
        interrupter.join(timeout=hang_guard_s())

    assert result == runtime_attachment.ExecutionResult(
        128 + signal.SIGINT, "terminal", True, "cancelled", signal.SIGINT
    )
    assert time.monotonic() - t0 < runtime_attachment._RECOVERY_LIMIT_SECONDS / 2
    assert caplog.records == []


def test_normal_execution_writes_no_heartbeat_and_reads_record_once(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_read = runtime_attachment.read_json
    reads = 0

    def counting_read(path: Path):
        nonlocal reads
        reads += 1
        return real_read(path)

    # Counts post-exit record reads to prove 50ms polling is gone.
    monkeypatch.setattr(runtime_attachment, "read_json", counting_read)
    result = _attach(project, "import time; time.sleep(0.4)")

    assert result == runtime_attachment.ExecutionResult(0, "terminal", True, "exited")
    assert reads == 1
    executions = project / ".booley" / "common" / ".runtime" / "executions"
    assert list(executions.glob("*/attachment-heartbeat")) == []
    assert list(executions.glob("*/force-cancel")) == []


def test_stale_sandbox_image_without_attach_subcommand_reports_protocol_unavailable(
    project: Path, docker: FakeDocker, caplog
) -> None:
    docker.answer("exec", "attach", code=2)
    name = docker.add_headless_session(project)

    result = runtime_attachment.run_command(project, name, ["true"], tty=False)

    assert result == runtime_attachment.ExecutionResult(
        125, "unrecoverable", False, "protocol_unavailable"
    )
    assert [record.getMessage() for record in caplog.records] == [
        "Sandbox execution protocol is unavailable or incompatible; "
        "run `booley session refresh` on the host"
    ]


def test_non_tty_attachment_forwards_piped_stdin_past_eof(project: Path, tmp_path: Path) -> None:
    received = tmp_path / "stdin.txt"
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "data = sys.stdin.read()\n"
        "time.sleep(0.1)\n"
        f"Path({str(received)!r}).write_text(data, encoding='utf-8')\n"
    )
    read_fd, write_fd = os.pipe()
    saved_stdin = os.dup(0)
    try:
        os.write(write_fd, b"hello from pipe\n")
        os.close(write_fd)
        write_fd = -1
        os.dup2(read_fd, 0)
        os.close(read_fd)
        read_fd = -1
        result = _attach(project, script)
    finally:
        os.dup2(saved_stdin, 0)
        os.close(saved_stdin)
        if read_fd >= 0:
            os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)

    assert result == runtime_attachment.ExecutionResult(0, "terminal", True, "exited")
    assert received.read_text(encoding="utf-8") == "hello from pipe\n"


def _seed_stale_terminal(booley_dir: Path, execution_id: str) -> Path:
    paths = execution_records.execution_paths(execution_id, booley_dir=booley_dir)
    execution_records.atomic_write_json(
        paths.record,
        {
            "schema_version": execution_records.PROTOCOL_VERSION,
            "state": "terminal",
            "exit_code": 0,
            "tree_terminal": True,
            "terminal_cause": "exited",
        },
    )
    old_mtime = time.time() - execution_records.EXECUTION_RETENTION_SECONDS - 60
    os.utime(paths.record, (old_mtime, old_mtime))
    return paths.record


def test_run_command_resolution_branches_honor_checkout_and_authoritative_root(
    tmp_path: Path, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker.containers["session-name"] = {"Image": "sha256:session"}
    docker.answer(*_NO_SUPERVISOR, code=127)
    ambient_project = tmp_path / "ambient"
    uninit_checkout = tmp_path / "uninit-checkout"
    uninit_auth = tmp_path / "uninit-auth"
    (ambient_project / ".booley").mkdir(parents=True)
    uninit_checkout.mkdir()
    (uninit_auth / ".booley").mkdir(parents=True)

    ambient_stale = _seed_stale_terminal(ambient_project / ".booley", "a" * 32)
    auth_stale = _seed_stale_terminal(uninit_auth / ".booley", "b" * 32)

    monkeypatch.setenv("BOOLEY_DIR", str(ambient_project / ".booley"))

    runtime_attachment.run_command(uninit_checkout, "session-name", ["true"], tty=False)
    assert not ambient_stale.exists()
    assert auth_stale.exists()

    runtime_attachment.run_command(
        uninit_auth, "session-name", ["true"], tty=False, cwd=str(tmp_path)
    )
    assert not auth_stale.exists()
