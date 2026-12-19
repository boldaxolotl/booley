"""Supervise one Sandbox Attachment command through complete process-tree exit.

The host-side Sandbox Attachment owns a durable record and signals liveness and
cancellation over a companion non-TTY ``attach`` stream (or direct stdin EOF).
This in-Sandbox supervisor is a Linux subreaper: descendants that outlive their
immediate parent are adopted here, so a child that calls ``setsid()`` cannot
escape scoped cleanup.  Adopted orphans are reaped as they exit, so none stays a
zombie while the command runs.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import logging
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from types import FrameType
from typing import Any

from booley.core.atomic_files import atomic_write_json
from booley.core.boundary import BoundaryError, as_float, as_str, require_int
from booley.core.timefmt import utc_now_rfc3339
from booley.runtime.execution_records import (
    PROTOCOL_VERSION,
    RELEASE_TOKEN_ENV,
    ExecutionId,
    ExecutionPaths,
    child_context_matches,
    execution_paths,
    read_json,
    read_release_tokens,
    request_cancellation,
)
from booley.runtime.heartbeat import reaper_heartbeat
from booley.runtime.pid import ProcessIdentity, capture_process_identity
from booley.runtime.process_tree import descendant_pids, environment_value, is_zombie_child_of

_PR_SET_CHILD_SUBREAPER = 36
_POLL_SECONDS = 0.02
_CANCEL_POLL_MS = 100
_FORCE_REAP_SECONDS = 5.0
_EXECUTION_HEARTBEAT_SECONDS = 0.25
_MAX_ATTACH_BUFFER_BYTES = 65536
_POLLRDHUP = getattr(select, "POLLRDHUP", 0)
_STDIN_EOF_EVENTS = (
    getattr(select, "POLLHUP", 0)
    | getattr(select, "POLLERR", 0)
    | getattr(select, "POLLNVAL", 0)
    | _POLLRDHUP
)

logger = logging.getLogger(__name__)


@dataclass
class _RuntimeSignals:
    signum: int | None = None
    count: int = 0

    def receive(self, signum: int, _frame: FrameType | None) -> None:
        self.signum = self.signum or signum
        self.count += 1


def _noop_sigchld(_signum: int, _frame: FrameType | None) -> None:
    pass


@contextlib.contextmanager
def _capture_runtime_signals(pending: _RuntimeSignals):
    wake_r, wake_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    signals = [signal.SIGINT, signal.SIGTERM, signal.SIGHUP]
    previous = {signum: signal.getsignal(signum) for signum in [*signals, signal.SIGCHLD]}
    previous_wakeup: int | None = None
    try:
        previous_wakeup = signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
        signal.signal(signal.SIGCHLD, _noop_sigchld)
        for signum in signals:
            signal.signal(signum, pending.receive)
        yield wake_r
    finally:
        if previous_wakeup is not None:
            signal.set_wakeup_fd(previous_wakeup)
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        os.close(wake_r)
        os.close(wake_w)


def _become_subreaper() -> None:
    if sys.platform != "linux":
        raise RuntimeError("Sandbox Attachment execution supervision requires Linux")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))


def _attach_address(execution_id: ExecutionId) -> str:
    return f"\0booley-attach-{execution_id}"


def _peer_uid_matches(sock: socket.socket) -> bool:
    so_peercred = getattr(socket, "SO_PEERCRED", 17)
    creds = sock.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("iII"))
    _pid, uid, _gid = struct.unpack("iII", creds)
    return uid == os.getuid()


def _parse_attach_line(raw: bytes) -> tuple[str, bool, int] | None:
    parts = raw.decode("ascii", errors="ignore").strip().split()
    if len(parts) != 3 or parts[0] != "cancel":
        return None
    try:
        signum = int(parts[1])
        force_flag = int(parts[2])
    except ValueError:
        return None
    return ("cancelled", force_flag != 0, signum if signum > 0 else signal.SIGINT)


def _merge_cancel(
    current: tuple[str, bool, int] | None, incoming: tuple[str, bool, int]
) -> tuple[str, bool, int]:
    if current is None:
        return incoming
    return (current[0], current[1] or incoming[1], current[2])


def _stdin_eof(fd: int = 0) -> bool:
    poller = select.poll()
    poller.register(fd, _POLLRDHUP)
    events = poller.poll(0)
    return bool(events and (events[0][1] & _STDIN_EOF_EVENTS))


@dataclass
class _AttachChannel:
    """Non-blocking liveness and cancellation channel from ``attach`` or direct stdin."""

    sock: socket.socket | None = None
    _buf: bytearray = field(default_factory=bytearray)
    cancel: tuple[str, bool, int] | None = None
    disconnected: bool = False

    @property
    def poll_fd(self) -> int:
        return self.sock.fileno() if self.sock is not None else 0

    @property
    def poll_events(self) -> int:
        return (select.POLLIN | _POLLRDHUP) if self.sock is not None else _POLLRDHUP

    def drain(self) -> tuple[tuple[str, bool, int] | None, bool]:
        if self.sock is None:
            if not self.disconnected and _stdin_eof(0):
                self.disconnected = True
            return self.cancel, self.disconnected
        self._recv_available()
        while b"\n" in self._buf:
            line, _, rest = self._buf.partition(b"\n")
            self._buf[:] = rest
            parsed = _parse_attach_line(bytes(line))
            if parsed is not None:
                self.cancel = _merge_cancel(self.cancel, parsed)
        return self.cancel, self.disconnected

    def _recv_available(self) -> None:
        assert self.sock is not None
        while not self.disconnected:
            try:
                chunk = self.sock.recv(4096)
            except BlockingIOError:
                return
            except OSError:
                self.disconnected = True
                return
            if not chunk:
                self.disconnected = True
                return
            self._buf.extend(chunk)
            if len(self._buf) >= _MAX_ATTACH_BUFFER_BYTES:
                return

    def close(self) -> None:
        if self.sock is not None:
            with contextlib.suppress(OSError):
                self.sock.close()


def _connect_attach(execution_id: ExecutionId) -> _AttachChannel | None:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(_attach_address(execution_id))
        if not _peer_uid_matches(sock):
            sock.close()
            return None
        sock.setblocking(False)
    except OSError:
        with contextlib.suppress(OSError):
            sock.close()
        return None
    return _AttachChannel(sock=sock)


def _accept_attach_peer(server: socket.socket) -> tuple[socket.socket | None, bytearray]:
    poller = select.poll()
    poller.register(0, select.POLLIN | _POLLRDHUP)
    poller.register(server.fileno(), select.POLLIN)
    buffered = bytearray()
    while True:
        events = dict(poller.poll())
        stdin_ev = events.get(0, 0)
        if stdin_ev & select.POLLIN:
            try:
                chunk = os.read(0, 4096)
            except OSError:
                return None, buffered
            if not chunk:
                return None, buffered
            if len(buffered) < _MAX_ATTACH_BUFFER_BYTES:
                buffered.extend(chunk[: _MAX_ATTACH_BUFFER_BYTES - len(buffered)])
        elif stdin_ev & _STDIN_EOF_EVENTS:
            return None, buffered
        if events.get(server.fileno(), 0) & select.POLLIN:
            peer = _try_accept_peer(server)
            if peer is not None:
                return peer, buffered


def _try_accept_peer(server: socket.socket) -> socket.socket | None:
    try:
        peer, _ = server.accept()
    except OSError:
        return None
    try:
        if _peer_uid_matches(peer):
            return peer
    except OSError:
        pass
    with contextlib.suppress(OSError):
        peer.close()
    return None


def _relay_attach(peer: socket.socket, buffered: bytearray) -> None:
    poller = select.poll()
    poller.register(0, select.POLLIN | _POLLRDHUP)
    poller.register(peer.fileno(), select.POLLIN | _POLLRDHUP)
    try:
        if buffered:
            peer.sendall(buffered)
        while True:
            events = dict(poller.poll())
            peer_ev = events.get(peer.fileno(), 0)
            if peer_ev & _STDIN_EOF_EVENTS:
                return
            if (peer_ev & select.POLLIN) and not peer.recv(4096):
                return
            stdin_ev = events.get(0, 0)
            if stdin_ev & select.POLLIN:
                chunk = os.read(0, 4096)
                if not chunk:
                    return
                peer.sendall(chunk)
            elif stdin_ev & _STDIN_EOF_EVENTS:
                return
    except OSError:
        return


def run_attach(execution_id: ExecutionId) -> int:
    """Bridge non-TTY host stdin EOF and cancel lines to the supervised ``run`` process."""
    if sys.platform != "linux":
        raise RuntimeError("Sandbox Attachment execution supervision requires Linux")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(_attach_address(execution_id))
        server.listen(1)
        server.setblocking(False)
        os.write(1, b"ready\n")
        peer, buffered = _accept_attach_peer(server)
    finally:
        server.close()
    if peer is None:
        return 0
    try:
        _relay_attach(peer, buffered)
    finally:
        peer.close()
    return 0


def _execution_record(
    *,
    state: str,
    supervisor: ProcessIdentity | None,
    leader: ProcessIdentity | None,
    exit_code: int | None = None,
    tree_terminal: bool = False,
    terminal_cause: str | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": PROTOCOL_VERSION,
        "state": state,
        "runtime_identity": supervisor.pid_namespace if supervisor is not None else None,
        "supervisor": supervisor.to_payload() if supervisor is not None else None,
        "leader": leader.to_payload() if leader is not None else None,
        "exit_code": exit_code,
        "tree_terminal": tree_terminal,
        "terminal_cause": terminal_cause,
        "updated_at": utc_now_rfc3339(),
    }


def _signal_processes(pids: set[int], signum: int) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(pid, signum)


def _owned_pids(paths: ExecutionPaths) -> list[int]:
    """Descendants cleanup ends: all, except processes carrying a recorded release token.

    The filter is per process: a live process below a released one that carries
    no recorded token stays owned. An exited process whose released parent has
    not collected it is not: it cannot run, and only that parent can reap it.
    """
    pids = descendant_pids(os.getpid())
    tokens = read_release_tokens(paths)
    if not tokens:
        return pids
    released = {pid for pid in pids if environment_value(pid, RELEASE_TOKEN_ENV) in tokens}
    return [pid for pid in pids if pid not in released and not is_zombie_child_of(pid, released)]


def _signal_owned_tree(signum: int, paths: ExecutionPaths) -> set[int]:
    pids = set(_owned_pids(paths))
    _signal_processes(pids, signum)
    return pids


def _reap_adopted(child: subprocess.Popen[Any]) -> None:
    """Reap every exited adopted orphan, never the uncollected direct child.

    While ``Popen`` has not collected the direct child, peek with ``WNOWAIT``
    and stop when the peek reports the direct child: ``Popen`` must collect
    it to keep its exit status. Polling, not a ``SIGCHLD`` handler, avoids
    racing ``Popen``'s own wait.
    """
    child.poll()
    while (orphan_pid := _exited_orphan_pid(child)) is not None:
        try:
            reaped_pid, _status = os.waitpid(orphan_pid, os.WNOHANG)
        except ChildProcessError:
            return
        if reaped_pid == 0:
            return


def _exited_orphan_pid(child: subprocess.Popen[Any]) -> int | None:
    """Return an exited child's PID unless it is the uncollected direct child."""
    try:
        exited = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return None
    if exited is None:
        return None
    if child.returncode is None and exited.si_pid == child.pid:
        return None
    return exited.si_pid


