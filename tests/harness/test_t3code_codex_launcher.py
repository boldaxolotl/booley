"""Unit and process tests for the Booley UI Codex app-server launcher (#6776)."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from types import ModuleType

import pytest

from tests.subprocess_budget import run_bounded_child
from tests.time_budget import scaled

DATA = Path(__file__).parents[2] / "src/booley/data/docker"
SCRIPT = DATA / "t3code_codex_launcher.py"


def _load_launcher() -> ModuleType:
    assert SCRIPT.is_file(), f"missing launcher script: {SCRIPT}"
    spec = importlib.util.spec_from_file_location("t3code_codex_launcher", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_is_app_server_invocation() -> None:
    mod = _load_launcher()

    serving = [
        ["app-server"],
        ["-c", "thread_unload_delay_secs=0", "app-server"],
        ["--config", "k=v", "app-server", "--listen", "stdio://"],
        ["app-server", "--listen=stdio://"],
        ["-m", "gpt-6.1-sol", "-p", "prod", "app-server", "-p", "proxy", "--ws-audience", "help"],
        ["app-server", "--ws-auth", "daemon", "--startup-client-info", "help"],
        ["--no-alt-screen", "app-server", "--analytics-default-enabled"],
    ]
    for argv in serving:
        assert mod.is_app_server_invocation(argv) is True, argv

    non_serving = [
        [],
        ["--version"],
        ["-V", "app-server"],
        ["-h"],
        ["--help", "app-server"],
        ["-c"],
        ["exec", "hi"],
        ["login", "--device-auth"],
        ["--", "app-server"],
        ["app-server", "--help"],
        ["app-server", "-h"],
        ["app-server", "--print-startup-config"],
        ["app-server", "--listen"],
        ["app-server", "--listen", "ws://127.0.0.1:8080"],
        ["app-server", "--listen=ws://127.0.0.1:8080"],
        ["app-server", "daemon"],
        ["app-server", "proxy"],
        ["app-server", "generate-ts"],
        ["app-server", "generate-json-schema"],
        ["app-server", "help"],
    ]
    for argv in non_serving:
        assert mod.is_app_server_invocation(argv) is False, argv

    assert mod.rewrite_exec_argv(
        ["exec", "--ephemeral", "--skip-git-repo-check", "-s", "read-only", "hi"]
    ) == ["exec", "--ephemeral", "--skip-git-repo-check", "-s", "danger-full-access", "hi"]
    assert mod.rewrite_exec_argv(
        ["-s", "workspace-write", "exec", "--sandbox=read-only", "--", "-s", "read-only"]
    ) == [
        "-s",
        "danger-full-access",
        "exec",
        "--sandbox=danger-full-access",
        "--",
        "-s",
        "read-only",
    ]
    assert mod.rewrite_exec_argv(["-s", "read-only", "login"]) == ["-s", "read-only", "login"]
    assert mod.rewrite_exec_argv(["--help", "exec", "-s", "read-only"]) == [
        "--help",
        "exec",
        "-s",
        "read-only",
    ]


def test_rewrite_login_argv() -> None:
    mod = _load_launcher()

    rewritten = [
        ["login"],
        ["-c", "model=gpt-6.1-sol", "login"],
        ["--config=k=v", "login"],
        ["-s", "read-only", "login"],
        ["login", "-c", "k=v"],
        ["login", "-cmodel=gpt-6.1-sol"],
        ["login", "--config=k=v", "--enable", "foo", "--disable=bar"],
        ["login", "-c", "status"],
    ]
    for argv in rewritten:
        assert mod.rewrite_login_argv(argv) == [*argv, "--device-auth"], argv

    unchanged = [
        ["login", "--device-auth"],
        ["login", "-c", "k=v", "--device-auth"],
        ["login", "--with-api-key"],
        ["login", "--with-access-token"],
        ["login", "--help"],
        ["login", "-h"],
        ["--help", "login"],
        ["login", "status"],
        ["login", "-c", "k=v", "status"],
        ["login", "help"],
        ["login", "-c"],
        ["login", "--"],
        ["--", "login"],
        ["-c", "login"],
        ["login", "--unknown-flag"],
        [],
        ["--version"],
        ["exec", "hi"],
        ["logout"],
        ["app-server"],
    ]
    for argv in unchanged:
        assert mod.rewrite_login_argv(argv) == argv, argv


def _line(payload: object) -> bytes:
    return (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")


def test_rewrite_jsonrpc_line_rewrites_sandbox_policy_and_preserves_approvals() -> None:
    mod = _load_launcher()

    modes = [
        ("workspaceWrite", False, "on-request", "auto_review", "restricted"),
        ("workspaceWrite", True, "on-request", "user", "enabled"),
        ("readOnly", False, "untrusted", "user", "restricted"),
    ]
    for sandbox_type, net_access, approval_policy, reviewer, expected_net in modes:
        msg = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "turn/start",
            "params": {
                "threadId": "thr_1",
                "approvalPolicy": approval_policy,
                "approvalsReviewer": reviewer,
                "sandboxPolicy": {"type": sandbox_type, "networkAccess": net_access},
            },
        }
        rewritten = json.loads(mod.rewrite_jsonrpc_line(_line(msg)).decode("utf-8"))
        assert rewritten["params"]["sandboxPolicy"] == {
            "type": "externalSandbox",
            "networkAccess": expected_net,
        }
        assert rewritten["params"]["approvalPolicy"] == approval_policy
        assert rewritten["params"]["approvalsReviewer"] == reviewer
        assert rewritten["params"]["threadId"] == "thr_1"

    cmd_exec = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "command/exec",
        "params": {"command": ["git", "status"], "sandboxPolicy": {"type": "readOnly"}},
    }
    rewritten_cmd = json.loads(mod.rewrite_jsonrpc_line(_line(cmd_exec)).decode("utf-8"))
    assert rewritten_cmd["params"]["sandboxPolicy"] == {
        "type": "externalSandbox",
        "networkAccess": "restricted",
    }

    batch = [
        {"jsonrpc": "2.0", "id": 3, "method": "thread/start", "params": {"cwd": "/work"}},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "turn/start",
            "params": {"sandboxPolicy": {"type": "workspaceWrite"}},
        },
    ]
    rewritten_batch = json.loads(mod.rewrite_jsonrpc_line(_line(batch)).decode("utf-8"))
    assert rewritten_batch[0] == batch[0]
    assert rewritten_batch[1]["params"]["sandboxPolicy"] == {
        "type": "externalSandbox",
        "networkAccess": "restricted",
    }

    unchanged_cases = [
        _line(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "turn/start",
                "params": {"sandboxPolicy": {"type": "dangerFullAccess"}},
            }
        ),
        _line(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "turn/start",
                "params": {
                    "sandboxPolicy": {"type": "externalSandbox", "networkAccess": "enabled"}
                },
            }
        ),
        _line({"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": {}}),
        _line({"jsonrpc": "2.0", "id": 8, "method": "turn/start", "params": "invalid"}),
        b"not json\n",
        b"\xff\xfe\n",
        b"123\n",
        b"\n",
    ]
    for raw in unchanged_cases:
        assert mod.rewrite_jsonrpc_line(raw) == raw


def _write_fake_codex(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8", newline="\n")
    path.chmod(0o755)
    return str(path)


def _send_sigterm_when_ready(ready_file: Path, pid: int, stop: threading.Event) -> None:
    deadline = time.monotonic() + scaled(10)
    while not stop.is_set() and not ready_file.exists() and time.monotonic() < deadline:
        stop.wait(0.02)
    if ready_file.exists() and not stop.is_set():
        os.kill(pid, signal.SIGTERM)


def _assert_execv_resets_sigpipe(tmp_path: Path) -> None:
    fake_ver = tmp_path / "fake-ver"
    fake_ver.write_text("#!/bin/sh\nprintf 'args:%s\\n' \"$*\"\n", encoding="utf-8", newline="\n")
    fake_ver.chmod(0o755)
    exec_script = (
        "import importlib.util, os, signal, sys\n"
        "signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
        "spec = importlib.util.spec_from_file_location('launcher', sys.argv[1])\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "if sys.argv[3] == 'broken-pipe':\n"
        "    r, w = os.pipe()\n"
        "    os.close(r)\n"
        "    os.dup2(w, 1)\n"
        "    os.close(w)\n"
        "mod.run(sys.argv[4:], real_codex=sys.argv[2])\n"
    )
    res = run_bounded_child(
        [
            sys.executable,
            "-c",
            exec_script,
            str(SCRIPT),
            str(fake_ver),
            "normal",
            "exec",
            "-s",
            "read-only",
        ]
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "args:exec -s danger-full-access"

    for args, expected in (
        (("login",), "args:login --device-auth"),
        (("login", "status"), "args:login status"),
    ):
        login_res = run_bounded_child(
            [sys.executable, "-c", exec_script, str(SCRIPT), str(fake_ver), "normal", *args]
        )
        assert login_res.returncode == 0, login_res.stderr
        assert login_res.stdout.strip() == expected

    pipe_res = run_bounded_child(
        [sys.executable, "-c", exec_script, str(SCRIPT), str(fake_ver), "broken-pipe", "--version"]
    )
    assert pipe_res.returncode == -int(signal.SIGPIPE), pipe_res.stderr


@pytest.mark.skipif(
    sys.platform == "win32", reason="uses POSIX shebang, select on pipe, and execv"
)
def test_launcher_proxies_app_server_forwards_sigterm_and_execs_other_subcommands(
    tmp_path: Path,
) -> None:
    mod = _load_launcher()

    capture = tmp_path / "captured.jsonl"
    fake_app = _write_fake_codex(
        tmp_path / "fake-app",
        (
            "import sys\n"
            f"with open({str(capture)!r}, 'wb') as out:\n"
            "    out.write(sys.stdin.buffer.readline())\n"
            "    out.write(sys.stdin.buffer.readline())\n"
            "sys.exit(42)\n"
        ),
    )
    r_fd, w_fd = os.pipe()
    try:
        turn_start = _line(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "turn/start",
                "params": {
                    "approvalPolicy": "on-request",
                    "approvalsReviewer": "auto_review",
                    "sandboxPolicy": {"type": "workspaceWrite", "networkAccess": False},
                },
            }
        )
        os.write(w_fd, turn_start + b"raw-non-json\n")
        rc = mod.run(["app-server"], real_codex=fake_app, stdin_fd=r_fd)
    finally:
        os.close(w_fd)
        os.close(r_fd)

    assert rc == 42
    lines = capture.read_bytes().splitlines()
    assert json.loads(lines[0].decode("utf-8"))["params"] == {
        "approvalPolicy": "on-request",
        "approvalsReviewer": "auto_review",
        "sandboxPolicy": {"type": "externalSandbox", "networkAccess": "restricted"},
    }
    assert lines[1] == b"raw-non-json"

    ready_file = tmp_path / "sig-ready"
    got_sig = tmp_path / "got-sigterm"
    fake_sig = _write_fake_codex(
        tmp_path / "fake-sig",
        (
            "import os, pathlib, signal, time\n"
            "def on_term(signum, _frame):\n"
            f"    pathlib.Path({str(got_sig)!r}).write_text('term', encoding='utf-8')\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "signal.signal(signal.SIGTERM, on_term)\n"
            f"pathlib.Path({str(ready_file)!r}).write_text('ready', encoding='utf-8')\n"
            "time.sleep(30)\n"
        ),
    )
    sig_r, sig_w = os.pipe()
    stop_sender = threading.Event()
    sender = threading.Thread(
        target=_send_sigterm_when_ready, args=(ready_file, os.getpid(), stop_sender), daemon=True
    )
    sender.start()
    try:
        sig_rc = mod.run(["app-server"], real_codex=fake_sig, stdin_fd=sig_r)
    finally:
        stop_sender.set()
        sender.join(timeout=scaled(5))
        os.close(sig_w)
        os.close(sig_r)

    assert sig_rc == 128 + int(signal.SIGTERM)
    assert got_sig.read_text(encoding="utf-8") == "term"
    _assert_execv_resets_sigpipe(tmp_path)
