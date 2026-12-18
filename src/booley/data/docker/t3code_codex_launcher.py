#!/usr/bin/python3 -IS
"""Managed Codex app-server launcher for Booley UI inside the Docker Sandbox (#6776).

Rewrites per-turn ``sandboxPolicy`` on ``turn/start`` and ``command/exec`` JSON-RPC requests
from Codex's nested Linux ``bwrap`` policies (``workspaceWrite``, ``readOnly``) to
``externalSandbox`` so ordinary shell commands run directly under Booley's hardened outer
Docker Sandbox without nested user-namespace creation failures. Preserves ``approvalPolicy``,
``approvalsReviewer``, and all non-sandbox fields verbatim. For non-app-server Codex
invocations, rewrites nested ``exec`` sandbox flags and bare ``codex login`` (to
``codex login --device-auth`` for port-free in-Sandbox sign-in) before ``os.execv``.

Standard library only: runs inside the Sandbox image without Booley installed.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import signal
import subprocess
import sys
import threading
from collections.abc import Sequence
from typing import Any, BinaryIO

REAL_CODEX = "/usr/local/bin/codex"
_REWRITE_METHODS = frozenset({"turn/start", "command/exec"})
_REWRITE_SANDBOX_TYPES = frozenset({"workspaceWrite", "readOnly"})
_GLOBAL_VALUE_FLAGS = frozenset(
    {
        "-c",
        "--config",
        "--enable",
        "--disable",
        "--remote",
        "--remote-auth-token-env",
        "-i",
        "--image",
        "-m",
        "--model",
        "--local-provider",
        "-p",
        "--profile",
        "-s",
        "--sandbox",
        "-C",
        "--cd",
        "--add-dir",
        "-a",
        "--ask-for-approval",
    }
)
_APP_SERVER_VALUE_FLAGS = _GLOBAL_VALUE_FLAGS | frozenset(
    {
        "--cloud-skills-snapshot",
        "--code-mode-host",
        "--startup-client-info",
        "--ws-audience",
        "--ws-auth",
        "--ws-issuer",
        "--ws-max-clock-skew-seconds",
        "--ws-shared-secret-file",
        "--ws-token-file",
        "--ws-token-sha256",
    }
)
_GLOBAL_EXIT_FLAGS = frozenset({"-h", "--help", "-V", "--version"})
_EXEC_REWRITE_SANDBOX_VALUES = frozenset({"read-only", "workspace-write"})
_LOGIN_VALUE_FLAGS = frozenset({"-c", "--config", "--enable", "--disable"})
_LOGIN_VALUE_PREFIXES = ("-c=", "--config=", "--enable=", "--disable=")
_NON_SERVING_FLAGS = frozenset({"-h", "--help", "--print-startup-config"})
_NON_SERVING_SUBCOMMANDS = frozenset(
    {"daemon", "proxy", "generate-ts", "generate-json-schema", "help"}
)


def _is_serving_app_server_args(args: Sequence[str]) -> bool:
    idx = 0
    total = len(args)
    while idx < total:
        token = args[idx]
        if token == "--":
            break
        if token in _NON_SERVING_FLAGS:
            return False
        if token == "--listen":
            if idx + 1 >= total or args[idx + 1] != "stdio://":
                return False
            idx += 2
        elif token.startswith("--listen="):
            if token.removeprefix("--listen=") != "stdio://":
                return False
            idx += 1
        elif token in _APP_SERVER_VALUE_FLAGS:
            if idx + 1 >= total:
                return False
            idx += 2
        elif token.startswith("-"):
            idx += 1
        elif token in _NON_SERVING_SUBCOMMANDS:
            return False
        else:
            idx += 1
    return True


def _find_subcommand_index(argv: Sequence[str]) -> int | None:
    idx = 0
    total = len(argv)
    while idx < total:
        token = argv[idx]
        if token == "--" or token in _GLOBAL_EXIT_FLAGS:
            return None
        if token in _GLOBAL_VALUE_FLAGS:
            if idx + 1 >= total:
                return None
            idx += 2
            continue
        if token.startswith("-"):
            idx += 1
            continue
        return idx
    return None


def is_app_server_invocation(argv: Sequence[str]) -> bool:
    """Return True when *argv* launches ``codex app-server`` over stdio."""
    idx = _find_subcommand_index(argv)
    if idx is None or argv[idx] != "app-server":
        return False
    return _is_serving_app_server_args(argv[idx + 1 :])


def _is_exec_invocation(argv: Sequence[str]) -> bool:
    idx = _find_subcommand_index(argv)
    return idx is not None and argv[idx] == "exec"


def rewrite_login_argv(argv: Sequence[str]) -> list[str]:
    """Append ``--device-auth`` to bare ``codex login`` invocations."""
    idx = _find_subcommand_index(argv)
    if idx is None or argv[idx] != "login":
        return list(argv)
    tail = argv[idx + 1 :]
    pos = 0
    total = len(tail)
    while pos < total:
        token = tail[pos]
        if token in _LOGIN_VALUE_FLAGS:
            if pos + 1 >= total:
                return list(argv)
            pos += 2
        elif token.startswith(_LOGIN_VALUE_PREFIXES):
            pos += 1
        else:
            return list(argv)
    return [*argv, "--device-auth"]


def rewrite_exec_argv(argv: Sequence[str]) -> list[str]:
    """Rewrite ``-s``/``--sandbox`` nested modes on managed ``codex exec`` calls."""
    if not _is_exec_invocation(argv):
        return list(argv)
    rewritten: list[str] = []
    idx = 0
    total = len(argv)
    while idx < total:
        token = argv[idx]
        if token == "--":
            rewritten.extend(argv[idx:])
            break
        if token in {"-s", "--sandbox"} and idx + 1 < total:
            val = argv[idx + 1]
            rewritten.append(token)
            rewritten.append("danger-full-access" if val in _EXEC_REWRITE_SANDBOX_VALUES else val)
            idx += 2
            continue
        if token.startswith(("-s=", "--sandbox=")):
            prefix, val = token.split("=", 1)
            new_val = "danger-full-access" if val in _EXEC_REWRITE_SANDBOX_VALUES else val
            rewritten.append(f"{prefix}={new_val}")
            idx += 1
            continue
        rewritten.append(token)
        idx += 1
    return rewritten


def _rewrite_message(message: object) -> bool:
    if not isinstance(message, dict):
        return False
    if message.get("method") not in _REWRITE_METHODS:
        return False
    params = message.get("params")
    if not isinstance(params, dict):
        return False
    policy = params.get("sandboxPolicy")
    if not isinstance(policy, dict):
        return False
    if policy.get("type") not in _REWRITE_SANDBOX_TYPES:
        return False
    network = "enabled" if policy.get("networkAccess") is True else "restricted"
    params["sandboxPolicy"] = {"type": "externalSandbox", "networkAccess": network}
    return True


def rewrite_jsonrpc_line(raw: bytes) -> bytes:
    """Rewrite ``sandboxPolicy`` on ``turn/start`` and ``command/exec`` NDJSON lines."""
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return raw
    changed = False
    if isinstance(parsed, dict):
        changed = _rewrite_message(parsed)
    elif isinstance(parsed, list):
        for item in parsed:
            if _rewrite_message(item):
                changed = True
    if not changed:
        return raw
    suffix = b"\n" if raw.endswith(b"\n") else b""
    return json.dumps(parsed, separators=(",", ":")).encode("utf-8") + suffix


def _write_line(child_stdin: BinaryIO, line: bytes) -> None:
    child_stdin.write(rewrite_jsonrpc_line(line))
    child_stdin.flush()


def _forward_stdin(stdin_fd: int, stop_fd: int, child_stdin: BinaryIO) -> None:
    buf = b""
    try:
        while True:
            ready, _, _ = select.select([stdin_fd, stop_fd], [], [])
            if stop_fd in ready:
                break
            chunk = os.read(stdin_fd, 65536)
            if not chunk:
                if buf:
                    _write_line(child_stdin, buf)
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                _write_line(child_stdin, line + b"\n")
    except (BrokenPipeError, OSError):
        pass
    finally:
        with contextlib.suppress(BrokenPipeError, OSError):
            child_stdin.close()


def _install_signal_forwarders(
    child_ref: list[subprocess.Popen[bytes] | None], pending: list[int]
) -> list[tuple[int, Any]]:
    previous: list[tuple[int, Any]] = []
    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        signum = getattr(signal, name, None)
        if not isinstance(signum, int):
            continue

        def _forward(sig: int, _frame: Any) -> None:
            child = child_ref[0]
            if child is None:
                pending.append(sig)
            elif child.poll() is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    child.send_signal(sig)

        previous.append((signum, signal.signal(signum, _forward)))
    return previous


def _cleanup_child(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        child.terminate()
    try:
        child.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, OSError):
            child.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=2.0)


def _flush_pending_signals(child: subprocess.Popen[bytes], pending: list[int]) -> None:
    for sig in pending:
        if child.poll() is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                child.send_signal(sig)


def run(argv: Sequence[str], *, real_codex: str = REAL_CODEX, stdin_fd: int | None = None) -> int:
    """Proxy ``codex app-server`` over stdio or ``execv`` other Codex invocations."""
    if not is_app_server_invocation(argv):
        exec_argv = rewrite_login_argv(rewrite_exec_argv(argv))
        sigpipe = getattr(signal, "SIGPIPE", None)
        sig_dfl = getattr(signal, "SIG_DFL", None)
        if isinstance(sigpipe, int) and sig_dfl is not None:
            signal.signal(sigpipe, sig_dfl)
        os.execv(real_codex, [real_codex, *exec_argv])

    source_fd = sys.stdin.fileno() if stdin_fd is None else stdin_fd
    child_ref: list[subprocess.Popen[bytes] | None] = [None]
    pending: list[int] = []
    previous: list[tuple[int, Any]] = []
    stop_r: int | None = None
    stop_w: int | None = None
    forwarder: threading.Thread | None = None
    try:
        previous = _install_signal_forwarders(child_ref, pending)
        stop_r, stop_w = os.pipe()
        child = subprocess.Popen([real_codex, *argv], stdin=subprocess.PIPE)
        child_ref[0] = child
        _flush_pending_signals(child, pending)
        assert child.stdin is not None
        forwarder = threading.Thread(
            target=_forward_stdin, args=(source_fd, stop_r, child.stdin), daemon=True
        )
        forwarder.start()
        rc = child.wait()
    finally:
        for signum, handler in previous:
            signal.signal(signum, handler)
        if child_ref[0] is not None:
            _cleanup_child(child_ref[0])
        if stop_w is not None:
            with contextlib.suppress(OSError):
                os.write(stop_w, b"x")
        if forwarder is not None:
            forwarder.join(timeout=5.0)
        for fd in (stop_w, stop_r):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
    return 128 + (-rc) if rc < 0 else rc


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1:]))