def _force_requested(
    paths: ExecutionPaths, channel: _AttachChannel, pending: _RuntimeSignals
) -> bool:
    cancel, _disconnected = channel.drain()
    if (cancel is not None and cancel[1]) or pending.count > 1:
        return True
    file_cancel = _cancellation_request(paths)
    return file_cancel is not None and file_cancel[1]


def _wait_for_tree_exit(
    child: subprocess.Popen[Any],
    timeout_s: float,
    paths: ExecutionPaths,
    *,
    watch_force: bool,
    repeated_signal: int,
    signaled: set[int],
    channel: _AttachChannel,
    pending: _RuntimeSignals,
) -> tuple[bool, bool]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        current = set(_owned_pids(paths))
        targets = current if repeated_signal == signal.SIGKILL else current - signaled
        _signal_processes(targets, repeated_signal)
        signaled.update(current)
        _reap_adopted(child)
        if not _owned_pids(paths):
            return True, False
        if watch_force and _force_requested(paths, channel, pending):
            return False, True
        time.sleep(_POLL_SECONDS)
    _reap_adopted(child)
    return not _owned_pids(paths), False


def _terminate_tree(
    child: subprocess.Popen[Any],
    paths: ExecutionPaths,
    *,
    grace_seconds: float,
    initial_signal: int,
    channel: _AttachChannel,
    pending: _RuntimeSignals,
    force: bool = False,
) -> bool:
    stages = (
        [(signal.SIGKILL, _FORCE_REAP_SECONDS)]
        if force
        else [
            (initial_signal, grace_seconds),
            (signal.SIGTERM, grace_seconds),
            (signal.SIGKILL, _FORCE_REAP_SECONDS),
        ]
    )
    for signum, timeout_s in stages:
        signaled = _signal_owned_tree(signum, paths)
        terminal, force_requested = _wait_for_tree_exit(
            child,
            timeout_s,
            paths,
            watch_force=signum != signal.SIGKILL,
            repeated_signal=signum,
            signaled=signaled,
            channel=channel,
            pending=pending,
        )
        if terminal:
            return True
        if force_requested:
            signaled = _signal_owned_tree(signal.SIGKILL, paths)
            terminal, _unused = _wait_for_tree_exit(
                child,
                _FORCE_REAP_SECONDS,
                paths,
                watch_force=False,
                repeated_signal=signal.SIGKILL,
                signaled=signaled,
                channel=channel,
                pending=pending,
            )
            return terminal
    return False


