"""Tests for booley.docker.proxy_entry — containerized egress proxy entry point."""

from __future__ import annotations

import json
import logging
import signal
import socket
import sys
import threading
from pathlib import Path

import pytest
from tests.time_budget import hang_guard_s

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "src"))
sys.path.insert(
    0, str(Path(__file__).resolve().parent.parent.parent / "src" / "booley" / "docker")
)


@pytest.mark.parametrize(
    "variable,value,reason",
    [
        ("PROXY_PORT", "notanumber", "must be an integer"),
        ("PROXY_ALLOWLIST", "not json", "not valid JSON"),
        ("PROXY_ALLOWLIST", '{"not": "array"}', "must be a JSON array"),
        # A non-string entry would reach .lower() mid-request.
        ("PROXY_ALLOWLIST", '["ok.com", 123]', "entries must be strings"),
    ],
)
def test_invalid_environment_exits_with_its_reason(monkeypatch, variable, value, reason):
    import proxy_entry

    monkeypatch.setenv("PROXY_PORT", "0")
    monkeypatch.setenv(variable, value)

    with pytest.raises(SystemExit, match=reason):
        proxy_entry.main()


@pytest.mark.parametrize(
    "allowlist,listening,status,counted",
    [
        pytest.param(None, True, b"403", "blocked", id="defaults-only"),
        pytest.param('["127.0.0.1"]', True, b"200", "allowed", id="env-allowlist"),
        pytest.param('["127.0.0.1"]', False, b"502", "errors", id="unreachable-target"),
    ],
)
def test_entry_serves_until_sigterm_and_prints_stats(
    monkeypatch, caplog, capsys, allowlist, listening, status, counted
):
    import proxy_entry

    monkeypatch.setenv("PROXY_PORT", "0")
    monkeypatch.delenv("PROXY_ALLOWLIST", raising=False)
    if allowlist:
        monkeypatch.setenv("PROXY_ALLOWLIST", allowlist)
    handlers = {}
    registered = threading.Event()

    def record(signum, handler):
        handlers[signum] = handler
        if signum == signal.SIGINT:
            registered.set()

    # The process's signal table: main() runs off the main thread, as no signal is sent.
    monkeypatch.setattr(proxy_entry.signal, "signal", record)
    caplog.set_level(logging.INFO, logger="proxy_entry")
    entry = threading.Thread(target=proxy_entry.main, daemon=True)
    with socket.socket() as upstream:
        # A bound socket that does not listen holds its port and refuses connections.
        upstream.bind(("127.0.0.1", 0))
        if listening:
            upstream.listen()
        target = f"127.0.0.1:{upstream.getsockname()[1]}"
        entry.start()
        try:
            assert registered.wait(timeout=hang_guard_s())
            ready = next(r for r in caplog.records if r.msg.startswith("Proxy ready on port"))
            port = ready.args[0]
            assert port != 8080  # PROXY_PORT=0 was honored: no ephemeral range holds 8080
            with socket.create_connection(("127.0.0.1", port), timeout=hang_guard_s()) as client:
                client.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
                with client.makefile("rb") as response:
                    assert response.readline().split(b" ")[1] == status
        finally:
            if signal.SIGTERM in handlers:
                handlers[signal.SIGTERM](signal.SIGTERM, None)
            entry.join(timeout=hang_guard_s())

    assert not entry.is_alive()
    assert json.loads(capsys.readouterr().out) == {
        **{"allowed": 0, "blocked": 0, "errors": 0, counted: 1},
        "blocked_log": [f"CONNECT {target}"] if counted == "blocked" else [],
    }
