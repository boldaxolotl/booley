"""Run the pinned T3 Code binary in the Sandbox image and judge what it prints (#4781).

CI runs this as the Sandbox user with no network inside ``bwave-smoke``. It starts
``t3 serve`` on loopback with the installed managed policy, then fails when the
policy is rejected, the server does not become ready, ``t3 policy show`` does not
report Booley's policy as in effect, ``t3 auth pairing create`` stops returning a
link under the base URL that ``booley session up`` will print, or an authenticated
WebSocket ``projects.searchEntries`` request (exercising ``fff-bin-linux-x64-gnu``)
fails to return the canary file. The file named by ``--policy`` holds the expected
values: ``organization``, ``limits`` and optional ``settings``, each a
``{"value", "locked"}`` entry as T3 Code's policy file writes it.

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
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

_INSTALLED_POLICY = "/etc/t3code/policy.json"
_PAIRING_BASE_URL = "http://127.0.0.1:3780"
_READY = "T3 Code server is ready."
_UNREGISTERED = "No T3 Code server is running from this T3 home."
_COMMAND_TIMEOUT_S = 60
_CANARY_PATH = "rtl/booley_fff_canary.sv"
_CANARY_QUERY = "booley_fff_canary"
_LISTENING = re.compile(r"Listening on http://127\.0\.0\.1:(?P<port>\d+)")
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_WS_HEADER_BYTES = 16384
_MAX_WS_FRAME_BYTES = 1024 * 1024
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


def _fail_if_exited(server: subprocess.Popen[bytes], log: Path) -> None:
    status = server.poll()
    if status is not None:
        fail(
            f"T3 Code exited during the checks (exit status {status})",
            log.read_text(encoding="utf-8", errors="replace"),
        )


def wait_until_ready(
    server: subprocess.Popen[bytes],
    root: Path,
    log: Path,
    timeout_s: float,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return what ``t3 policy show`` reports once *server* answers T3 Code's own commands.

    T3 Code logs that it is ready shortly before it writes the record by which its commands
    find it, so in between they do not see it (#8640). Both steps share *timeout_s*. With *policy*, a
    report that differs from it fails at once.
    """
    deadline = time.monotonic() + timeout_s
    _wait_for_ready_line(server, log, deadline)
    while True:
        shown = _policy_show(root)
        _fail_if_exited(server, log)
        problems = _policy_problems(shown, policy) if policy is not None else []
        registered = not shown["status"].startswith(_UNREGISTERED)
        if problems or registered or time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    if not _LOADED.fullmatch(shown["status"]):
        problems.append(f"the running server does not use the installed policy: {shown['status']}")
    if problems:
        fail("t3 policy show does not report Booley's policy in effect", "\n".join(problems))
    return shown


def _wait_for_ready_line(server: subprocess.Popen[bytes], log: Path, deadline: float) -> None:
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


def _policy_show(root: Path) -> dict[str, Any]:
    result = run_t3("policy", "show", "--base-dir", str(root / "home"))
    if result.returncode:
        fail("t3 policy show failed", command_output(result))
    return _parse_show(result.stdout)