def _normal_exit_code(returncode: int) -> int:
    return 128 + (-returncode) if returncode < 0 else returncode


def _owned_tree_exit_code(
    root_returncode: int | None,
    requested_signal: int,
    *,
    cancelled: bool,
    cancellation_after_root_exit: bool,
) -> int:
    if (
        cancelled
        and not cancellation_after_root_exit
        and root_returncode is not None
        and root_returncode >= 0
    ):
        return root_returncode
    if cancelled:
        return 128 + requested_signal
    return _normal_exit_code(root_returncode or 0)


def _cancellation_request(paths: ExecutionPaths) -> tuple[str, bool, int] | None:
    if not paths.cancel.exists():
        return None
    try:
        cancel = read_json(paths.cancel)
    except OSError:
        return None
    if cancel is None:
        return None
    reason = as_str(cancel.get("reason"), "cancelled") or "cancelled"
    try:
        signum = require_int(cancel.get("signum"), field="cancellation signum")
    except BoundaryError:
        signum = signal.SIGINT
    return (reason, cancel.get("force") is True, signum if signum > 0 else signal.SIGINT)


def _drain_wakeup(wake_r: int) -> None:
    with contextlib.suppress(BlockingIOError, OSError):
        while os.read(wake_r, 256):
            pass


def _wait_until_stop(
    child: subprocess.Popen[Any],
    paths: ExecutionPaths,
    channel: _AttachChannel,
    pending: _RuntimeSignals,
    wake_r: int,
) -> tuple[str, bool, int]:
    poller = select.poll()
    poller.register(wake_r, select.POLLIN)
    poller.register(channel.poll_fd, channel.poll_events)
    while True:
        _drain_wakeup(wake_r)
        _reap_adopted(child)
        cancel, disconnected = channel.drain()
        if cancel is not None:
            return cancel
        if child.poll() is not None:
            if child.returncode is not None and child.returncode < 0 and disconnected:
                return "transport_lost", False, signal.SIGTERM
            return "exited", False, signal.SIGTERM
        cancellation = _cancellation_request(paths)
        if cancellation is not None:
            return cancellation
        if disconnected:
            return "transport_lost", False, signal.SIGTERM
        if pending.signum is not None:
            return "runtime_signal", pending.count > 1, pending.signum
        poller.poll(_CANCEL_POLL_MS)


