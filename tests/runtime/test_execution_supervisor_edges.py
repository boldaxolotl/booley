"""Edge-case unit tests for Sandbox Attachment execution supervision."""

from __future__ import annotations

import ctypes
import json
import os
import select
import signal
import socket
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

if sys.platform != "linux":
    pytest.skip("Sandbox Attachment execution supervision requires Linux", allow_module_level=True)

from booley.runtime import execution_supervisor as supervisor
from booley.runtime.execution_records import ExecutionId, ExecutionPaths, execution_paths


def _unique_execution_id() -> ExecutionId:
    return ExecutionId(uuid.uuid4().hex)


def _execution_paths(tmp_path: Path) -> ExecutionPaths:
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir(parents=True, exist_ok=True)
    return execution_paths(_unique_execution_id(), booley_dir=booley_dir)


@pytest.fixture
def restore_child_subreaper() -> Iterator[None]:
    """Undo ``supervise`` making this pytest process a child subreaper.

    Left set, orphans of later tests in this worker become unreaped zombies
    that still look alive to ``os.kill(pid, 0)``.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    unused = ctypes.c_ulong(0)
    previous = ctypes.c_int()
    # PR_GET_CHILD_SUBREAPER = 37, PR_SET_CHILD_SUBREAPER = 36.
    assert libc.prctl(37, ctypes.byref(previous), unused, unused, unused) == 0
    yield
    assert libc.prctl(36, ctypes.c_ulong(previous.value), unused, unused, unused) == 0


def test_parse_attach_line_rejects_malformed_lines() -> None:
    assert supervisor._parse_attach_line(b"") is None
    assert supervisor._parse_attach_line(b"noop 2 0") is None
    assert supervisor._parse_attach_line(b"cancel notanint 0") is None
    assert supervisor._parse_attach_line(b"cancel 2 nope") is None
    assert supervisor._parse_attach_line(b"cancel 15 1") == ("cancelled", True, 15)


def test_attach_channel_recv_handles_oserror_and_buffer_cap() -> None:
    class _FailingSocket:
        def recv(self, _size: int) -> bytes:
            raise OSError("boom")

    failing = supervisor._AttachChannel(sock=cast(socket.socket, _FailingSocket()))
    failing._recv_available()
    assert failing.disconnected is True

    class _FloodSocket:
        def __init__(self) -> None:
            self.calls = 0

        def recv(self, size: int) -> bytes:
            self.calls += 1
            return b"x" * size

    flood_sock = _FloodSocket()
    capped = supervisor._AttachChannel(sock=cast(socket.socket, flood_sock))
    capped._recv_available()
    assert capped.disconnected is False
    assert len(capped._buf) >= supervisor._MAX_ATTACH_BUFFER_BYTES
    assert flood_sock.calls >= 1


def test_connect_attach_rejects_missing_server_and_uid_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert supervisor._connect_attach(_unique_execution_id()) is None

    execution_id = _unique_execution_id()
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(supervisor._attach_address(execution_id))
        server.listen(1)
        mismatched_uid = os.getuid() + 1
        monkeypatch.setattr(os, "getuid", lambda: mismatched_uid)
        assert supervisor._connect_attach(execution_id) is None
    finally:
        server.close()


def test_try_accept_peer_handles_accept_and_uid_failures() -> None:
    class _FailingServer:
        def accept(self) -> tuple[socket.socket, Any]:
            raise OSError("accept failed")

    assert supervisor._try_accept_peer(cast(socket.socket, _FailingServer())) is None

    class _FakePeer:
        def __init__(self) -> None:
            self.closed = False

        def getsockopt(self, _level: int, _optname: int, _buflen: int) -> bytes:
            raise OSError("peercred failed")

        def close(self) -> None:
            self.closed = True

    peer = _FakePeer()

    class _AcceptingServer:
        def accept(self) -> tuple[socket.socket, Any]:
            return cast(socket.socket, peer), None

    assert supervisor._try_accept_peer(cast(socket.socket, _AcceptingServer())) is None
    assert peer.closed is True


def test_accept_attach_peer_returns_none_on_stdin_eof_or_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeServer:
        def fileno(self) -> int:
            return 99

    class _ImmediateStdinPoller:
        def register(self, _fd: int, _events: int) -> None:
            pass

        def poll(self) -> list[tuple[int, int]]:
            return [(0, select.POLLIN)]

    monkeypatch.setattr(select, "poll", _ImmediateStdinPoller)
    monkeypatch.setattr(os, "read", lambda _fd, _n: b"")
    peer, buffered = supervisor._accept_attach_peer(cast(socket.socket, _FakeServer()))
    assert peer is None
    assert buffered == bytearray()

    def _raise_read(_fd: int, _n: int) -> bytes:
        raise OSError("read failed")

    monkeypatch.setattr(os, "read", _raise_read)
    peer, buffered = supervisor._accept_attach_peer(cast(socket.socket, _FakeServer()))
    assert peer is None
    assert buffered == bytearray()


def test_relay_attach_flushes_buffered_and_exits_on_eof_or_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[bytes] = []

    class _FakePeer:
        def __init__(self, *, fail_send: bool = False, recv_data: bytes = b"") -> None:
            self._fail_send = fail_send
            self._recv_data = recv_data

        def fileno(self) -> int:
            return 88

        def sendall(self, data: bytes | bytearray) -> None:
            if self._fail_send:
                raise OSError("broken pipe")
            sent.append(bytes(data))

        def recv(self, _size: int) -> bytes:
            return self._recv_data

    class _PeerReadablePoller:
        def register(self, _fd: int, _events: int) -> None:
            pass

        def poll(self) -> list[tuple[int, int]]:
            return [(88, select.POLLIN)]

    monkeypatch.setattr(select, "poll", _PeerReadablePoller)
    supervisor._relay_attach(cast(socket.socket, _FakePeer()), bytearray(b"cancel 2 0\n"))
    assert sent == [b"cancel 2 0\n"]

    class _StdinReadablePoller:
        def register(self, _fd: int, _events: int) -> None:
            pass

        def poll(self) -> list[tuple[int, int]]:
            return [(0, select.POLLIN)]

    monkeypatch.setattr(select, "poll", _StdinReadablePoller)
    monkeypatch.setattr(os, "read", lambda _fd, _n: b"")
    supervisor._relay_attach(cast(socket.socket, _FakePeer()), bytearray())

    supervisor._relay_attach(
        cast(socket.socket, _FakePeer(fail_send=True)), bytearray(b"cancel 2 1\n")
    )


def test_run_attach_requires_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(RuntimeError, match="requires Linux"):
        supervisor.run_attach(_unique_execution_id())


def test_cancellation_request_ignores_unreadable_or_null_json(tmp_path: Path) -> None:
    paths = _execution_paths(tmp_path)
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.cancel.write_text("null", encoding="utf-8")
    assert supervisor._cancellation_request(paths) is None

    paths.cancel.unlink()
    paths.cancel.mkdir()
    assert supervisor._cancellation_request(paths) is None


def test_wait_until_stop_reports_transport_lost_on_signaled_child_and_runtime_signal(
    tmp_path: Path,
) -> None:
    paths = _execution_paths(tmp_path)
    wake_r, wake_w = os.pipe()
    try:
        os.set_blocking(wake_r, False)

        class _SignaledChild:
            pid = 999999
            returncode = -signal.SIGTERM

            def poll(self) -> int:
                return self.returncode

        class _DisconnectedChannel(supervisor._AttachChannel):
            @property
            def poll_fd(self) -> int:
                return wake_r

            def drain(self) -> tuple[tuple[str, bool, int] | None, bool]:
                return None, True

        stop = supervisor._wait_until_stop(
            cast(subprocess.Popen[Any], _SignaledChild()),
            paths,
            _DisconnectedChannel(),
            supervisor._RuntimeSignals(),
            wake_r,
        )
        assert stop == ("transport_lost", False, signal.SIGTERM)

        class _RunningChild:
            pid = 999999
            returncode = None

            def poll(self) -> None:
                return None

        class _ConnectedChannel(supervisor._AttachChannel):
            @property
            def poll_fd(self) -> int:
                return wake_r

            def drain(self) -> tuple[tuple[str, bool, int] | None, bool]:
                return None, False

        pending = supervisor._RuntimeSignals(signum=signal.SIGINT, count=2)
        stop = supervisor._wait_until_stop(
            cast(subprocess.Popen[Any], _RunningChild()),
            paths,
            _ConnectedChannel(),
            pending,
            wake_r,
        )
        assert stop == ("runtime_signal", True, signal.SIGINT)
    finally:
        os.close(wake_r)
        os.close(wake_w)


@pytest.mark.usefixtures("restore_child_subreaper")
def test_supervise_prestart_disconnect_and_missing_attach_socket(tmp_path: Path) -> None:
    paths = _execution_paths(tmp_path)

    class _AlreadyDisconnected(supervisor._AttachChannel):
        def drain(self) -> tuple[tuple[str, bool, int] | None, bool]:
            return None, True

    code = supervisor._supervise_connected(
        paths, [sys.executable, "-c", "pass"], None, _AlreadyDisconnected(), 0.1, False
    )
    assert code == 143
    payload = json.loads(paths.record.read_text(encoding="utf-8"))
    assert payload["terminal_cause"] == "transport_lost"

    code = supervisor.supervise(
        paths, [sys.executable, "-c", "pass"], grace_seconds=0.1, attach_channel=True
    )
    assert code == 143


def test_foreground_child_ignores_tcsetpgrp_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_enotty(_fd: int, _pgrp: int) -> None:
        raise OSError("not a tty")

    monkeypatch.setattr(os, "tcsetpgrp", _raise_enotty)

    class _DummyChild:
        pid = 12345

    with supervisor._foreground_child(cast(subprocess.Popen[Any], _DummyChild()), enabled=True):
        pass
