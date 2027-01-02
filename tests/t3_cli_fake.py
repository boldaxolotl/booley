"""Stand-in ``t3`` commands for tests (POSIX only: each is a shebang script).

``write_t3_cli`` names threads and can be slow. ``watch_title_lookups`` records the
Dashboard's calls of it, or answers them without a process. ``write_t3_server_cli`` prints
the text the pinned T3 Code prints for its server commands (#4781). Tests that run code
against the real command's output share these instead of each writing its own.
"""

from __future__ import annotations

import json
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.time_budget import hang_guard_s

_SCRIPT = """#!{python}
import json, sys, time
thread = sys.argv[3]
time.sleep({stall})
title = {titles!r}.get(thread)
if title is None:
    print("Thread " + thread + " is no longer available.")
    sys.exit(1)
print(json.dumps({{"thread": {{"threadId": thread, "title": title}}}}))
"""


def write_t3_cli(directory: Path, titles: dict[str, str], *, delay_s: float = 0) -> Path:
    """Write the CLI, which answers after *delay_s*, and return it."""
    cli = directory / "t3-fake"
    text = _SCRIPT.format(python=sys.executable, titles=titles, stall=delay_s)
    cli.write_bytes(text.encode("utf-8"))
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    return cli


def watch_title_lookups(
    monkeypatch: pytest.MonkeyPatch,
    *,
    titles: dict[str, str] | None = None,
    cost_s: float = 0,
    rerun_slow: bool = False,
) -> list[str]:
    """Return the threads the Dashboard looks up, on a clock each lookup moves by *cost_s*.

    *titles* answers them without a process. Otherwise the real command runs; with *rerun_slow*,
    one that a loaded host kept from answering in time starts again, on the same timeout.
    """
    from booley.harness.dashboard import thread_titles

    run, now, threads = thread_titles.run_captured_bounded, [0.0], []
    hang_deadline = time.monotonic() + hang_guard_s()

    def look_up(argv: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        threads.append(argv[3])
        now[0] += cost_s
        if titles is not None:
            reply = json.dumps({"thread": {"title": titles[argv[3]]}})
            return subprocess.CompletedProcess(argv, 0, reply, "")
        while True:
            try:
                return run(argv, **options)
            except subprocess.TimeoutExpired:
                if not rerun_slow or time.monotonic() > hang_deadline:
                    raise

    monkeypatch.setattr(thread_titles, "monotonic", lambda: now[0])  # boundary: the clock
    monkeypatch.setattr(thread_titles, "run_captured_bounded", look_up)  # boundary: the t3 CLI
    return threads


# What `t3 policy show` ends with until the server has written its server-runtime.json.
T3_NO_SERVER = (
    "No T3 Code server is running from this T3 home. The installed policy applies when one starts."
)

_SERVER_SCRIPT = """\
import base64, hashlib, json, os, select, socket, struct, sys, time, urllib.parse
from pathlib import Path

here = Path(__file__).parent
cfg = json.loads((here / "t3.json").read_text())
args = sys.argv[1:]
say = lambda text: print(text, flush=True)


def _read_exact(conn, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _handle_ws(conn, target, headers):
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(target).query)
    if (
        cfg["search"] == "ws-rejected"
        or query.get("orchestrationProtocol") != ["2"]
        or query.get("wsTicket") != ["fake-ticket"]
    ):
        conn.sendall(b"HTTP/1.1 403 Forbidden\\r\\nContent-Length: 0\\r\\n\\r\\n")
        return
    key = headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    acc = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()
    conn.sendall(f"HTTP/1.1 101 Switching Protocols\\r\\nUpgrade: websocket\\r\\nConnection: Upgrade\\r\\nSec-WebSocket-Accept: {acc}\\r\\n\\r\\n".encode())
    hdr = _read_exact(conn, 2)
    if hdr is None:
        return
    length = hdr[1] & 0x7F
    if length == 126:
        ext = _read_exact(conn, 2)
        if ext is None:
            return
        length = struct.unpack("!H", ext)[0]
    mask = _read_exact(conn, 4) if (hdr[1] & 0x80) else None
    raw = _read_exact(conn, length)
    if raw is None:
        return
    if mask:
        raw = bytes(b ^ mask[i % 4] for i, b in enumerate(raw))
    req = json.loads(raw.decode("utf-8"))
    mode = cfg["search"]
    if mode == "ws-stall":
        select.select([conn], [], [], cfg["timeout_s"])
        return
    if mode == "ws-close":
        reason = b"Unauthorized"
        conn.sendall(struct.pack("!BBH", 0x88, 2 + len(reason), 4001) + reason)
        return
    if mode == "missing-gnu" or req.get("tag") != "projects.searchEntries":
        exit_val = {"_tag": "Failure", "cause": [{"_tag": "Fail", "error": {"_tag": "ProjectSearchEntriesError", "failure": "search_index_create_failed", "cause": {"name": "Error", "message": "fff native library not found"}}}]}
    else:
        cwd, q = Path(req["payload"]["cwd"]), req["payload"]["query"]
        entries = [] if mode == "empty" else [{"path": p.relative_to(cwd).as_posix(), "kind": "file"} for p in sorted(cwd.rglob("*")) if p.is_file() and q in p.relative_to(cwd).as_posix()]
        exit_val = {"_tag": "Success", "value": {"entries": entries, "truncated": False}}
    data = json.dumps({"_tag": "Exit", "requestId": req["id"], "exit": exit_val}).encode("utf-8")
    frame_hdr = struct.pack("!BB", 0x81, len(data)) if len(data) < 126 else struct.pack("!BBH", 0x81, 126, len(data))
    conn.sendall(frame_hdr + data)


def _handle_conn(conn):
    conn.settimeout(cfg["timeout_s"])
    raw = b""
    while b"\\r\\n\\r\\n" not in raw:
        chunk = conn.recv(4096)
        if not chunk:
            return
        raw += chunk
    head, rest = raw.split(b"\\r\\n\\r\\n", 1)
    lines = head.decode("utf-8").split("\\r\\n")
    method, target = lines[0].split(" ")[:2]
    headers = {k.lower(): v.strip() for line in lines[1:] if ":" in line for k, v in [line.split(":", 1)]}
    while len(rest) < int(headers.get("content-length", "0")):
        chunk = conn.recv(4096)
        if not chunk:
            break
        rest += chunk
    if method == "POST" and target == "/api/auth/browser-session":
        expected = cfg["pairing"].get("credential") if isinstance(cfg["pairing"], dict) else None
        posted = json.loads(rest.decode("utf-8")) if rest else {}
        if cfg["search"] == "auth-rejected" or (expected and posted.get("credential") != expected):
            conn.sendall(b"HTTP/1.1 401 Unauthorized\\r\\nContent-Length: 0\\r\\n\\r\\n")
            return
        conn.sendall(b"HTTP/1.1 200 OK\\r\\nSet-Cookie: t3_session=fake; HttpOnly; Path=/\\r\\nContent-Length: 2\\r\\n\\r\\n{}")
    elif method == "POST" and target == "/api/auth/websocket-ticket/rpc":
        body = b'{"ticket":"fake-ticket"}'
        if "t3_session=fake" not in headers.get("cookie", ""):
            conn.sendall(b"HTTP/1.1 401 Unauthorized\\r\\nContent-Length: 0\\r\\n\\r\\n")
            return
        conn.sendall(f"HTTP/1.1 200 OK\\r\\nContent-Length: {len(body)}\\r\\n\\r\\n".encode() + body)
    elif method == "GET" and target.startswith("/ws"):
        _handle_ws(conn, target, headers)
    else:
        conn.sendall(b"HTTP/1.1 404 Not Found\\r\\nContent-Length: 0\\r\\n\\r\\n")


if args[:2] == ["policy", "check"]:
    if cfg["check_exit"]:
        say("ManagedPolicyFileError: T3 Code cannot use the managed policy at " + args[2])
    sys.exit(cfg["check_exit"])
if args[:1] == ["serve"] and "--help" not in args:
    say("Managed policy applies.")
    if isinstance(cfg["serve_exit"], int):
        say("Listening on http://127.0.0.1:3773")
        sys.exit(cfg["serve_exit"])
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        say(f"Listening on http://127.0.0.1:{srv.getsockname()[1]}")
        (here / "serve.pid").write_text(str(os.getpid()))
        if cfg["serve_exit"] is None:
            say("T3 Code server is ready.\\nstartup token: secret")
        parent = os.getppid()
        while os.getppid() == parent:
            if (here / "die").exists():
                sys.exit(1)
            if select.select([srv], [], [], 0.05)[0]:
                conn, _ = srv.accept()
                with conn:
                    _handle_conn(conn)
asked = here / "policy-shows"
unregistered = (asked.stat().st_size if asked.exists() else 0) < cfg["unregistered"]
if args[:2] == ["policy", "show"]:
    with asked.open("a") as shows:
        shows.write(".")
    if cfg["dies"]:
        (here / "die").write_text("")
        time.sleep(1)
    policy = cfg["show"].rstrip("\\n").rpartition("\\n")[0]
    say(f"{policy}\\n{cfg['no_server']}" if unregistered else cfg["show"])
if args[:2] == ["project", "add"]:
    if unregistered:
        say("ServerAlreadyRunningError: do not change it while a server is running.")
        sys.exit(78)
    (here / "project-added").touch()
if args[:3] == ["auth", "session", "issue"]:
    say("token-for-" + args[args.index("--scope") + 1])
if args[:3] == ["auth", "pairing", "create"]:
    base = args[args.index("--base-url") + 1] if "--base-url" in args else ""
    reply = cfg["pairing"] if isinstance(cfg["pairing"], str) else json.dumps(cfg["pairing"])
    say(reply.replace("{base}", base))
"""


def write_t3_server_cli(
    directory: Path,
    *,
    show: str,
    pairing: dict[str, object] | str,
    check_exit: int = 0,
    serve: str = "ready",
    search: str = "ok",
    unregistered: int = 0,
) -> None:
    """Write an executable ``t3`` into *directory* that answers like T3 Code's server CLI.

    ``policy check`` exits *check_exit*. ``serve`` exits 77 when *serve* is ``"refused"``
    before its ready line, sleeps without one when ``"hang"``, exits once ``policy show``
    ran when ``"dies"``, and otherwise prints its ready line and serves the auth/WebSocket
    file-search endpoints controlled by *search* (``"ok"``, ``"missing-gnu"``, ``"empty"``,
    or ``"ws-rejected"``); it stops when its parent exits and records its PID in
    ``serve.pid`` beside the fake. ``policy show`` prints *show*. ``auth pairing create``
    prints *pairing* (as JSON unless it is a string) with ``{base}`` replaced by the
    ``--base-url`` argument. The first *unregistered* ``policy show`` answers end in T3 Code's
    "no server is running" line instead, and until then ``project add`` exits 78; after that
    it leaves ``project-added`` beside the fake. ``auth session issue`` prints a token that
    names its scope.
    """
    serve_exit = {"ready": None, "refused": 77, "hang": "hang", "dies": None}[serve]
    config = {
        "check_exit": check_exit,
        "serve_exit": serve_exit,
        "dies": serve == "dies",
        "show": show,
        "pairing": pairing,
        "search": search,
        "unregistered": unregistered,
        "no_server": T3_NO_SERVER,
        "timeout_s": hang_guard_s(),
    }
    (directory / "t3.json").write_text(json.dumps(config), encoding="utf-8", newline="\n")
    fake = directory / "t3"
    fake.write_text(f"#!{sys.executable}\n{_SERVER_SCRIPT}", encoding="utf-8", newline="\n")
    fake.chmod(0o755)
