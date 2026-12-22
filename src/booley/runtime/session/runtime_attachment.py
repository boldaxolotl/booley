"""Supervised command execution through a Sandbox attachment."""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import FrameType
from typing import Any

from booley.core.booley_dir import BooleyPaths
from booley.core.boundary import BoundaryError, as_str, require_int
from booley.runtime.execution_records import (
    PROTOCOL_VERSION,
    RUNTIME_EXECUTION_ENV,
    ExecutionId,
    ExecutionPaths,
    execution_paths,
    gc_terminal_executions,
    read_json,
)
from booley.runtime.process_group import (
    ProcessGroup,
    own_process_group,
    owned_group_kwargs,
    release_process_group,
    terminate_process_group,
)
from booley.runtime.session import _session_ops
from booley.runtime.session.session_argv import exec_argv
from booley.runtime.session_errors import SessionError

_ATTACH_READY_TIMEOUT_S = 10.0
_RECOVERY_FORCE_SECONDS = 4.0
_RECOVERY_LIMIT_SECONDS = 12.0
_WAIT_SLICE_SECONDS = 0.02

# Causes that need no extra line: the command's own exit, the user's host signal, and a
# spawn failure the supervisor has already printed.
_QUIET_CAUSES = frozenset({"exited", "cancelled", "spawn_error"})
_LOSS_PHRASES = {
    "context_mismatch": "the command's execution context did not match this run",
    "transport_lost": "the `docker exec` connection to the Sandbox ended",
    "orphan_recovered": "its supervisor died and Booley stopped its remaining processes",
}

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExecutionResult:
    """Authoritative terminal result from the in-Sandbox supervisor."""

    exit_code: int
    state: str
    tree_terminal: bool
    terminal_cause: str
    host_signal: int | None = None
    """First host signal the attachment captured and forwarded as a cancel."""


class SupervisedExecutionDriver:
    """Drive one preallocated execution ID through bounded terminal proof."""

    def __init__(
        self,
        project_data: Path,
        *,
        project_root: Path,
        container: str,
        sandbox_name: str,
        cwd: str | None = None,
    ) -> None:
        self._project_data = project_data
        self._project_root = project_root
        self._container = container
        self._sandbox_name = sandbox_name
        self._cwd = cwd

    def run(self, execution_id: ExecutionId, transport_argv: list[str]) -> ExecutionResult:
        paths = execution_paths(execution_id, booley_dir=self._project_data)
        pending = _PendingSignals()
        attach_argv = exec_argv(
            self._container,
            _attach_command(execution_id),
            tty=False,
            env={RUNTIME_EXECUTION_ENV: execution_id},
        )
        with _capture_host_signals(pending):
            watcher = subprocess.Popen(
                attach_argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                **owned_group_kwargs(),
            )
            watcher_group = own_process_group(watcher)
            process: subprocess.Popen[Any] | None = None
            stdout_busy = False
            try:
                ready_failure, stdout_busy = _wait_attach_ready(watcher, watcher_group, pending)
                if ready_failure is not None:
                    result = ready_failure
                else:
                    process = subprocess.Popen(transport_argv)
                    result = _drive_execution(process, watcher, paths, pending)
            finally:
                _close_stream(watcher.stdin)
                if process is not None:
                    _stop_transport(process)
                _stop_watcher(watcher, watcher_group)
                if not stdout_busy:
                    _close_stream(watcher.stdout)
                release_process_group(watcher)
        # Outside the signal capture: inspecting a hung Docker must stay interruptible.
        self._report(result)
        return replace(result, host_signal=pending.signum)

    def _report(self, result: ExecutionResult) -> None:
        if self._cwd is not None and result.terminal_cause in {
            "protocol_unavailable",
            "protocol_mismatch",
        }:
            # A vanished directory and a broken image look the same here.
            logger.error(
                "Sandbox startup failed with selected directory %r; "
                "directory and protocol startup could not be distinguished",
                self._cwd,
            )
        else:
            _report_execution_failure(
                result, self._project_root, self._container, self._sandbox_name
            )


@dataclass
class _PendingSignals:
    signum: int | None = None
    count: int = 0

    def receive(self, signum: int, _frame: FrameType | None) -> None:
        self.signum = self.signum or signum
        self.count += 1