def _finish_prestart_cancellation(
    paths: ExecutionPaths, supervisor: ProcessIdentity | None, cancellation: tuple[str, bool, int]
) -> int:
    reason, _force, signum = cancellation
    exit_code = 128 + signum
    atomic_write_json(
        paths.record,
        _execution_record(
            state="terminal",
            supervisor=supervisor,
            leader=None,
            exit_code=exit_code,
            tree_terminal=True,
            terminal_cause=reason,
        ),
    )
    return exit_code


def _finish_spawn_failure(
    paths: ExecutionPaths,
    supervisor: ProcessIdentity | None,
    executable: str,
    error: FileNotFoundError | PermissionError,
) -> int:
    missing = isinstance(error, FileNotFoundError)
    exit_code = 127 if missing else 126
    diagnostic = "command not found" if missing else "permission denied"
    print(f"{diagnostic}: {executable}", file=sys.stderr)
    atomic_write_json(
        paths.record,
        _execution_record(
            state="terminal",
            supervisor=supervisor,
            leader=None,
            exit_code=exit_code,
            tree_terminal=True,
            terminal_cause="spawn_error",
        ),
    )
    return exit_code


def _late_cancellation(
    paths: ExecutionPaths, channel: _AttachChannel
) -> tuple[str, bool, int] | None:
    channel_cancel, _disconnected = channel.drain()
    return channel_cancel or _cancellation_request(paths)


