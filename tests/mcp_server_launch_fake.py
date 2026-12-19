"""A fake of the command that starts a Sandbox's HTTP MCP server (``python -m booley.mcp.server``).

``McpServerLaunchFake.installed`` reserves a loopback port (bound but not listening, so
a probe is refused), points ``BOOLEY_MCP_HTTP_PORT`` at it, and replaces
``subprocess.Popen`` for that one command. A launch whose ``outcome`` is ``serves``
starts answering on the port, identity route included, as the real server does once it
is ready (``serve(catalog=...)`` also answers the catalog route); ``accepts`` occupies the port with a listener that never replies; ``exits``
returns a process that already exited with 3; ``unlaunchable`` raises ``OSError``.
``occupy`` makes the port a foreign listener instead. Every other ``Popen`` call runs
for real. ``launches`` records each launch's argv and
keyword arguments.
"""

from __future__ import annotations

import json
import socket
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from tests.harness.process_fake import FakeProcess

# The wire contract an identity probe relies on, spelled out so the tests pin it.
_IDENTITY_PATH = "/.well-known/booley/mcp"
_CATALOG_PATH = "/.well-known/booley/mcp/catalog"
_BOOLEY_REPLY = {"server": "booley-mcp", "version": "0"}


class _Responder(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, listener: socket.socket, replies: dict[str, Any], requests: list[str]
    ) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                requests.append(self.path)
                reply = replies.get(self.path, replies.get("*"))
                body = json.dumps(reply).encode()
                self.send_response(200 if reply is not None else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: object) -> None:
                pass

        super().__init__(listener.getsockname(), Handler, bind_and_activate=False)
        self.socket.close()
        self.socket = listener


class McpServerLaunchFake:
    def __init__(self, port: socket.socket) -> None:
        self.outcome = "serves"
        self.launches: list[tuple[list[str], dict[str, Any]]] = []
        self.listening = False
        self.port = port
        self.requests: list[str] = []  # each path a client asked for
        self.responder: _Responder | None = None
        self.thread: threading.Thread | None = None

    def _respond(self, replies: dict[str, Any]) -> None:
        self.port.listen()
        self.listening = True
        self.responder = _Responder(self.port, replies, self.requests)
        self.thread = threading.Thread(target=self.responder.serve_forever, daemon=True)
        self.thread.start()

    def serve(self, catalog: dict[str, Any] | None = None) -> None:
        """Answer on the port, the identity route included, like a running server.

        With *catalog*, the catalog route answers it too; without, that route is a 404.
        """
        replies: dict[str, Any] = {_IDENTITY_PATH: _BOOLEY_REPLY}
        if catalog is not None:
            replies[_CATALOG_PATH] = catalog
        self._respond(replies)

    def occupy(self, kind: str) -> None:
        """Make the port a foreign listener: ``http`` answers every path, ``silent`` never replies."""
        if kind == "http":
            self._respond({"*": {"server": "other"}})
        else:
            self.port.listen()
            self.listening = True

    def popen(self, real: Any, args: Any, **kwargs: Any) -> Any:
        if list(args[1:3]) != ["-m", "booley.mcp.server"]:
            return real(args, **kwargs)
        self.launches.append((list(args), kwargs))
        if self.outcome == "unlaunchable":
            raise OSError("no exec")
        if self.outcome == "exits":
            return FakeProcess(returncode=3)
        if self.outcome == "accepts":
            self.occupy("silent")
        else:
            self.serve()
        return FakeProcess()

    @classmethod
    @contextmanager
    def installed(cls, monkeypatch: pytest.MonkeyPatch) -> Iterator[McpServerLaunchFake]:
        with socket.socket() as port:
            port.bind(("127.0.0.1", 0))
            monkeypatch.setenv("BOOLEY_MCP_HTTP_PORT", str(port.getsockname()[1]))
            fake = cls(port)
            real = subprocess.Popen
            monkeypatch.setattr(
                subprocess, "Popen", lambda args, **kwargs: fake.popen(real, args, **kwargs)
            )
            try:
                yield fake
            finally:
                if fake.responder is not None and fake.thread is not None:
                    fake.responder.shutdown()
                    fake.thread.join()