@contextlib.contextmanager
def _capture_host_signals(pending: _PendingSignals):
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        signals.append(signal.SIGHUP)
    previous = {signum: signal.getsignal(signum) for signum in signals}
    try:
        for signum in signals:
            signal.signal(signum, pending.receive)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _attach_command(execution_id: str) -> list[str]:
    return [
        "python3",
        "-P",
        "-m",
        "booley.runtime.execution_supervisor",
        "attach",
        "--execution-id",
        execution_id,
    ]


def _supervisor_command(execution_id: str, command: list[str], *, tty: bool) -> list[str]:
    supervisor = [
        "python3",
        "-P",
        "-m",
        "booley.runtime.execution_supervisor",
        "run",
        "--execution-id",
        execution_id,
        "--attach-channel",
    ]
    if tty:
        supervisor.append("--tty")
    return [*supervisor, "--", *command]


def _close_stream(stream: Any) -> None:
    if stream is not None:
        with contextlib.suppress(OSError, ValueError):
            stream.close()


def _wait_attach_ready(
    watcher: subprocess.Popen[bytes], watcher_group: ProcessGroup, pending: _PendingSignals
) -> tuple[ExecutionResult | None, bool]:
    """Wait for the companion ``attach`` stream to emit ``ready\\n``."""
    line_box: list[bytes] = []
    done = threading.Event()

    def _read_ready() -> None:
        try:
            if watcher.stdout is not None:
                line_box.append(watcher.stdout.readline())
        except (OSError, ValueError):
            pass
        finally:
            done.set()

    reader = threading.Thread(target=_read_ready, daemon=True)
    reader.start()
    deadline = time.monotonic() + _ATTACH_READY_TIMEOUT_S
    result: ExecutionResult | None = None
    try:
        while not done.wait(_WAIT_SLICE_SECONDS):
            if pending.signum is not None:
                result = ExecutionResult(128 + pending.signum, "terminal", True, "cancelled")
                break
            if time.monotonic() >= deadline:
                result = ExecutionResult(125, "unrecoverable", False, "protocol_unavailable")
                break
        else:
            if pending.signum is not None:
                result = ExecutionResult(128 + pending.signum, "terminal", True, "cancelled")
            elif not (line_box and line_box[0].strip() == b"ready"):
                result = ExecutionResult(125, "unrecoverable", False, "protocol_unavailable")
    finally:
        if result is not None:
            _close_stream(watcher.stdin)
        if not done.is_set():
            _stop_watcher(watcher, watcher_group)
        reader.join(timeout=2.0)
    return result, reader.is_alive()


def _terminal_result(payload: dict[str, Any] | None) -> ExecutionResult | None:
    if payload is None:
        return None
    if payload.get("schema_version") != PROTOCOL_VERSION:
        return ExecutionResult(125, "unrecoverable", False, "protocol_mismatch")
    state = payload.get("state")
    if state not in {"terminal", "unrecoverable"}:
        return None
    try:
        exit_code = require_int(payload.get("exit_code"), field="execution exit_code")
    except BoundaryError:
        exit_code = 125
    cause = as_str(payload.get("terminal_cause"), "unknown") or "unknown"
    return ExecutionResult(
        exit_code=exit_code,
        state=state,
        tree_terminal=payload.get("tree_terminal") is True,
        terminal_cause=cause,
    )


def _stop_transport(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=1)
    if process.poll() is None:
        with contextlib.suppress(OSError):
            process.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            process.wait(timeout=2)


def _stop_watcher(watcher: subprocess.Popen[Any], group: ProcessGroup) -> None:
    if watcher.poll() is not None:
        return
    with contextlib.suppress(subprocess.TimeoutExpired):
        watcher.wait(timeout=1)
    if watcher.poll() is None:
        terminate_process_group(watcher, group, grace_seconds=2)


def _send_cancel(watcher: subprocess.Popen[Any], signum: int, *, force: bool) -> None:
    stream = getattr(watcher, "stdin", None)
    if stream is None or getattr(stream, "closed", False):
        return
    with contextlib.suppress(OSError, ValueError):
        stream.write(f"cancel {signum} {1 if force else 0}\n".encode("ascii"))
        stream.flush()


