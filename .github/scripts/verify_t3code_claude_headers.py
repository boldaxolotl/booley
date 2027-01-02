"""Check that T3 Code's launcher gives Claude the ``PWD`` Booley routes its calls by (#6290).

Booley's Claude MCP entry sends each call's checkout in ``X-Booley-Checkout`` (``${PWD}``) and
its T3 Code thread in ``X-Booley-T3-Thread`` (``${T3CODE_THREAD_ID:-}``). Claude expands both from
its own environment, and T3 Code's launcher ``cd``s into the thread's checkout, which sets
``PWD``. CI runs this as the Sandbox user with no network inside ``bwave-smoke``, so a T3 Code or
Claude Code pin change that breaks either variable fails here and not in a user's session.

It starts ``t3 serve`` with a wrong inherited ``PWD`` and another cwd, writes the entry with
Booley's own registrar against a loopback MCP recorder, and runs one Claude thread twice against a
fake model API:

- as T3 Code launches it: the recorded checkout header must name the thread's checkout and the
  thread header must be a thread id;
- behind a ``claude`` shim that puts the wrong ``PWD`` back first (a launcher that does not set
  it): the recorded checkout header must NOT name the checkout, which shows the check can fail.

The shim is Python and not a shell, because a POSIX shell resets a ``PWD`` that does not name its
cwd and would hide the drift. Unlike the other T3 Code probes this one imports Booley, which the
``booley-test`` image carries.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from fake_model_api import FakeModelApi
from verify_t3code_runtime import (
    command_output,
    fail,
    run_t3,
    start_server,
    stop_server,
    wait_until_ready,
)

from booley.runtime.mcp_config import CHECKOUT_HEADER, HTTP_PORT_ENV, T3_THREAD_HEADER
from booley.runtime.session.incontainer_setup import claude_config_path, upsert_claude

_MODEL = "claude-haiku-5-5"
_THREAD_TIMEOUT_S = 300
_COMMAND_TIMEOUT_S = 60
_PROTOCOL = "2025-06-18"

_SHIM = """#!{python} -I
import os, sys
with open({seen!r}, "a", encoding="utf-8") as seen:
    seen.write(os.environ.get("PWD", "") + "\\n")
if os.path.exists({flag!r}):
    os.environ["PWD"] = {wrong!r}
os.execve({real!r}, [{real!r}, *sys.argv[1:]], os.environ)
"""


def checkout_header_problems(values: list[str | None], checkout: Path) -> list[str]:
    """One problem when Claude sent no request or a checkout header other than *checkout*."""
    wanted = str(checkout.resolve())
    if values and all(value == wanted for value in values):
        return []
    sent = ", ".join(repr(value) for value in values) or "no request"
    return [
        "T3 Code's launcher no longer sets PWD to the thread's working directory: Claude sent "
        f"{CHECKOUT_HEADER} {sent} for a thread in {wanted}. Booley routes Claude calls by "
        "this header, so it would misroute them to the wrong checkout."
    ]


def thread_header_problems(values: list[str | None]) -> list[str]:
    """One problem when Claude sent a thread header that is empty or an unexpanded template."""
    if any(not value or "${" in value for value in values):
        return ["Claude sent no T3 Code thread id: a Claude Job would record no thread"]
    return []


class _Recorder(ThreadingHTTPServer):
    """A loopback MCP server with no tools that records each POST's Booley headers."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _RecorderHandler)
        self.records: list[dict[str, str | None]] = []
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)

    def __enter__(self) -> _Recorder:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.shutdown()
        self.server_close()
        self._thread.join()

    def take(self) -> list[dict[str, str | None]]:
        taken, self.records = self.records, []
        return taken


class _RecorderHandler(BaseHTTPRequestHandler):
    server: _Recorder

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        self.server.records.append(
            {name: self.headers.get(name) for name in (CHECKOUT_HEADER, T3_THREAD_HEADER)}
        )
        results = {
            "initialize": {
                "protocolVersion": body.get("params", {}).get("protocolVersion", _PROTOCOL),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "recorder", "version": "0"},
            },
            "tools/list": {"tools": []},
        }
        if "id" not in body:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        reply = json.dumps(
            {"jsonrpc": "2.0", "id": body["id"], "result": results.get(body.get("method"), {})}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def do_GET(self) -> None:
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, _format: str, *_args: object) -> None:
        pass


