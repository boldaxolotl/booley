"""Tests for the egress proxy: allowlist, credential and tunneling, over real sockets."""

from __future__ import annotations

import asyncio
import base64
import gc
import socket
import warnings

import pytest
from tests.time_budget import hang_guard_s

from booley.docker.egress_proxy import EgressProxy

_CREDENTIAL = base64.b64encode(b"booley:private-token").decode()
_VALID = f"Proxy-Authorization: Basic {_CREDENTIAL}"


@pytest.fixture
def serve():
    """Start loopback proxies through the public API and stop each at teardown."""
    proxies: list[EgressProxy] = []

    def start(**options) -> EgressProxy:
        proxy = EgressProxy(host="127.0.0.1", **options)
        proxy.start()
        proxies.append(proxy)
        return proxy

    yield start
    for proxy in proxies:
        proxy.stop()


@pytest.fixture
def refused_targets(monkeypatch):
    """Stand in for the network: record each target the proxy opens and refuse it."""
    targets: list[tuple[str, int]] = []

    async def refuse(host, port):
        targets.append((host, port))
        raise ConnectionRefusedError

    monkeypatch.setattr(asyncio, "open_connection", refuse)
    return targets


def _connect(proxy: EgressProxy, target: str, headers: tuple[str, ...] = ()) -> bytes:
    """Send one CONNECT request and return the whole response."""
    lines = [f"CONNECT {target}:443 HTTP/1.1", *headers, "", ""]
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=hang_guard_s()) as client:
        client.sendall("\r\n".join(lines).encode())
        with client.makefile("rb") as response:
            return response.read()


@pytest.mark.parametrize(
    "token,url",
    [
        (None, "http://host.docker.internal:{port}"),
        ("private-token", "http://booley:private-token@host.docker.internal:{port}"),
    ],
)
def test_url_names_the_bound_port_and_credential(serve, token, url):
    proxy = serve(auth_token=token)
    assert proxy.port != 0
    assert proxy.url == url.format(port=proxy.port)


@pytest.mark.parametrize(
    "allowlist,target,allowed",
    [
        pytest.param(["example.com"], "sub.example.com", True, id="subdomain"),
        pytest.param(["example.com"], "deep.sub.example.com", True, id="deep-subdomain"),
        pytest.param(["Example.COM"], "EXAMPLE.com", True, id="mixed-case"),
        pytest.param(["example.com"], "example.com.", True, id="host-trailing-dot"),
        pytest.param(["example.com."], "example.com", True, id="entry-trailing-dot"),
        pytest.param(["a.example", "b.example"], "x.b.example", True, id="second-entry"),
        pytest.param(["example.com"], "notexample.com", False, id="suffix-only"),
        pytest.param(["example.com"], "evil.invalid", False, id="unlisted"),
        # Caller entries extend the defaults rather than replacing them.
        pytest.param(["example.com"], "api.anthropic.com", True, id="defaults-extended"),
        pytest.param(None, "api.anthropic.com", True, id="anthropic-inference"),
        pytest.param(None, "api.openai.com", True, id="openai-inference"),
        # Login hosts: without auth.openai.com a Codex sign-in ends in "token_exchange_failed".
        pytest.param(None, "auth.anthropic.com", True, id="anthropic-login"),
        pytest.param(None, "claude.ai", True, id="claude-login"),
        pytest.param(None, "auth.openai.com", True, id="openai-login"),
        pytest.param(None, "sentry.io", True, id="error-reporting"),
    ],
)
def test_allowlist_decides_which_targets_open(serve, refused_targets, allowlist, target, allowed):
    response = _connect(serve(allowlist=allowlist), target)

    # An allowed target is opened (and refused here: 502); a blocked one never is.
    assert response.split(b" ")[1] == (b"502" if allowed else b"403")
    assert refused_targets == ([(target, 443)] if allowed else [])