@dataclass
class _CancelState:
    sent_count: int = 0
    force_sent: bool = False
    recovery_started: float | None = None

    def forward(
        self, watcher: subprocess.Popen[Any], pending: _PendingSignals, now: float
    ) -> None:
        if pending.signum is not None and pending.count > self.sent_count:
            force = self.force_sent or pending.count > 1
            _send_cancel(watcher, pending.signum, force=force)
            self.sent_count = pending.count
            self.force_sent = force
            self.recovery_started = self.recovery_started or now
        if (
            self.recovery_started is not None
            and not self.force_sent
            and now - self.recovery_started >= _RECOVERY_FORCE_SECONDS
        ):
            _send_cancel(watcher, pending.signum or signal.SIGTERM, force=True)
            self.force_sent = True


def _read_execution_record(paths: ExecutionPaths) -> tuple[dict[str, Any] | None, bool]:
    """Read the execution record, returning ``(None, False)`` on transient read error."""
    try:
        return read_json(paths.record), True
    except OSError as exc:
        # A sharing error outlasting the read retries is "indeterminate this
        # pass", not "no record": skip the terminal/startup checks, poll again.
        logger.warning("Cannot read execution record %s this pass: %s", paths.record, exc)
        return None, False


def _await_terminal_record(paths: ExecutionPaths, deadline: float) -> ExecutionResult:
    while True:
        payload, _readable = _read_execution_record(paths)
        result = _terminal_result(payload)
        if result is not None:
            return result
        if time.monotonic() >= deadline:
            return ExecutionResult(125, "unrecoverable", False, "recovery_timeout")
        time.sleep(_WAIT_SLICE_SECONDS)


def _check_absent_record_after_exit(
    watcher: subprocess.Popen[Any], paths: ExecutionPaths
) -> ExecutionResult:
    _close_stream(getattr(watcher, "stdin", None))
    if watcher.poll() is None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            watcher.wait(timeout=2.0)
    payload, _readable = _read_execution_record(paths)
    result = _terminal_result(payload)
    if result is not None:
        return result
    return ExecutionResult(125, "unrecoverable", False, "protocol_unavailable")


def _drive_execution(
    process: subprocess.Popen[Any],
    watcher: subprocess.Popen[Any],
    paths: ExecutionPaths,
    pending: _PendingSignals,
) -> ExecutionResult:
    state = _CancelState()
    while process.poll() is None:
        now = time.monotonic()
        state.forward(watcher, pending, now)
        if (
            state.recovery_started is not None
            and now - state.recovery_started >= _RECOVERY_LIMIT_SECONDS
        ):
            return ExecutionResult(125, "unrecoverable", False, "recovery_timeout")
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=_WAIT_SLICE_SECONDS)

    now = time.monotonic()
    state.forward(watcher, pending, now)
    payload, record_readable = _read_execution_record(paths)
    if pending.signum is not None:
        if payload is None and record_readable:
            _close_stream(getattr(watcher, "stdin", None))
            return ExecutionResult(128 + pending.signum, "terminal", True, "cancelled")
    else:
        result = _terminal_result(payload)
        if result is not None:
            return result
        if payload is None and record_readable:
            return _check_absent_record_after_exit(watcher, paths)
        _close_stream(getattr(watcher, "stdin", None))
        state.recovery_started = state.recovery_started or now

    recovery_started = state.recovery_started or time.monotonic()
    deadline = recovery_started + _RECOVERY_LIMIT_SECONDS
    while watcher.poll() is None and time.monotonic() < deadline:
        state.forward(watcher, pending, time.monotonic())
        with contextlib.suppress(subprocess.TimeoutExpired):
            watcher.wait(timeout=_WAIT_SLICE_SECONDS)
    if watcher.poll() is None:
        return ExecutionResult(125, "unrecoverable", False, "recovery_timeout")
    return _await_terminal_record(paths, deadline)


def _report_execution_failure(
    result: ExecutionResult, project_root: Path, container: str, sandbox_name: str
) -> None:
    """Log why the execution was lost; the exit code stays the caller's."""
    cause = result.terminal_cause
    if cause in _QUIET_CAUSES:
        return
    if cause in {"protocol_mismatch", "protocol_unavailable"}:
        remedy = _session_ops.sandbox_remedy(project_root)
        logger.error("Sandbox execution protocol is unavailable or incompatible; %s", remedy)
    elif cause == "recovery_timeout":
        logger.error("%s", _lost_sandbox_message(project_root, container, sandbox_name))
    else:
        phrase = _LOSS_PHRASES.get(cause, f"cause {cause}")
        logger.error("Sandbox %r lost the command: %s", sandbox_name, phrase)