def _finish_owned_tree(
    child: subprocess.Popen[Any],
    paths: ExecutionPaths,
    supervisor: ProcessIdentity | None,
    leader: ProcessIdentity | None,
    stop: tuple[str, bool, int],
    grace_seconds: float,
    channel: _AttachChannel,
    pending: _RuntimeSignals,
) -> int:
    terminal_cause, force, requested_signal = stop
    cancelled = terminal_cause != "exited"
    cancellation_after_root_exit = False
    if cancelled:
        cancelling = _execution_record(state="cancelling", supervisor=supervisor, leader=leader)
        atomic_write_json(paths.record, cancelling)
    root_returncode = child.returncode
    tree_terminal = _terminate_tree(
        child,
        paths,
        grace_seconds=grace_seconds,
        initial_signal=requested_signal,
        channel=channel,
        pending=pending,
        force=force,
    )
    child.poll()
    root_returncode = child.returncode if root_returncode is None else root_returncode
    late = _late_cancellation(paths, channel) if not cancelled else None
    if late is not None:
        terminal_cause, _late_force, requested_signal = late
        cancelled = cancellation_after_root_exit = True
    exit_code = _owned_tree_exit_code(
        root_returncode,
        requested_signal,
        cancelled=cancelled,
        cancellation_after_root_exit=cancellation_after_root_exit,
    )
    final = _execution_record(
        state="terminal" if tree_terminal else "unrecoverable",
        supervisor=supervisor,
        leader=leader,
        exit_code=exit_code,
        tree_terminal=tree_terminal,
        terminal_cause=terminal_cause,
    )
    atomic_write_json(paths.record, final)
    return exit_code if tree_terminal else 125


def _supervise_connected(
    paths: ExecutionPaths,
    command: list[str],
    supervisor: ProcessIdentity | None,
    channel: _AttachChannel,
    grace_seconds: float,
    tty: bool,
) -> int:
    cancel, disconnected = channel.drain()
    prestart = cancel or _cancellation_request(paths)
    if prestart is not None:
        return _finish_prestart_cancellation(paths, supervisor, prestart)
    if disconnected:
        return _finish_prestart_cancellation(
            paths, supervisor, ("transport_lost", False, signal.SIGTERM)
        )
    grouped_tty = tty and os.isatty(0) and hasattr(os, "tcsetpgrp")
    pending = _RuntimeSignals()
    with _capture_runtime_signals(pending) as wake_r:
        try:
            child = subprocess.Popen(command, process_group=0 if grouped_tty else None)
        except (FileNotFoundError, PermissionError) as exc:
            return _finish_spawn_failure(paths, supervisor, command[0], exc)
        try:
            with _foreground_child(child, enabled=grouped_tty):
                leader = capture_process_identity(child.pid)
                running = _execution_record(state="running", supervisor=supervisor, leader=leader)
                atomic_write_json(paths.record, running)
                stop = _wait_until_stop(child, paths, channel, pending, wake_r)
            return _finish_owned_tree(
                child, paths, supervisor, leader, stop, grace_seconds, channel, pending
            )
        except BaseException:
            _terminate_tree(
                child,
                paths,
                grace_seconds=grace_seconds,
                initial_signal=signal.SIGKILL,
                channel=channel,
                pending=pending,
                force=True,
            )
            raise