def _write_shim(bin_dir: Path, seen: Path, flag: Path, wrong: Path) -> None:
    real = shutil.which("claude")
    if real is None:
        fail("claude is not installed", os.environ.get("PATH", ""))
    shim = bin_dir / "claude"
    shim.write_text(
        _SHIM.format(
            python=sys.executable, real=real, seen=str(seen), flag=str(flag), wrong=str(wrong)
        ),
        encoding="utf-8",
    )
    shim.chmod(0o755)


def _run_thread(root: Path) -> None:
    thread = run_t3(
        *["thread", "start", "--base-dir", str(root / "home"), "--provider", "claudeAgent"],
        *["--model", _MODEL, "--wait", "--json", str(root / "project"), "probe"],
        timeout_s=_THREAD_TIMEOUT_S,
    )
    if thread.returncode:
        fail("t3 thread start failed for claudeAgent", command_output(thread))


def _values(records: list[dict[str, str | None]], header: str) -> list[str | None]:
    return [record[header] for record in records]


def _run_cases(root: Path, recorder: _Recorder, flag: Path) -> dict[str, Any]:
    """Run a thread as T3 Code launches Claude, then behind the shim that drops ``PWD``."""
    cases: dict[str, Any] = {}
    home, project, log = root / "home", root / "project", root / "serve.log"
    server = start_server(root, log)
    try:
        wait_until_ready(server, root, log, 120)
        added = run_t3("project", "add", "--base-dir", str(home), str(project))
        if added.returncode:
            fail("t3 project add failed", command_output(added))
        for case in ("launcher", "no-pwd"):
            if case == "no-pwd":
                flag.write_text("", encoding="utf-8")
            _run_thread(root)
            cases[case] = recorder.take()
    finally:
        stop_server(server)
    return cases


def _judge(
    checkouts: dict[str, list[str | None]], threads: dict[str, list[str | None]], project: Path
) -> list[str]:
    """Problems with the launcher case, and with the control: it must show a drifting PWD."""
    problems = checkout_header_problems(checkouts["launcher"], project)
    problems += thread_header_problems(threads["launcher"])
    control = checkouts["no-pwd"]
    # No request at all would pass for "detected", so the control must have sent one.
    if not control or not checkout_header_problems(control, project):
        problems.append("the guard did not detect a launcher that does not set PWD")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    with (
        tempfile.TemporaryDirectory(prefix="t3code-claude-headers-") as tmp,
        FakeModelApi([]) as api,
        _Recorder() as recorder,
    ):
        root = Path(tmp)
        project, elsewhere, wrong = (root / name for name in ("project", "elsewhere", "wrong"))
        for directory in (project, elsewhere, wrong):
            directory.mkdir()
        subprocess.run(
            ["git", "-C", str(project), "init", "-q"], check=True, timeout=_COMMAND_TIMEOUT_S
        )
        bin_dir, seen, flag = root / "bin", root / "pwd-seen.txt", root / "no-pwd.flag"
        bin_dir.mkdir()
        _write_shim(bin_dir, seen, flag, wrong)
        os.environ.update(
            {
                **api.claude_environment(),
                HTTP_PORT_ENV: str(recorder.server_port),
                "HOME": str(root / "claude-home"),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            }
        )
        upsert_claude(claude_config_path())
        # A launcher that leaves these alone must show: T3 Code runs in another directory
        # with a PWD that names neither it nor the thread's checkout.
        os.chdir(elsewhere)
        os.environ["PWD"] = str(wrong)
        cases = _run_cases(root, recorder, flag)
        seen_pwd = seen.read_text(encoding="utf-8").splitlines() if seen.exists() else []
    checkouts = {case: _values(records, CHECKOUT_HEADER) for case, records in cases.items()}
    threads = {case: _values(records, T3_THREAD_HEADER) for case, records in cases.items()}
    problems = _judge(checkouts, threads, project)
    if problems:
        fail(
            "T3 Code's Claude launcher does not give Booley the headers it routes by",
            "\n".join([*problems, f"pwd seen by the shim: {seen_pwd}"]),
        )
    evidence = {
        "checkout": str(project.resolve()),
        "checkout_headers": checkouts,
        "thread_headers": threads,
        "pwd_seen_by_the_shim": seen_pwd,
    }
    text = json.dumps(evidence, indent=2, sort_keys=True)
    print(text)
    if args.evidence:
        args.evidence.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