@pytest.mark.parametrize(
    "token,headers,status",
    [
        pytest.param(None, (), b"403", id="no-token-configured"),
        pytest.param("private-token", (_VALID,), b"403", id="valid"),
        pytest.param("private-token", (), b"407", id="missing"),
        pytest.param("private-token", ("Proxy-Authorization: Basic wrong",), b"407", id="wrong"),
        pytest.param("private-token", (_VALID, _VALID), b"407", id="duplicate"),
    ],
)
def test_proxy_credential_gates_requests_without_disclosure(serve, token, headers, status):
    # The target is not allowed, so an authorized request reaches the allowlist (403).
    proxy = serve(auth_token=token)

    response = _connect(proxy, "unlisted.invalid", headers)

    assert response.split(b" ")[1] == status
    assert b"private-token" not in response
    assert _CREDENTIAL.encode() not in response
    assert proxy.stats.blocked == 1


async def _drain_line(reader: asyncio.StreamReader) -> bytes:
    return await asyncio.wait_for(reader.readline(), timeout=hang_guard_s())


@pytest.mark.asyncio
async def test_idle_request_direction_does_not_kill_response_stream(serve):
    """A CONNECT tunnel must survive a direction that stays idle for a long time.

    Regression for the container hang where Claude Code sat "thinking" forever:
    the client->server (request) direction is silent for the whole model turn
    while the server streams the response back. An idle-read timeout that closed
    the peer used to tear that live stream down mid-response.
    """

    async def upstream_handler(reader, writer):
        # Read the initial request bytes the client sends once, then stream.
        await reader.read(1)
        for i in range(3):
            writer.write(f"chunk{i}\n".encode())
            await writer.drain()
            await asyncio.sleep(0.05)
        writer.close()
        await writer.wait_closed()

    upstream = await asyncio.start_server(upstream_handler, "127.0.0.1", 0)
    upstream_port = upstream.sockets[0].getsockname()[1]
    proxy = serve(allowlist=["127.0.0.1"], auth_token="private-token")

    async with upstream:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
        # Establish the CONNECT tunnel to our fake upstream.
        writer.write(f"CONNECT 127.0.0.1:{upstream_port} HTTP/1.1\r\n{_VALID}\r\n\r\n".encode())
        await writer.drain()

        status = await _drain_line(reader)
        assert b"200" in status, status
        # consume the blank line after the status line
        await _drain_line(reader)

        # Client sends its one request byte, then goes SILENT (the idle
        # request direction). The response must still stream through intact.
        writer.write(b"x")
        await writer.drain()

        received = b""
        while b"chunk2" not in received:
            data = await asyncio.wait_for(reader.read(1024), timeout=hang_guard_s())
            if not data:
                break
            received += data

        assert b"chunk0" in received
        assert b"chunk2" in received  # full stream delivered, not truncated
        assert proxy.stats.allowed == 1
        writer.close()
        await writer.wait_closed()


def test_stop_closes_active_tunnel_without_leaking_sockets():
    """Stopping while a CONNECT tunnel is open must close transports before closing the loop."""
    with socket.socket() as upstream:
        upstream.bind(("127.0.0.1", 0))
        upstream.listen()
        target = f"127.0.0.1:{upstream.getsockname()[1]}"
        proxy = EgressProxy(host="127.0.0.1", allowlist=["127.0.0.1"])
        proxy.start()
        try:
            with socket.create_connection(("127.0.0.1", proxy.port), timeout=hang_guard_s()) as c:
                c.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
                with c.makefile("rb") as response:
                    assert response.readline().split(b" ")[1] == b"200"
                # Stop while both client and upstream sockets are still open.
                proxy.stop()
                assert proxy._thread is not None
                assert not proxy._thread.is_alive()
                # A second stop() on an already-closed loop is a safe no-op.
                proxy.stop()
        finally:
            proxy.stop()

    with warnings.catch_warnings():
        warnings.simplefilter("error", ResourceWarning)
        gc.collect()