def supervise(
    paths: ExecutionPaths,
    command: list[str],
    *,
    grace_seconds: float,
    tty: bool = False,
    attach_channel: bool = False,
) -> int:
    """Run *command* and return only after its complete owned tree is terminal."""
    _become_subreaper()
    supervisor = capture_process_identity(os.getpid())
    starting = _execution_record(state="starting", supervisor=supervisor, leader=None)
    atomic_write_json(paths.record, starting)
    channel = _connect_attach(ExecutionId(paths.root.name)) if attach_channel else _AttachChannel()
    if channel is None:
        prestart = _cancellation_request(paths) or ("transport_lost", False, signal.SIGTERM)
        return _finish_prestart_cancellation(paths, supervisor, prestart)
    try:
        with reaper_heartbeat(_EXECUTION_HEARTBEAT_SECONDS):
            return _supervise_connected(paths, command, supervisor, channel, grace_seconds, tty)
    finally:
        channel.close()


@contextlib.contextmanager
def _foreground_child(child: subprocess.Popen[Any], *, enabled: bool):
    if not enabled:
        yield
        return
    previous = signal.getsignal(signal.SIGTTOU)
    try:
        signal.signal(signal.SIGTTOU, signal.SIG_IGN)
        try:
            os.tcsetpgrp(0, child.pid)
        except OSError as exc:
            logger.debug("could not foreground child %s: %s", child.pid, exc)
        yield
    finally:
        with contextlib.suppress(OSError):
            os.tcsetpgrp(0, os.getpgrp())
        signal.signal(signal.SIGTTOU, previous)


def _positive_seconds(raw: str) -> float:
    value = as_float(raw)
    if value is None:
        raise argparse.ArgumentTypeError("must be a finite number")
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a finite number greater than zero")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="booley-execution-supervisor")
    commands = parser.add_subparsers(dest="action", required=True)
    run = commands.add_parser("run")
    run.add_argument("--execution-id", required=True)
    run.add_argument("--grace-seconds", type=_positive_seconds, default=2.0)
    run.add_argument("--tty", action="store_true")
    run.add_argument("--attach-channel", action="store_true")
    run.add_argument("command", nargs=argparse.REMAINDER)
    attach = commands.add_parser("attach")
    attach.add_argument("--execution-id", required=True)
    cancel = commands.add_parser("cancel")
    cancel.add_argument("--execution-id", required=True)
    cancel.add_argument("--force", action="store_true")
    cancel.add_argument("--signal", type=int, default=signal.SIGINT)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    execution_id = ExecutionId(args.execution_id)
    if args.action == "attach":
        return run_attach(execution_id)
    paths = execution_paths(execution_id)
    if args.action == "cancel":
        request_cancellation(paths, force=args.force, signum=args.signal)
        return 0
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise SystemExit("run requires a command after --")
    if not child_context_matches(paths, execution_id):
        atomic_write_json(
            paths.record,
            _execution_record(
                state="unrecoverable",
                supervisor=capture_process_identity(os.getpid()),
                leader=None,
                exit_code=125,
                terminal_cause="context_mismatch",
            ),
        )
        return 125
    return supervise(
        paths,
        command,
        grace_seconds=args.grace_seconds,
        tty=args.tty,
        attach_channel=args.attach_channel,
    )


if __name__ == "__main__":
    raise SystemExit(main())
