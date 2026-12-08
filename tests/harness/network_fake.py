"""The one fake for the network boundary: name lookups and TCP connects (#5939)."""

from __future__ import annotations

import socket
import threading

import pytest

_REAL_CONNECT = socket.create_connection


class _Accepted:
    """What an accepted connect returns; `close` is all production needs."""

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def close(self):
        return None


class NetworkFake:
    """Answers `socket.getaddrinfo` and `socket.create_connection` from tables.

    `resolve` maps a host to its addresses in order, an exception, or a
    `threading.Event` the lookup waits on. `answers` maps `(address, port)` to
    `"accept"`, an exception, or an Event the connect waits on; an address with
    no answer raises AssertionError, except loopback, which reaches the real
    network unrecorded. `connects` records `(address, port, timeout)` for the
    connects it answered. `returned` is set when a blocked call is released.
    """

    def __init__(self):
        self.resolve = {}
        self.answers = {}
        self.connects = []
        self.lookups = []
        self.returned = threading.Event()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> NetworkFake:
        monkeypatch.setattr(socket, "getaddrinfo", self._getaddrinfo)
        monkeypatch.setattr(socket, "create_connection", self._create_connection)
        return self

    def _wait(self, gate):
        gate.wait()
        self.returned.set()

    def _getaddrinfo(self, host, port, *_args):
        self.lookups.append(host)
        answer = self.resolve.get(host, [host] if host.replace(".", "").isdigit() else None)
        if isinstance(answer, threading.Event):
            self._wait(answer)
            answer = [host]
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port or 0)) for a in answer]

    def _create_connection(self, address, timeout=None, *_args, **_kwargs):
        host, port = address
        answer = self.answers.get((host, port))
        if answer is None and host in ("127.0.0.1", "::1"):
            return _REAL_CONNECT(address, timeout)
        assert answer is not None, f"unexpected connect to {address}"
        if isinstance(answer, threading.Event):
            self._wait(answer)
        else:
            self.connects.append((host, port, timeout))
        if isinstance(answer, BaseException):
            raise answer
        return _Accepted()
