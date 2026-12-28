"""Make an Agent CLI ready for use right after its in-Sandbox sign-in.

T3 Code checks each provider at startup and then every 5 minutes, so a CLI signed in from a
terminal stays unusable in Booley UI until the next check. T3 Code has no command for a check,
only the WebSocket call its own refresh button makes.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import subprocess
import time
import urllib.parse

from booley.core.boundary import require_dict, require_str
from booley.runtime.session import incontainer_setup

_REFRESH_TIMEOUT_SECONDS = 30.0
_ORCHESTRATION_PROTOCOL = 2  # T3 Code answers 426 to a client that names another
_REFRESH_CALL = (
    b'{"_tag":"Request","id":"1","tag":"server.refreshProviders","payload":{},"headers":[]}'
)
_REPLY_LIMIT = 1 << 24  # reply bytes; the reply lists every provider's models and skills


def finish_signin() -> bool:
    """Have T3 Code see the sign-in and apply Claude's credential-gated first-run settings.

    ``False`` when a running T3 Code did not confirm its check. An invalid Claude config or
    settings file raises ``ValueError`` untouched, after the check.
    """
    refreshed = _refresh_t3_providers()
    incontainer_setup.apply_claude_post_signin()
    return refreshed


def _refresh_t3_providers() -> bool:
    """Have T3 Code check its providers again; ``False`` when it runs but did not confirm the check."""
    if incontainer_setup.t3_state() != "running":
        return True
    deadline = time.monotonic() + _REFRESH_TIMEOUT_SECONDS
    try:
        return _request_refresh(_websocket_ticket(_read_token()), deadline)
    except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError):
        return False


def _read_token() -> str:
    """A short-lived T3 Code token that can read, which is all a check needs."""
    cmd = ["t3", "auth", "session", "issue", "--base-dir", incontainer_setup.t3_base_dir()]
    cmd += ["--scope", "orchestration:read", "--ttl", "1m", "--token-only"]
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=_REFRESH_TIMEOUT_SECONDS,
        check=True,
    ).stdout.strip()


def _connection() -> http.client.HTTPConnection:
    return http.client.HTTPConnection(
        "127.0.0.1", incontainer_setup.T3_PORT, timeout=_REFRESH_TIMEOUT_SECONDS
    )


def _websocket_ticket(token: str) -> str:
    connection = _connection()
    try:
        headers = {"Authorization": f"Bearer {token}"}
        connection.request("POST", "/api/auth/websocket-ticket", headers=headers)
        return require_str(require_dict(json.loads(connection.getresponse().read())), "ticket")
    finally:
        connection.close()


def _request_refresh(ticket: str, deadline: float) -> bool:
    """Send the refresh call and wait for its result: closing earlier could cancel the check."""
    query = {"orchestrationProtocol": _ORCHESTRATION_PROTOCOL, "wsTicket": ticket}
    headers = {
        "Connection": "Upgrade",
        "Upgrade": "websocket",
        "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode("ascii"),
    }
    connection = _connection()
    try:
        connection.request("GET", f"/ws?{urllib.parse.urlencode(query)}", headers=headers)
        sock = connection.sock
        if connection.getresponse().status != http.HTTPStatus.SWITCHING_PROTOCOLS:
            return False
        sock.sendall(_text_frame(_REFRESH_CALL))
        reply = bytearray()
        while (left := deadline - time.monotonic()) > 0 and len(reply) < _REPLY_LIMIT:
            sock.settimeout(left)
            chunk = sock.recv(65536)
            if not chunk:
                return False
            reply += chunk
            if b'"_tag":"Exit"' in reply:
                return b'"exit":{"_tag":"Success"' in reply
        return False
    finally:
        connection.close()


def _text_frame(payload: bytes) -> bytes:
    """*payload*, at most 125 bytes, as one WebSocket text frame.

    Clients must mask; a zero mask leaves the bytes as they are.
    """
    return bytes([0x81, 0x80 | len(payload)]) + bytes(4) + payload