def _lost_sandbox_message(project_root: Path, container: str, sandbox_name: str) -> str:
    """Describe a recovery timeout from the Project's running Sandbox as it is now."""
    try:
        running = _session_ops.resolve_running_sandbox(project_root)
    except SessionError as exc:
        return (
            f"lost the command in Sandbox {sandbox_name!r} (recovery timeout); "
            f"cannot inspect the Sandbox: {exc}"
        )
    if running is None:
        return (
            f"Sandbox {sandbox_name!r} stopped while the command ran, so the command was lost; "
            "start it again with `booley session up` on the host, then rerun the command"
        )
    if running.container_id != container:
        return (
            f"Sandbox {sandbox_name!r} was replaced while the command ran, "
            "so the command was lost; rerun it in the new Sandbox"
        )
    return (
        f"Sandbox {sandbox_name!r} is still running, but the command's execution supervisor "
        f"stopped reporting for {_RECOVERY_LIMIT_SECONDS:g} s (recovery timeout), "
        "so the command was lost"
    )


def probe_command_cwd(container_id: str, cwd: str) -> None:
    """Refuse a selected Sandbox directory the agent user cannot enter.

    Discovery only maps into the issued ``/work``
    mount, so a probe inside the Sandbox is the whole check.
    """
    probe = _session_ops.run_argv(
        [
            "docker",
            "exec",
            "--user",
            "agent",
            "--workdir",
            "/",
            container_id,
            "python3",
            "-I",
            "-c",
            "import os,sys; p=sys.argv[1]; sys.exit(0 if os.path.isdir(p) and os.access(p, os.R_OK | os.X_OK) else 1)",
            cwd,
        ],
        timeout=10,
    )
    if probe.returncode:
        raise SessionError(f"Sandbox directory {cwd!r} is missing or inaccessible")


def run_command(
    project_root: Path,
    container_id: str,
    command: list[str],
    *,
    tty: bool,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    sandbox_name: str | None = None,
) -> ExecutionResult:
    """Run one explicit command and own it through complete scoped cleanup.

    *container_id* is the Sandbox container's immutable ID; a lost command is reported
    as "replaced" when the Project's running Sandbox has another one. *sandbox_name*
    names the Sandbox in failure messages and defaults to the ID.
    """
    if cwd is not None:
        probe_command_cwd(container_id, cwd)

    execution_id = ExecutionId(uuid.uuid4().hex)
    project_data = (
        BooleyPaths.for_authoritative_root(project_root)
        if cwd is not None
        else BooleyPaths.for_checkout(project_root)
    ).checkout_dir
    gc_terminal_executions(project_data)
    supervisor = _supervisor_command(execution_id, command, tty=tty)
    docker_argv = exec_argv(
        container_id,
        supervisor,
        tty=tty,
        env={**(env or {}), RUNTIME_EXECUTION_ENV: execution_id},
        cwd=cwd,
    )
    driver = SupervisedExecutionDriver(
        project_data,
        project_root=project_root,
        container=container_id,
        sandbox_name=sandbox_name or container_id,
        cwd=cwd,
    )
    return driver.run(execution_id, docker_argv)


def exit_like_command(result: ExecutionResult) -> int:
    """Return the command's exit status, or die by the host signal it did not handle.

    A command the forwarded signal ended reports ``128 + signum``. Once its cleanup is
    complete, re-sending that signal lets the caller see this process die by it too, as
    a Standalone Job does.
    """
    signum = result.host_signal
    # Windows has no death by a signal: there os.kill(SIGINT) ends with exit code 2.
    if (
        os.name != "nt"
        and result.tree_terminal
        and signum is not None
        and result.exit_code == 128 + signum
    ):
        signal.signal(signum, signal.SIG_DFL)  # pragma: no cover - the process dies
        os.kill(os.getpid(), signum)  # pragma: no cover - before coverage saves
    return result.exit_code