def _policy_problems(shown: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    expected = {
        key: [setting["value"], setting["locked"]]
        for key, setting in policy.get("settings", {}).items()
    }
    problems = _differences("settings", expected, shown["settings"])
    problems += _differences("limits", policy["limits"], shown["limits"])
    if (shown["organization"], shown["path"]) != (policy["organization"], _INSTALLED_POLICY):
        problems.append(f"policy source: {shown['organization']} at {shown['path']}")
    return problems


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


class _FileSearchError(Exception):
    def __init__(self, step: str, detail: str) -> None:
        super().__init__(step)
        self.step = step
        self.detail = detail


def _set_remaining_timeout(sock: socket.socket, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("deadline exceeded")
    sock.settimeout(remaining)


def _ws_ticket(port: int, credential: str, timeout_s: float = _COMMAND_TIMEOUT_S) -> str:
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
        with opener.open(req1, timeout=timeout_s):
            pass
        req2 = urllib.request.Request(
            f"{base}/api/auth/websocket-ticket/rpc",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req2, timeout=timeout_s) as resp:
            payload: Any = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise _FileSearchError("T3 Code file search auth failed", str(exc)) from None
    ticket = payload.get("ticket") if isinstance(payload, dict) else None
    if not isinstance(ticket, str) or not ticket:
        raise _FileSearchError("T3 Code file search auth failed", "missing websocket ticket")
    return ticket


def _ws_read_exact(sock: socket.socket, buf: bytearray, count: int, deadline: float) -> bytes:
    while len(buf) < count:
        _set_remaining_timeout(sock, deadline)
        chunk = sock.recv(4096)
        if not chunk:
            raise _FileSearchError("T3 Code file search WebSocket closed unexpectedly", "")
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


def _ws_recv_frame(
    sock: socket.socket, buf: bytearray, deadline: float
) -> tuple[int, bool, bytes]:
    hdr = _ws_read_exact(sock, buf, 2, deadline)
    fin = bool(hdr[0] & 0x80)
    opcode = hdr[0] & 0x0F
    masked = bool(hdr[1] & 0x80)
    length = hdr[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", _ws_read_exact(sock, buf, 2, deadline))[0]
    elif length == 127:
        length = struct.unpack("!Q", _ws_read_exact(sock, buf, 8, deadline))[0]
    if length > _MAX_WS_FRAME_BYTES:
        raise _FileSearchError("T3 Code file search WebSocket frame too large", str(length))
    mask = _ws_read_exact(sock, buf, 4, deadline) if masked else None
    payload = _ws_read_exact(sock, buf, length, deadline)
    if mask is not None:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, fin, payload


def _ws_handshake(sock: socket.socket, port: int, ticket: str, deadline: float) -> bytearray:
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    expected_accept = base64.b64encode(
        hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
    ).decode("ascii")
    quoted_ticket = urllib.parse.quote(ticket, safe="")
    request = (
        f"GET /ws?orchestrationProtocol=2&wsTicket={quoted_ticket} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    _set_remaining_timeout(sock, deadline)
    sock.sendall(request.encode("ascii"))
    raw = bytearray()
    while b"\r\n\r\n" not in raw:
        _set_remaining_timeout(sock, deadline)
        chunk = sock.recv(4096)
        if not chunk:
            raise _FileSearchError("T3 Code file search WebSocket handshake closed", "")
        raw.extend(chunk)
        if len(raw) > _MAX_WS_HEADER_BYTES and b"\r\n\r\n" not in raw:
            raise _FileSearchError("T3 Code file search WebSocket handshake headers too large", "")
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
        raise _FileSearchError("T3 Code file search WebSocket handshake rejected", status_line)
    return bytearray(raw[sep + 4 :])


def _ws_close_detail(payload: bytes) -> str:
    if len(payload) < 2:
        return ""
    code = struct.unpack("!H", payload[:2])[0]
    reason = payload[2:].decode("utf-8", errors="replace")
    return f"close {code}: {reason}" if reason else f"close {code}"


def _ws_await_reply(sock: socket.socket, buf: bytearray, deadline: float) -> dict[str, Any]:
    chunks: list[bytes] = []
    in_text = False
    while time.monotonic() < deadline:
        opcode, fin, payload = _ws_recv_frame(sock, buf, deadline)
        if opcode == 0x9:
            _set_remaining_timeout(sock, deadline)
            _ws_send_frame(sock, 0xA, payload)
            continue
        if opcode == 0x8:
            raise _FileSearchError(
                "T3 Code file search WebSocket closed before reply", _ws_close_detail(payload)
            )
        if opcode == 0x1:
            chunks = [payload]
            in_text = not fin
        elif opcode == 0x0 and in_text:
            chunks.append(payload)
            in_text = not fin
        elif opcode < 0x8:
            chunks.clear()
            in_text = False
            continue
        else:
            continue
        if fin:
            msg: Any = json.loads(b"".join(chunks).decode("utf-8"))
            chunks.clear()
            if isinstance(msg, dict) and msg.get("_tag") == "Exit" and msg.get("requestId") == "1":
                return msg
    raise TimeoutError("deadline exceeded")


def _ws_search_entries(
    port: int, ticket: str, project: Path, query: str, timeout_s: float = _COMMAND_TIMEOUT_S
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    request_msg = json.dumps(
        {
            "_tag": "Request",
            "id": "1",
            "tag": "projects.searchEntries",
            "payload": {"cwd": str(project), "query": query, "limit": 10},
            "headers": [],
        }
    ).encode("utf-8")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout_s) as sock:
            buf = _ws_handshake(sock, port, ticket, deadline)
            _set_remaining_timeout(sock, deadline)
            _ws_send_frame(sock, 0x1, request_msg)
            return _ws_await_reply(sock, buf, deadline)
    except TimeoutError:
        raise _FileSearchError("T3 Code file search timed out waiting for reply", "") from None
    except (OSError, ValueError) as exc:
        raise _FileSearchError("T3 Code file search WebSocket error", str(exc)) from None


def _file_search_detail(detail: str, server: subprocess.Popen[bytes], log: Path) -> str:
    parts = [detail] if detail else []
    status = server.poll()
    if status is not None:
        parts.append(f"T3 Code exited (exit status {status})")
    log_text = log.read_text(encoding="utf-8", errors="replace").strip()
    if log_text:
        parts.append(log_text)
    return "\n".join(parts)


def _check_file_search(
    project: Path,
    port: int,
    credential: str,
    server: subprocess.Popen[bytes],
    log: Path,
    timeout_s: float = _COMMAND_TIMEOUT_S,
) -> dict[str, Any]:
    try:
        ticket = _ws_ticket(port, credential, timeout_s=timeout_s)
        reply = _ws_search_entries(port, ticket, project, _CANARY_QUERY, timeout_s=timeout_s)
    except _FileSearchError as exc:
        fail(exc.step, _file_search_detail(exc.detail, server, log))
    exit_obj: Any = reply.get("exit")
    if not isinstance(exit_obj, dict) or exit_obj.get("_tag") != "Success":
        fail(
            "T3 Code file search failed",
            _file_search_detail(json.dumps(reply, sort_keys=True), server, log),
        )
    value: Any = exit_obj.get("value")
    raw_entries: Any = value.get("entries") if isinstance(value, dict) else None
    if not isinstance(raw_entries, list):
        fail(
            "T3 Code file search returned invalid entries",
            _file_search_detail(json.dumps(reply, sort_keys=True), server, log),
        )
    paths = sorted(
        entry["path"]
        for entry in raw_entries
        if isinstance(entry, dict) and isinstance(entry.get("path"), str)
    )
    if _CANARY_PATH not in paths:
        fail(
            f"T3 Code file search did not find {_CANARY_PATH}",
            _file_search_detail(json.dumps(paths), server, log),
        )
    return {"query": _CANARY_QUERY, "entries": paths}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    default_policy = Path(__file__).parents[2] / "src/booley/data/docker/t3code-policy.json"
    parser.add_argument("--policy", type=Path, default=default_policy)
    parser.add_argument("--ready-timeout", type=float, default=120)
    parser.add_argument("--search-timeout", type=float, default=_COMMAND_TIMEOUT_S)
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
            shown = wait_until_ready(server, root, log, args.ready_timeout, policy)
            pairing, credential = _check_pairing(root)
            _fail_if_exited(server, log)
            file_search = _check_file_search(
                root / "project",
                _listening_port(log),
                credential,
                server,
                log,
                timeout_s=args.search_timeout,
            )
            _fail_if_exited(server, log)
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
