"""Run the pinned T3 Code binary in the Sandbox image and judge what it prints (#4781).

CI runs this as the Sandbox user with no network inside ``bwave-smoke``. It starts
``t3 serve`` on loopback with the installed managed policy, then fails when the
policy is rejected, the server does not become ready, ``t3 policy show`` does not
report Booley's policy as in effect, or ``t3 auth pairing create`` stops returning a
link under the base URL that ``booley session up`` will print. The file named by
``--policy`` holds the expected values: ``organization``, ``limits`` and optional
``settings``, each a ``{"value", "locked"}`` entry as T3 Code's policy file writes it.

``verify_t3code_agent_tools.py`` reuses its helpers for the check of the tools T3 Code offers
Claude and Codex. Standard library only: the image's Python runs it without Booley installed.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.cookiejar
import json
import os
import pwd
import re
import signal
import socket
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

_INSTALLED_POLICY = "/etc/t3code/policy.json"
_PAIRING_BASE_URL = "http://127.0.0.1:3780"
_READY = "T3 Code server is ready."
_COMMAND_TIMEOUT_S = 60
_CANARY_PATH = "rtl/booley_fff_canary.sv"
_CANARY_QUERY = "booley_fff_canary"
_LISTENING = re.compile(r"Listening on http://127\.0\.0\.1:(?P<port>\d+)")
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_HEADER = re.compile(r"Managed by (?P<organization>.+) \((?P<path>.+), fingerprint \w+\)\.")
_SETTING = re.compile(r"\s+(?P<key>\w+) = (?P<value>.+?)(?P<locked> \(locked\))?")
_LOADED = re.compile(r"The running server \(.*\) loaded this policy\.")


def fail(step: str, output: str) -> NoReturn:
    raise SystemExit(f"{step}\n{output}")


def run_t3(*args: str, timeout_s: float = _COMMAND_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["t3", *args], capture_output=True, text=True, timeout=timeout_s, check=False
    )


def command_output(result: subprocess.CompletedProcess[str]) -> str:
    return f"exit status {result.returncode}\n{result.stdout}{result.stderr}"


def start_server(root: Path, log: Path) -> subprocess.Popen[bytes]:
    command = ["t3", "serve", "--host", "127.0.0.1", "--port", "3773"]
    with log.open("wb") as sink:
        return subprocess.Popen(
            [*command, "--base-dir", str(root / "home"), "--no-browser", str(root / "project")],
            stdout=sink,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def wait_until_ready(server: subprocess.Popen[bytes], log: Path, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline and server.poll() is None:
        if _READY in log.read_text(encoding="utf-8", errors="replace"):
            return
        time.sleep(0.2)
    status = server.poll()
    fail(
        f"T3 Code did not become ready (exit status {status})",
        log.read_text(encoding="utf-8", errors="replace"),
    )


def stop_server(server: subprocess.Popen[bytes]) -> None:
    if server.poll() is None:
        os.killpg(server.pid, signal.SIGTERM)
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(server.pid, signal.SIGKILL)
            server.wait()


def _parse_show(text: str) -> dict[str, Any]:
    lines = text.strip().splitlines()
    header = _HEADER.fullmatch(lines[0]) if lines else None
    limits_text = text.partition("Limits:\n")[2]
    if header is None or not limits_text:
        fail("t3 policy show output is not in the form Booley reads", text)
    settings_block = text.partition("Settings:\n")[2].partition("\n\n")[0]
    settings = {
        found["key"]: [json.loads(found["value"]), bool(found["locked"])]
        for found in map(_SETTING.fullmatch, settings_block.splitlines())
        if found
    }
    limits, _end = json.JSONDecoder().raw_decode(limits_text)
    return {
        "organization": header["organization"],
        "path": header["path"],
        "settings": settings,
        "limits": limits,
        "status": lines[-1],
    }


def _json(value: object) -> str:
    """Return *value* as JSON, so ``False`` and ``0`` differ as they do on the wire."""
    return json.dumps(value, sort_keys=True)


def _differences(prefix: str, expected: dict[str, Any], shown: dict[str, Any]) -> list[str]:
    absent = "<absent>"
    return [
        f"{prefix}.{key}: expected {expected.get(key, absent)!r}, shown {shown.get(key, absent)!r}"
        for key in sorted(expected.keys() | shown.keys())
        if (key in expected) != (key in shown) or _json(expected[key]) != _json(shown[key])
    ]


def _check_policy_show(root: Path, policy: dict[str, Any]) -> dict[str, Any]:
    result = run_t3("policy", "show", "--base-dir", str(root / "home"))
    if result.returncode:
        fail("t3 policy show failed", command_output(result))
    shown = _parse_show(result.stdout)
    expected = {
        key: [setting["value"], setting["locked"]]
        for key, setting in policy.get("settings", {}).items()
    }
    problems = _differences("settings", expected, shown["settings"])
    problems += _differences("limits", policy["limits"], shown["limits"])
    if (shown["organization"], shown["path"]) != (policy["organization"], _INSTALLED_POLICY):
        problems.append(f"policy source: {shown['organization']} at {shown['path']}")
    if not _LOADED.fullmatch(shown["status"]):
        problems.append(f"the running server does not use the installed policy: {shown['status']}")
    if problems:
        fail("t3 policy show does not report Booley's policy in effect", "\n".join(problems))
    return shown


def _expires_in_future(value: object) -> bool:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")) > datetime.now(UTC)
    except (TypeError, ValueError):
        return False


def _check_pairing(root: Path) -> tuple[dict[str, Any], str]:
    result = run_t3(
        *["auth", "pairing", "create", "--base-dir", str(root / "home"), "--ttl", "5m"],
        *["--base-url", _PAIRING_BASE_URL, "--json"],
    )
    if result.returncode:
        fail("t3 auth pairing create failed", command_output(result))
    try:
        pairing = json.loads(result.stdout)
    except ValueError:
        pairing = None
    if not isinstance(pairing, dict):
        fail(
            "t3 auth pairing create did not print a JSON object",
            "(output withheld: it may hold a token)",
        )
    link = re.escape(_PAIRING_BASE_URL) + r"/pair#token=\S+"
    problems: list[str] = []
    if not re.fullmatch(link, str(pairing.get("pairUrl"))):
        problems.append(f"pairUrl is not {_PAIRING_BASE_URL}/pair#token=<token>")
    if not _expires_in_future(pairing.get("expiresAt")):
        problems.append("expiresAt is not a time in the future")
    credential = pairing.get("credential")
    if not isinstance(credential, str) or not credential:
        problems.append("credential is missing or empty")
    if problems:
        fail("t3 auth pairing create is not in the form session up reads", "\n".join(problems))
    assert isinstance(credential, str)
    return {"keys": sorted(pairing), "expiresAt": pairing["expiresAt"]}, credential


def _listening_port(log: Path) -> int:
    text = log.read_text(encoding="utf-8", errors="replace")
    match = _LISTENING.search(text)
    if match is None:
        fail("T3 Code did not log a loopback listening port", text)
    return int(match["port"])


def _ws_ticket(port: int, credential: str) -> str:
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar)
    )
    base = f"http://127.0.0.1:{port}"
    try:
        req1 = urllib.request.Request(
            f"{base}/api/auth/browser-session",
            data=json.dumps({"credential": credential}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req1, timeout=_COMMAND_TIMEOUT_S):
            pass
        req2 = urllib.request.Request(
            f"{base}/api/auth/websocket-ticket/rpc",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req2, timeout=_COMMAND_TIMEOUT_S) as resp:
            payload: Any = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        fail("T3 Code file search auth failed", str(exc))
    ticket = payload.get("ticket") if isinstance(payload, dict) else None
    if not isinstance(ticket, str) or not ticket:
        fail("T3 Code file search auth failed", "missing websocket ticket")
    return ticket


def _ws_read_exact(sock: socket.socket, buf: bytearray, count: int) -> bytes:
    while len(buf) < count:
        chunk = sock.recv(4096)
        if not chunk:
            fail("T3 Code file search WebSocket closed unexpectedly", "")
        buf.extend(chunk)
    out = bytes(buf[:count])
    del buf[:count]
    return out


def _ws_send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    mask = os.urandom(4)
    length = len(payload)
    if length < 126:
        header = struct.pack("!BB", 0x80 | opcode, 0x80 | length)
    elif length < 65536:
        header = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, length)
    else:
        header = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, length)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(header + mask + masked)


def _ws_recv_frame(sock: socket.socket, buf: bytearray) -> tuple[int, bool, bytes]:
    hdr = _ws_read_exact(sock, buf, 2)
    fin = bool(hdr[0] & 0x80)
    opcode = hdr[0] & 0x0F
    masked = bool(hdr[1] & 0x80)
    length = hdr[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", _ws_read_exact(sock, buf, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _ws_read_exact(sock, buf, 8))[0]
    mask = _ws_read_exact(sock, buf, 4) if masked else None
    payload = _ws_read_exact(sock, buf, length)
    if mask is not None:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, fin, payload


def _ws_handshake(sock: socket.socket, port: int, ticket: str) -> bytearray:
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    expected_accept = base64.b64encode(
        hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
    ).decode("ascii")
    request = (
        f"GET /ws?orchestrationProtocol=2&wsTicket={ticket} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(request.encode("ascii"))
    raw = bytearray()
    while b"\r\n\r\n" not in raw:
        chunk = sock.recv(4096)
        if not chunk:
            fail("T3 Code file search WebSocket handshake closed", "")
        raw.extend(chunk)
    sep = raw.index(b"\r\n\r\n")
    head_lines = raw[:sep].decode("utf-8", errors="replace").split("\r\n")
    status_line = head_lines[0] if head_lines else ""
    headers = {
        k.lower(): v.strip()
        for line in head_lines[1:]
        if ":" in line
        for k, v in [line.split(":", 1)]
    }
    if " 101 " not in status_line or headers.get("sec-websocket-accept") != expected_accept:
        fail("T3 Code file search WebSocket handshake rejected", status_line)
    return bytearray(raw[sep + 4 :])


def _ws_search_entries(port: int, ticket: str, project: Path, query: str) -> dict[str, Any]:
    deadline = time.monotonic() + _COMMAND_TIMEOUT_S
    request_msg = json.dumps(
        {
            "_tag": "Request",
            "id": "1",
            "tag": "projects.searchEntries",
            "payload": {"cwd": str(project), "query": query, "limit": 10},
            "headers": [],
        }
    ).encode("utf-8")
    with socket.create_connection(("127.0.0.1", port), timeout=_COMMAND_TIMEOUT_S) as sock:
        buf = _ws_handshake(sock, port, ticket)
        _ws_send_frame(sock, 0x1, request_msg)
        chunks: list[bytes] = []
        while time.monotonic() < deadline:
            sock.settimeout(max(0.1, deadline - time.monotonic()))
            opcode, fin, payload = _ws_recv_frame(sock, buf)
            if opcode == 0x9:
                _ws_send_frame(sock, 0xA, payload)
                continue
            if opcode == 0x8:
                fail("T3 Code file search WebSocket closed before reply", "")
            if opcode in (0x0, 0x1):
                chunks.append(payload)
                if fin:
                    msg: Any = json.loads(b"".join(chunks).decode("utf-8"))
                    chunks.clear()
                    if (
                        isinstance(msg, dict)
                        and msg.get("_tag") == "Exit"
                        and msg.get("requestId") == "1"
                    ):
                        return msg
    fail("T3 Code file search timed out waiting for reply", "")


def _check_file_search(project: Path, port: int, credential: str) -> dict[str, Any]:
    ticket = _ws_ticket(port, credential)
    reply = _ws_search_entries(port, ticket, project, _CANARY_QUERY)
    exit_obj: Any = reply.get("exit")
    if not isinstance(exit_obj, dict) or exit_obj.get("_tag") != "Success":
        fail("T3 Code file search failed", json.dumps(reply, sort_keys=True))
    value: Any = exit_obj.get("value")
    raw_entries: Any = value.get("entries") if isinstance(value, dict) else None
    if not isinstance(raw_entries, list):
        fail("T3 Code file search returned invalid entries", json.dumps(reply, sort_keys=True))
    paths = sorted(
        entry["path"]
        for entry in raw_entries
        if isinstance(entry, dict) and isinstance(entry.get("path"), str)
    )
    if _CANARY_PATH not in paths:
        fail(f"T3 Code file search did not find {_CANARY_PATH}", json.dumps(paths))
    return {"query": _CANARY_QUERY, "entries": paths}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    default_policy = Path(__file__).parents[2] / "src/booley/data/docker/t3code-policy.json"
    parser.add_argument("--policy", type=Path, default=default_policy)
    parser.add_argument("--ready-timeout", type=float, default=120)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    policy = json.loads(args.policy.read_text(encoding="utf-8"))
    check = run_t3("policy", "check", _INSTALLED_POLICY)
    if check.returncode:
        fail("t3 policy check rejected the installed policy", command_output(check))
    with tempfile.TemporaryDirectory(prefix="t3code-") as tmp:
        root = Path(tmp)
        canary = root / "project" / _CANARY_PATH
        canary.parent.mkdir(parents=True, exist_ok=True)
        canary.write_text("module booley_fff_canary; endmodule\n", encoding="utf-8")
        log = root / "serve.log"
        server = start_server(root, log)
        try:
            wait_until_ready(server, log, args.ready_timeout)
            shown = _check_policy_show(root, policy)
            pairing, credential = _check_pairing(root)
            if server.poll() is not None:
                fail(
                    f"T3 Code exited during the checks (exit status {server.poll()})",
                    log.read_text(encoding="utf-8", errors="replace"),
                )
            file_search = _check_file_search(root / "project", _listening_port(log), credential)
            if server.poll() is not None:
                fail(
                    f"T3 Code exited during the checks (exit status {server.poll()})",
                    log.read_text(encoding="utf-8", errors="replace"),
                )
        finally:
            stop_server(server)
    evidence = {
        "user": pwd.getpwuid(os.geteuid()).pw_name,
        "interfaces": [name for _index, name in socket.if_nameindex()],
        "policy_show": shown,
        "pairing": pairing,
        "file_search": file_search,
    }
    text = json.dumps(evidence, indent=2, sort_keys=True)
    print(text)
    if args.evidence:
        args.evidence.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
