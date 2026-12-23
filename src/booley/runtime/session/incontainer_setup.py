"""Mechanisms for registering and starting Booley inside a container.

The MCP server lives inside the Sandbox and serves
the Sandbox over **streamable HTTP on loopback**. This module, run from
the devcontainer ``postCreateCommand``/``postStartCommand`` as ``python -m
booley.harness.incontainer_register``, does two things on every container start:

1. **Ensures the HTTP server is running** (``ensure_http_server``). The hook
   re-runs on resume, so a devcontainer stop→start brings the endpoint back —
   the fix for the "``booley`` missing from ``/mcp`` after resume" failure of
   the old client-spawned stdio child, which no agent app ever re-spawns.
2. **Writes the client registration** — an HTTP URL entry — to the agent
   user's container-side config (NOT a tracked file under ``/work``, which
   would leave an untracked file in the RTL repository). Every allowed Agent CLI
   is registered (``BOOLEY_AGENT_APP``
   and ``BOOLEY_AGENT_CLIS``; see ``booley.config.agent.sandbox_agent_clis``).
3. **Applies the stored Codex API key** from ``booley auth --cli codex`` via
   the read-only sidecar the spec mounts it at (written to Codex's
   ``auth.json``) — the delivery path that works when ``${localEnv:...}``
   cannot see the stored file.
4. **Pins the agent's no-prompt permission mode** because the hardened
   container is the security boundary. These settings live only in the
   per-project container home, never in the host's agent configuration.
5. **Starts T3 Code and registers the Project with it** (``ensure_t3_server``)
   when an Agent CLI is allowed, on the same terms as the MCP server, and the
   web Dashboard that T3 Code's preview panel shows (``ensure_dashboard_server``).
   T3 Code runs on the Project's own spelling of its base directory (``t3_base_dir``);
   before it starts, the image's headless Chrome is linked where T3 Code looks for it.

Idempotent: a live server is left alone; an up-to-date registration is not
rewritten. Stale stdio-form registrations from older Booley versions are
migrated to the URL form.

Doctor's Sandbox-side check (``inspect_http_server``) reads the same port and
server log, and from a running server its catalog route, which Doctor's grader judges.

Note: exact client config locations/schemas vary by app version; the writers
below target the common formats and are intentionally easy to adjust.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import re
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import IO, cast

from booley.audit import resource_policy
from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.config.project_config import configured_project_name
from booley.core import atomic_files, booley_dir_parts
from booley.core.booley_dir import BooleyPaths, create_t3_worktrees_folder
from booley.core.boundary import require_dict, require_int, require_str
from booley.core.directories import make_directories
from booley.core.sandbox_layout import (
    CHROME_VERSION_RECORD,
    DASHBOARD_PORT,
    HEADLESS_CHROME_DIR,
    T3_BASE_DIR,
    T3_BASE_DIR_ENV,
    T3_BROWSER_VERSION_RECORD,
    T3_POLICY_TARGET,
)
from booley.runtime import auth_token, runtime_context
from booley.runtime.mcp_config import (
    CLAUDE_CALLER_HEADERS,
    DEVELOPER_AGENT_ENV,
    GATEWAY_PROVIDER_ID,
    HTTP_CATALOG_PATH,
    HTTP_ENDPOINT_PATH,
    HTTP_IDENTITY_PATH,
    HTTP_IDENTITY_SERVER,
    HTTP_PORT_ENV,
    codex_editor,
    gateway_provider_toml,
    http_port,
)
from booley.runtime.pid import is_pid_alive

MCP_SERVER_NAME = "booley"
_TOOL_TIMEOUT_SEC = 7200

# How this module launches the shared per-container HTTP server.
_SERVER_CMD = [sys.executable, "-m", "booley.mcp.server", "--transport", "http"]
_SERVER_LOG_PATH = "/tmp/booley_mcp_http.log"
_SERVER_START_TIMEOUT_SECONDS = 20.0
_SERVER_LOG_TAIL_LINES = 8

# T3 Code's own default port; the Sandbox's loopback is its own, so nothing collides.
T3_PORT = 3773
_T3_START_TIMEOUT_SECONDS = 30.0
PAIRING_TTL = "5m"
NO_UI_ENV = "BOOLEY_NO_UI"  # "1" in a hook's environment: start no T3 Code or Dashboard
_T3_SERVER_NOT_READY = 78  # `t3 project add` before the server published its runtime record
_T3_SERVER_MIGRATING = "ServerOwnsDatabaseError"  # `t3 serve` still migrates a new database
_T3_RETRY_PAUSE_SECONDS = 0.2
_IDENTITY_TIMEOUT_SECONDS = 1.0  # the whole identity exchange
_IDENTITY_REPLY_LIMIT = 1 << 20  # reply bytes
T3_LOG_CAP_BYTES = 200_000_000  # decimal MB, so the cap also holds read as MiB
_T3_LOG_NAME = re.compile(r"\.(?:log|ndjson)(?:\.\d+)?$")  # T3 Code's logs and rotations
_T3_BROWSER_PLATFORM = "linux64"  # the image ships only linux-x64 T3 Code and Chrome
T3_PORT_TAKEN = "port-taken"
T3_PORT_TAKEN_MESSAGE = (
    f"127.0.0.1:{T3_PORT} in the Sandbox is held by another process; "
    "stop it, then run `booley session up`"
)


_MCP_PORT_TAKEN_FIX = (
    f"stop that process, or set {HTTP_PORT_ENV} to a free port and run "
    "`python -m booley.harness.incontainer_register` again"
)


def _mcp_port_taken(port: int) -> str:
    return f"127.0.0.1:{port} is held by another process, not Booley's MCP server"


def http_url() -> str:
    """The loopback URL agent apps connect to (shared with the server)."""
    return f"http://127.0.0.1:{http_port()}{HTTP_ENDPOINT_PATH}"


def agent_home() -> Path:
    return Path(os.environ.get("HOME", "/home/agent"))


# ---------------------------------------------------------------------------
# HTTP server lifecycle — start it if this container doesn't have one yet
# ---------------------------------------------------------------------------


def _port_is_serving(port: int, *, timeout: float = 0.5) -> bool:
    """True if something accepts TCP connections on loopback *port* (the Dashboard and T3 Code check)."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _loopback_get(port: int, path: str) -> tuple[bool, object | None]:
    """Connect directly to loopback *port* and read a bounded 200 JSON reply."""
    deadline = time.monotonic() + _IDENTITY_TIMEOUT_SECONDS
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=_IDENTITY_TIMEOUT_SECONDS)
    except OSError:
        return False, None
    with sock:
        return True, _loopback_json(sock, port, path, deadline=deadline)


def _http_server_state(port: int) -> str:
    """``"off"`` (nothing accepts), ``"running"`` (Booley's identity answers) or ``"port-taken"``."""
    connected, reply = _loopback_get(port, HTTP_IDENTITY_PATH)
    if not connected:
        return "off"
    if isinstance(reply, dict) and reply.get("server") == HTTP_IDENTITY_SERVER:
        return "running"
    return "port-taken"


def _server_catalog(port: int) -> object | None:
    """The running server's catalog payload from its catalog route, or ``None``."""
    return _loopback_get(port, HTTP_CATALOG_PATH)[1]


@dataclass(frozen=True, slots=True)
class HttpServerInspectionRequest:
    """What Doctor's Sandbox-side check needs: the allowed Agent CLIs, the log and a grader.

    ``grade_catalog`` judges a running server's catalog payload (``None`` when the
    server did not report one); without it the catalog is not read.
    """

    agent_clis: tuple[str, ...]
    log_path: Path = Path(_SERVER_LOG_PATH)
    grade_catalog: Callable[[object], DiagnosticReport] | None = None
    memory_events_path: Path | None = None


def _not_serving_fix(oom_kills: int | None = None) -> str:
    """Name how to get the server started: a hand-written spec must run the registration itself."""
    hand_written = runtime_context.in_hand_written_sandbox()
    if oom_kills is not None and oom_kills > 0:
        noun = "OOM kill" if oom_kills == 1 else "OOM kills"
        prefix = (
            f"the Sandbox cgroup recorded {oom_kills} {noun} "
            "(the MCP server may have been OOM-killed); "
        )
        if hand_written:
            return (
                f"{prefix}raise this Sandbox's memory limit in its devcontainer spec "
                "([sandbox].memory is not applied in a Sandbox Booley did not create) and "
                "rebuild or reopen the Sandbox, or ensure postStartCommand runs "
                "`python -m booley.harness.incontainer_register`"
            )
        return (
            f"{prefix}raise [sandbox].memory and recreate the Sandbox, or run "
            "`booley init --seed` on the host if the start hook is missing"
        )
    if hand_written:
        return (
            "make this Sandbox's devcontainer spec run `python -m booley.harness.incontainer_register` "
            "in postStartCommand, then rebuild or reopen the Sandbox"
        )
    return "run `booley init --seed` on the host, then rebuild or reopen the Sandbox"


def inspect_http_server(request: HttpServerInspectionRequest) -> DiagnosticReport:
    """Report whether Booley's HTTP MCP server answers on this Sandbox's port.

    Proves that Booley's identity route answers on the loopback port the start
    hook probes, not MCP protocol health. A running server's catalog payload is
    then graded by ``request.grade_catalog``; a server that is not serving gets no
    catalog finding. Skips when no Agent CLI is allowed: the start hook then never
    starts the server.
    """
    findings = Findings()
    if not request.agent_clis:
        findings.skip(
            "Sandbox MCP server check skipped - this Sandbox allows no Agent CLI, "
            "so its start hook does not start the server"
        )
        return findings.report()
    port = http_port()
    state = _http_server_state(port)
    if state == "running":
        findings.pass_(
            f"Sandbox MCP server answers on 127.0.0.1:{port}; if your Agent CLI "
            "does not list `booley`, exit the CLI and start it again so it rereads its "
            "MCP configuration"
        )
        if request.grade_catalog is None:
            return findings.report()
        return DiagnosticReport.merge(
            findings.report(), request.grade_catalog(_server_catalog(port))
        )
    if state == "port-taken":
        findings.fail(
            f"Sandbox MCP server cannot serve: {_mcp_port_taken(port)}", _MCP_PORT_TAKEN_FIX
        )
        return findings.report()
    events = resource_policy.cgroup_memory_events(request.memory_events_path)
    findings.fail(
        f"Sandbox MCP server not serving on 127.0.0.1:{port}", _not_serving_fix(events.oom_kill)
    )
    for line in _server_log_tail(request.log_path):
        findings.detail(line, verbose_only=False)
    return findings.report()


def _server_log_tail(path: Path) -> list[str]:
    """The end of the server log, or one line saying why it cannot be shown.

    A tail, not the first error: the log is appended across Sandbox starts.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return [f"server log {path} is absent"]
    except OSError as exc:
        return [f"server log {path} is unreadable: {exc}"]
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    if not lines:
        return [f"server log {path} is empty"]
    tail = lines[-_SERVER_LOG_TAIL_LINES:]
    return [f"last {len(tail)} line(s) of {path}:", *(f"    {line}" for line in tail)]


def ensure_http_server(
    *, timeout_seconds: float = _SERVER_START_TIMEOUT_SECONDS, log_path: str = _SERVER_LOG_PATH
) -> str:
    """Start the Developer Agent's HTTP MCP server unless one is already serving.

    The server is detached (own session, no stdio inheritance) so it outlives
    this registrar and the ``postStartCommand`` shell; it then runs for the
    container's lifetime. Returns ``"running"`` (Booley's server already answers),
    ``"port-taken"`` (another process holds the port: nothing is started),
    ``"started"``, or ``"failed"`` — a failure is reported but never raises, so registration
    still proceeds (the client will surface the connection error).
    """
    port = http_port()
    state = _http_server_state(port)
    if state == "running":
        return "running"
    if state == "port-taken":
        reason = _mcp_port_taken(port)
        print(
            f"booley mcp http server not started: {reason}; {_MCP_PORT_TAKEN_FIX}", file=sys.stderr
        )
        return "port-taken"
    child_env = os.environ.copy()
    child_env[DEVELOPER_AGENT_ENV] = "1"
    for variable in ("BOOLEY_NESTED_AGENT", "BOOLEY_NESTED_MCP_TOOLS", "BOOLEY_MCP_TOOLS"):
        child_env.pop(variable, None)
    try:
        with Path(log_path).open("ab") as log:
            return _start_detached(
                _SERVER_CMD,
                label="booley mcp http server",
                ready=lambda: _http_server_state(port) == "running",
                log_path=log_path,
                stdout=log,
                stderr=log,
                env=child_env,
                timeout_seconds=timeout_seconds,
            )
    except OSError as exc:
        print(f"booley mcp http server spawn failed: {exc}", file=sys.stderr)
        return "failed"


def _sandbox_log_path(paths: BooleyPaths, entry: booley_dir_parts.BooleyDirPath) -> Path:
    """Return a Sandbox server log below ``build/``, which holds its ``.gitignore``.

    As before ``build/`` existed, a selected Booley Directory not created yet is
    created for the log.
    """
    make_directories(paths.checkout_dir)
    return paths.build_path(entry)


def ensure_dashboard_server(project_root: Path) -> str:
    """Start the web Dashboard on loopback unless its port already answers.

    Returns ``"running"`` (the port answers: nothing is started), ``"started"`` or
    ``"failed"``. Never raises, so the rest of the start still runs.
    """
    if _port_is_serving(DASHBOARD_PORT):
        return "running"
    try:
        log_path = _sandbox_log_path(
            BooleyPaths.from_ambient(project_root), booley_dir_parts.DASHBOARD_LOG
        )
        with log_path.open("ab") as log:
            return _start_detached(
                [sys.executable, "-m", "booley.harness.booley", "dashboard"],
                label="Booley Dashboard",
                ready=lambda: _port_is_serving(DASHBOARD_PORT),
                log_path=str(log_path),
                stdout=log,
                stderr=log,
                cwd=project_root,
                timeout_seconds=_SERVER_START_TIMEOUT_SECONDS,
            )
    except Exception as exc:  # noqa: BLE001 - Booley Directory resolution raises several error types
        print(f"Booley Dashboard not started: {exc}", file=sys.stderr)
        return "failed"


def dashboard_state() -> str:
    """``"running"`` when the web Dashboard's loopback port answers, else ``"off"``."""
    return "running" if _port_is_serving(DASHBOARD_PORT) else "off"


def _start_detached(
    cmd: Sequence[str],
    *,
    label: str,
    ready: Callable[[], bool],
    log_path: str,
    stdout: int | IO[bytes],
    stderr: int | IO[bytes],
    timeout_seconds: float,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> str:
    """Spawn *cmd* detached and wait until *ready* holds: ``"started"`` or ``"failed"``.

    The child gets its own session and no stdin, so it outlives this process.
    A spawn failure raises ``OSError`` to the caller, which owns the log file.
    """
    proc = subprocess.Popen(
        cmd,
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if ready():
            return "started"
        if proc.poll() is not None:  # died during startup; see the log
            print(f"{label} exited with {proc.returncode} (see {log_path})", file=sys.stderr)
            return "failed"
        time.sleep(0.2)
    print(f"{label} not ready after {timeout_seconds:.0f}s", file=sys.stderr)
    return "failed"


def t3_base_dir() -> str:
    """The ``--base-dir`` T3 Code takes in this Sandbox.

    An issued spec names the Project's own spelling; a hand-written one keeps the default.
    """
    return os.environ.get(T3_BASE_DIR_ENV, T3_BASE_DIR)


def _link_t3_base_dir(base: str) -> None:
    """Make *base* a link to the T3 state volume's mount, unless it is the mount itself.

    Raises ``OSError`` when *base* holds anything else, so T3 Code keeps no state there.
    """
    if base == T3_BASE_DIR:
        return
    try:
        Path(base).symlink_to(T3_BASE_DIR)
    except FileExistsError:
        if Path(base).readlink() != Path(T3_BASE_DIR):
            raise


def t3_state() -> str:
    """``"running"``, ``"port-taken"`` or ``"off"``: what holds T3 Code's loopback port.

    ``"running"`` means the Project's own T3 Code: its runtime record and the listener's
    environment descriptor agree. T3 Code's files are only read.
    """
    if not _port_is_serving(T3_PORT):
        return "off"
    return "running" if _t3_identity_proven(Path(t3_base_dir())) else T3_PORT_TAKEN


def _t3_identity_proven(base: Path) -> bool:
    userdata = base / "userdata"
    try:
        record = require_dict(json.loads((userdata / "server-runtime.json").read_bytes()))
        pid = require_int(record.get("pid"))
        environment_id = (userdata / "environment-id").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return False
    if record.get("port") != T3_PORT or not is_pid_alive(pid):
        return False
    return _t3_environment_id() == environment_id


def _t3_environment_id() -> str | None:
    """The environment ID the listener on T3 Code's port describes, or ``None``."""
    _, reply = _loopback_get(T3_PORT, "/.well-known/t3/environment")
    try:
        return require_str(require_dict(reply), "environmentId")
    except ValueError:
        return None


def _loopback_json(
    sock: socket.socket, port: int, path: str, *, deadline: float | None = None
) -> object | None:
    """The JSON of a 200 reply to ``GET path`` over *sock*, or ``None``, within one deadline.

    A raw loopback socket never consults the Sandbox's ``HTTP_PROXY``. A reply that
    is slow, too large, malformed or not 200 gives ``None``.
    """
    end = time.monotonic() + _IDENTITY_TIMEOUT_SECONDS if deadline is None else deadline
    request = f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    reply = bytearray()
    try:
        remaining = end - time.monotonic()
        if remaining <= 0:
            return None
        sock.settimeout(remaining)
        sock.sendall(request.encode("ascii"))
        while (left := end - time.monotonic()) > 0:
            sock.settimeout(left)
            chunk = sock.recv(65536)
            if not chunk:
                break
            reply += chunk
            if len(reply) > _IDENTITY_REPLY_LIMIT:
                return None
        else:
            return None
        received = SimpleNamespace(makefile=lambda _mode: io.BytesIO(bytes(reply)))
        response = http.client.HTTPResponse(cast("socket.socket", received))
        response.begin()
        if response.status != 200:
            return None
        return json.loads(response.read())
    except (OSError, http.client.HTTPException, ValueError, OverflowError, RecursionError):
        return None


def create_t3_pairing(base_url: str) -> subprocess.CompletedProcess[str]:
    """Run ``t3 auth pairing create``; a failure to run it is a failed result.

    The result's stdout holds the pairing token, so the caller prints it only to the user.
    """
    base = t3_base_dir()
    cmd = ["t3", "auth", "pairing", "create", "--base-dir", base]
    cmd += ["--ttl", PAIRING_TTL, "--base-url", base_url, "--json"]
    try:
        _link_t3_base_dir(base)  # else `t3` makes a directory there when no start linked it
        return subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_T3_START_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return subprocess.CompletedProcess(cmd, 1, "", "")


def _t3_project_title(project_root: Path) -> str | None:
    """Read ``[project].name`` for *project_root*; never raises."""
    try:
        return configured_project_name(BooleyPaths.from_ambient(project_root).checkout_dir)
    except Exception as exc:  # noqa: BLE001 - Booley Directory resolution raises several error types
        print(f"T3 Code project title not read: {exc}", file=sys.stderr)
        return None


def ensure_t3_server(project_root: Path) -> str:
    """Start T3 Code on loopback unless its port is held, then register the Project with it.

    Returns ``"running"`` (already up and Project registration reconciled),
    ``"port-taken"`` (another process holds the port: nothing is started),
    ``"started"``, ``"unregistered"`` (serving, whether newly started or already
    running, but Project registration did not complete), ``"policy-rejected"``
    (``t3 policy check`` did not accept the policy, so nothing is started), or
    ``"failed"``. Never raises, so the rest of the start still runs. Just before T3
    Code starts, its logs are pruned and the image's headless Chrome is linked
    where it looks for its preview browser.
    """
    state = t3_state()
    if state == "running":
        title = _t3_project_title(project_root)
        return "running" if _register_t3_project(project_root, title) else "unregistered"
    if state == T3_PORT_TAKEN:
        print(f"T3 Code not started: {T3_PORT_TAKEN_MESSAGE}", file=sys.stderr)
        return state
    if not _t3_policy_accepted():
        return "policy-rejected"
    base = t3_base_dir()
    try:
        _link_t3_base_dir(base)
    except OSError as exc:
        print(f"T3 Code not started: cannot link {base} to {T3_BASE_DIR}: {exc}", file=sys.stderr)
        return "failed"
    prune_t3_logs(Path(base))
    link_t3_preview_browser(Path(base))
    return _serve_t3(project_root, base)


def prune_t3_logs(base: Path) -> None:
    """Delete T3 Code's oldest logs until they total at most ``T3_LOG_CAP_BYTES``.

    Call it before ``t3 serve`` starts, while nothing writes them. Only regular
    files under ``userdata/logs`` with a log name count; T3 Code keeps its
    database, WAL files and pairing state under other names. An ``OSError`` is
    reported, not raised.
    """
    logs: list[tuple[int, Path, int]] = []
    try:
        for folder, _, names in os.walk(base / "userdata" / "logs"):
            for name in filter(_T3_LOG_NAME.search, names):
                path = Path(folder, name)
                info = path.lstat()
                if stat.S_ISREG(info.st_mode):
                    logs.append((info.st_mtime_ns, path, info.st_size))
        total = sum(size for _, _, size in logs)
        for _, path, size in sorted(logs):
            if total <= T3_LOG_CAP_BYTES:
                break
            path.unlink()
            total -= size
    except OSError as exc:
        print(f"T3 Code logs not pruned: {exc}", file=sys.stderr)


def preview_browser_mismatch(expected: str, shipped: str) -> str:
    """What Sandbox start and Doctor say when the image's browser is not T3 Code's version."""
    return (
        "T3 Code's preview panel has no browser: T3 Code expects headless Chrome "
        f"{expected}, the Sandbox Image ships {shipped}"
    )


def link_t3_preview_browser(base: Path) -> None:
    """Link the image's headless Chrome where T3 Code looks for its preview browser.

    T3 Code downloads one when it finds none there, which the egress rules block.
    Versions that differ are reported and nothing is linked. An entry already there is
    kept: an earlier start's link, or T3 Code's own download. An ``OSError`` is
    reported, not raised.
    """
    try:
        expected = Path(T3_BROWSER_VERSION_RECORD).read_text(encoding="utf-8").strip()
        shipped = Path(CHROME_VERSION_RECORD).read_text(encoding="utf-8").strip()
        if expected != shipped:
            print(preview_browser_mismatch(expected, shipped), file=sys.stderr)
            return
        link = base / "tools" / "chrome-headless-shell" / _T3_BROWSER_PLATFORM / expected
        if not os.path.lexists(link):
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(HEADLESS_CHROME_DIR, target_is_directory=True)
    except OSError as exc:
        print(f"T3 Code's preview browser not linked: {exc}", file=sys.stderr)


def _serve_t3(project_root: Path, base: str) -> str:
    """Start ``t3 serve`` detached and register the Project; never raises."""
    try:
        paths = BooleyPaths.from_ambient(project_root)
        log_path = _sandbox_log_path(paths, booley_dir_parts.T3_SERVE_LOG)
        # T3 Code's worktree folder ignores itself before T3 Code can write there.
        create_t3_worktrees_folder(paths.common_dir)
        title = configured_project_name(paths.checkout_dir)
        # stdout carries T3 Code's startup pairing token, so it goes to no log.
        with log_path.open("ab") as log:
            started = _start_detached(
                [
                    "t3",
                    "serve",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(T3_PORT),
                    "--base-dir",
                    base,
                    str(project_root),
                ],
                label="T3 Code server",
                ready=lambda: _port_is_serving(T3_PORT),
                log_path=str(log_path),
                stdout=subprocess.DEVNULL,
                stderr=log,
                cwd=project_root,
                timeout_seconds=_T3_START_TIMEOUT_SECONDS,
            )
    except Exception as exc:  # noqa: BLE001 - Booley Directory resolution raises several error types
        print(f"T3 Code not started: {exc}", file=sys.stderr)
        return "failed"
    if started != "started":
        return started
    return "started" if _register_t3_project(project_root, title) else "unregistered"


def _t3_policy_accepted() -> bool:
    """Run ``t3 policy check`` on the mounted policy; report why it did not pass."""
    failure = f"T3 Code not started: `t3 policy check` of {T3_POLICY_TARGET}"
    try:
        result = subprocess.run(
            ["t3", "policy", "check", T3_POLICY_TARGET],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_T3_START_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"{failure} could not run: {type(exc).__name__}", file=sys.stderr)
        return False
    if result.returncode == 0:
        return True
    detail = f"{result.stdout}{result.stderr}".strip()
    print(f"{failure} failed (exit {result.returncode}): {detail}", file=sys.stderr)
    return False


def _register_t3_project(project_root: Path, title: str | None) -> bool:
    """Run ``t3 project add``; already registered counts. Never echoes T3's output.

    *title* (``[project].name``) names the Project; an existing registration is
    renamed to it, and a failed rename still counts as registered.
    """
    titled = ["--title", title] if title else []
    cmd = ["t3", "project", "add", "--base-dir", t3_base_dir(), *titled, str(project_root)]
    deadline = time.monotonic() + _T3_START_TIMEOUT_SECONDS
    while True:
        result = _run_t3_project(cmd, "registration", deadline - time.monotonic())
        if result is None:
            return False
        if result.returncode == 0:
            return True
        if "ProjectAlreadyExistsError" in result.stdout:
            if title:
                _rename_t3_project(project_root, title)
            return True
        # the next attempt must start before the deadline, and its timeout ends there
        if _t3_server_not_ready(result) and time.monotonic() + _T3_RETRY_PAUSE_SECONDS < deadline:
            time.sleep(_T3_RETRY_PAUSE_SECONDS)
            if time.monotonic() < deadline:  # a sleep may wake late
                continue
        print(f"T3 Code project registration failed (exit {result.returncode})", file=sys.stderr)
        return False


def _t3_server_not_ready(result: subprocess.CompletedProcess[str]) -> bool:
    """Whether ``t3 serve`` cannot take the command yet: no runtime record, or still migrating.

    T3 Code names the migration in an error on stdout or stderr.
    """
    output = f"{result.stdout}{result.stderr}"
    return result.returncode == _T3_SERVER_NOT_READY or _T3_SERVER_MIGRATING in output


def _rename_t3_project(project_root: Path, title: str) -> None:
    """Run ``t3 project rename``, which also exits 0 when the title already matches."""
    cmd = ["t3", "project", "rename", "--base-dir", t3_base_dir(), str(project_root), title]
    result = _run_t3_project(cmd, "rename")
    if result is not None and result.returncode != 0:
        print(f"T3 Code project rename failed (exit {result.returncode})", file=sys.stderr)


def _run_t3_project(
    cmd: list[str], action: str, timeout: float = _T3_START_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str] | None:
    """Run a ``t3 project`` command; report one that could not run and return ``None``."""
    try:
        return subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"T3 Code project {action} failed: {type(exc).__name__}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# Claude Code — user-scoped ~/.claude.json mcpServers entry
# ---------------------------------------------------------------------------


def claude_config_path(home: Path | None = None) -> Path:
    return (home or agent_home()) / ".claude.json"


def desired_claude_entry() -> dict:
    # "http" is Claude Code's streamable-HTTP transport type; localhost URLs
    # are supported at user scope. NO_PROXY in the devcontainer spec keeps
    # this off the egress proxy. "timeout" (ms) is the per-server MCP-tool-call
    # cap — without it Claude Code kills a call at 60s (measured on 2.1.205
    # on 2026-07-09), which is what forced 50s poll waits.
    # Belt-and-braces with the image-level MCP_TOOL_TIMEOUT ENV; same 2h as
    # the Codex tool_timeout_sec below. It also raises Claude Code's 300s
    # no-progress idle timeout for HTTP servers. It cannot stop Claude Code
    # from auto-backgrounding a long call (120s by default); the image ENV
    # CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS does that.
    return {
        "type": "http",
        "url": http_url(),
        "timeout": _TOOL_TIMEOUT_SEC * 1000,
        "headers": dict(CLAUDE_CALLER_HEADERS),
    }


def _read_json_object(path: Path, label: str) -> dict:
    """Read a user JSON object; missing or blank is ``{}``, anything invalid is refused.

    Registration writers rewrite these files wholesale, so an unreadable or
    non-object file must stop them before any write: replacing it with ``{}``
    would silently destroy the user's settings.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        raise ValueError(_invalid_json_message(label, path, exc)) from exc
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(_invalid_json_message(label, path, exc)) from exc
    if not isinstance(data, dict):
        raise ValueError(_invalid_json_message(label, path, "top level must be an object"))
    return data


def _invalid_json_message(label: str, path: Path, reason: object) -> str:
    return (
        f"Invalid {label} {path}: {reason}; repair or delete this file, then restart the Sandbox"
    )


def _write_claude_config(path: Path, data: dict) -> None:
    """Publish Claude's ``.claude.json`` atomically, preserving existing permission bits."""
    atomic_files.atomic_write_text(
        path.resolve(), json.dumps(data, indent=2) + "\n", mode=None, keep_mode=True
    )


def _mutate_claude_mcp(config: dict) -> bool:
    """Ensure ``mcpServers.booley`` exists in *config*. Returns True if changed."""
    servers = config.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("mcpServers must be an object")
    desired = desired_claude_entry()
    if servers.get(MCP_SERVER_NAME) == desired:
        return False
    servers[MCP_SERVER_NAME] = desired
    return True


def upsert_claude(path: Path) -> bool:
    """Ensure ``mcpServers.booley`` exists in *path*. Returns True if changed."""
    data = _read_json_object(path, "Claude config")
    try:
        changed = _mutate_claude_mcp(data)
    except ValueError as exc:
        raise ValueError(_invalid_json_message("Claude config", path, exc)) from exc
    if not changed:
        return False
    _write_claude_config(path, data)
    return True


# ---------------------------------------------------------------------------
# Skill deployment — packaged skills into the agent's skills dir
# ---------------------------------------------------------------------------
#
# On the host, ``booley init`` Step 8 symlinks the packaged skills into the
# user's skills dirs. That deployment targets the *host* home and never reaches
# the Sandbox, so an interactive container session would see the MCP tools
# but none of the ``booley-*`` skills. Mirror Step 8 here, container side, so the
# agent discovers the skills on every container start.
#
# Per-app skills dir mirrors the host model (host skill reconciliation):
# Claude Code reads ``~/.claude/skills``; the Codex CLI reads the generic
# cross-agent ``~/.agents/skills``.
_SKILLS_REL = {"claude": Path(".claude") / "skills", "codex": Path(".agents") / "skills"}

# Sidecar where the devcontainer spec binds the user's HOST agent skills
# ([sandbox] mount_host_skills), one read-only child dir per skill. Kept in sync
# with sandbox_spec.HOST_SKILLS_SIDECAR; duplicated here so this in-container
# module has no import dependency on the host-side harness package.
_HOST_SKILLS_SIDECAR = Path(".booley-host-skills")


def skills_target_dir(app: str, home: Path | None = None) -> Path | None:
    """Return the container-side skills dir *app* reads, or ``None`` if unknown."""
    rel = _SKILLS_REL.get(app)
    return None if rel is None else (home or agent_home()) / rel


def _project_features() -> frozenset[str]:
    """The Features the Sandbox's Project enables; none when its configuration is unreadable."""
    from booley.config.feature_flags import enabled_features
    from booley.core.booley_layout import BooleyLayoutError

    try:
        return enabled_features()
    except (BooleyLayoutError, OSError, ValueError):
        return frozenset()


def _unlink_withheld(link: Path) -> None:
    """Remove *link* when it is a symlink; a real directory or file is left alone."""
    with contextlib.suppress(OSError):
        if link.is_symlink():
            link.unlink()


def _link_skills(source: Path, target: Path, withheld: frozenset[str] = frozenset()) -> int:
    """Prune dangling links in *target*, then link each skill dir of *source* not already there.

    The skills dir persists across rebuilds (named volume), so a skill renamed,
    removed, or unmounted leaves a dangling link; pruning it first keeps the
    agent from being offered a skill it can no longer read. An existing entry
    (including a dangling link, guarded by ``is_symlink``) is left alone, so an
    earlier deployment wins a name clash and the routine stays idempotent.
    Individual link failures are skipped so one bad skill can't block the rest.
    A skill in *withheld* is not linked, and a symlink of its name is removed.
    Returns the number of skills newly linked.
    """
    target.mkdir(parents=True, exist_ok=True)

    for child in target.iterdir():
        if child.is_symlink() and not child.exists():
            try:
                child.unlink()
            except OSError:
                continue

    linked = 0
    for skill_dir in sorted(source.iterdir()):
        if not skill_dir.is_dir() or not (skill_dir / "SKILL.md").is_file():
            continue
        link = target / skill_dir.name
        if skill_dir.name in withheld:
            _unlink_withheld(link)
            continue
        if link.exists() or link.is_symlink():
            continue
        try:
            link.symlink_to(skill_dir)
            linked += 1
        except OSError:
            continue
    return linked


def deploy_skills(app: str, home: Path | None = None) -> int:
    """Symlink packaged Booley skills into the dir *app* discovers them from.

    Returns the number of skills newly linked. Existing links are left as-is
    (idempotent); individual failures are skipped so one bad skill can't block
    the rest.
    """
    from booley.runtime.paths import skills_dir

    target = skills_target_dir(app, home)
    if target is None:
        return 0
    src = skills_dir()
    if not src.is_dir():
        return 0
    from booley.runtime.skill_links import withheld_skills

    return _link_skills(src, target, withheld_skills(_project_features()))


def deploy_host_skills(app: str, home: Path | None = None) -> int:
    """Symlink the user's mounted HOST skills into the dir *app* discovers.

    The devcontainer spec binds each host skill read-only under
    ``~/.booley-host-skills/<name>`` (see ``[sandbox] mount_host_skills``); this
    links them into the same skills dir as the built-ins. Runs AFTER
    :func:`deploy_skills`, so a built-in of the same name is already present and
    the existing-entry skip lets it win the name clash. Idempotent, prunes dangling
    links from a removed/renamed host skill, and skips individual failures.
    Returns the number of host skills newly linked.
    """
    target = skills_target_dir(app, home)
    if target is None:
        return 0
    sidecar = (home or agent_home()) / _HOST_SKILLS_SIDECAR
    if not sidecar.is_dir():
        return 0
    return _link_skills(sidecar, target)


# ---------------------------------------------------------------------------
# Codex — ~/.codex/config.toml [mcp_servers.booley] table
# ---------------------------------------------------------------------------


def codex_config_path(home: Path | None = None) -> Path:
    return (home or agent_home()) / ".codex" / "config.toml"


def codex_section() -> str:
    # URL (streamable HTTP) entry; Codex supports these in config.toml with
    # no extra flags. Loopback, so no auth header is needed.
    return (
        f"[mcp_servers.{MCP_SERVER_NAME}]\n"
        f"url = {json.dumps(http_url())}\n"
        f"tool_timeout_sec = {_TOOL_TIMEOUT_SEC}\n"
    )


_INVALID_CODEX = "Invalid Codex config {}: {}; repair this file and retry"


def _validate_codex_shape(parsed):
    for table in ("features", "notice", "mcp_servers"):
        if table in parsed and not isinstance(parsed[table], dict):
            raise ValueError(f"{table} must be a table")
    _require_project_tables(parsed)
    if not isinstance(parsed.get("suppress_unstable_features_warning", True), bool):
        raise ValueError("suppress_unstable_features_warning must be a boolean")


def _parse_codex_config(path: Path, text: str | None = None):
    """The shared document step: parse once, check shape; returns ``(text, document)``."""
    editor = codex_editor()
    if text is None:
        text = _read_codex_config(path)
    try:
        document = editor.parse(text)
        _validate_codex_shape(document.unwrap())
    except (ValueError, editor.exceptions.TOMLKitError) as exc:
        raise ValueError(_INVALID_CODEX.format(path, exc)) from exc
    return text, document


def _require_project_tables(parsed: dict) -> None:
    """Reject ``projects`` shapes Codex cannot use, before any write."""
    projects = parsed.get("projects", {})
    if not isinstance(projects, dict):
        raise ValueError("projects must be a table")
    for key, entry in projects.items():
        if not isinstance(entry, dict):
            raise ValueError(f"projects.{key} must be a table")


def _read_codex_config(path: Path) -> str:
    """Read user TOML without normalizing unrelated line-ending bytes."""
    if not path.exists():
        return ""
    with path.open(encoding="utf-8", newline="") as stream:
        return stream.read()


def _publish_codex_config(path: Path, content: str, *, validated: bool = False) -> None:
    """Publish TOML atomically, preserving existing permission bits.

    Validates *content* first unless the caller already did (``validated``).
    """
    if not validated:
        _parse_codex_config(path, content)
    atomic_files.atomic_write_text(path.resolve(), content, mode=0o600, keep_mode=True)


def _set_codex_root_keys(document, values: dict) -> None:
    """Update root keys in place; insert missing ones first, so a trailing comment that
    introduces the next table stays attached to it."""
    position = 0
    prepend = bool(document.body)  # an empty document has nothing to insert before
    for key, value in values.items():
        if key in document or not prepend:
            document[key] = value
        else:
            document._insert_at(position, key, value)
            position += 1


def _set_codex_table_key(parent, table: str, key: str, value) -> None:
    """Set *key* in *parent*'s *table* in its own form: section, dotted or inline.

    A new key in a section goes first, so it never lands after a comment that
    introduces the next table.
    """
    editor = codex_editor()
    if table not in parent:
        parent[table] = editor.table()
    container = parent[table]
    if isinstance(container, editor.container.OutOfOrderTableProxy) and key not in container:
        # A split table: its one ``[table]`` header section takes a new key, first.
        container = next((s for s in container._tables if not s.is_super_table()), container)
    flat = isinstance(container, (editor.items.InlineTable, editor.container.OutOfOrderTableProxy))
    if key in container or flat or not container.value.body:
        container[key] = value
    else:
        container.value._insert_at(0, editor.key(key), editor.item(value))


def _append_codex_tables(document, text: str) -> None:
    """Append Booley's own *text* tables after every user table and comment."""
    for key, value in codex_editor().parse(text).body:
        if key is not None:
            document.append(key, value)


def _prepare_codex_mcp(document) -> None:
    """Default the warning preference, enable MCP and replace a stale owned server."""
    data = document.unwrap()
    if "suppress_unstable_features_warning" not in data:
        _set_codex_root_keys(document, {"suppress_unstable_features_warning": True})
    if data.get("features", {}).get("mcp_2026_07_28") is not True:
        _set_codex_table_key(document, "features", "mcp_2026_07_28", True)
    if data.get("mcp_servers", {}).get(MCP_SERVER_NAME) == {
        "url": http_url(),
        "tool_timeout_sec": _TOOL_TIMEOUT_SEC,
    }:
        return
    servers = document.get("mcp_servers", {})
    if isinstance(servers, codex_editor().items.InlineTable):
        raise ValueError("an inline mcp_servers table cannot take the Booley server")
    servers.pop(MCP_SERVER_NAME, None)
    _append_codex_tables(document, codex_section())


def _prepare_codex_permissions(document) -> None:
    """Pin the no-prompt permission settings in the document; keep unrelated trivia."""
    desired = {
        "approval_policy": "never",
        "sandbox_mode": "danger-full-access",
        "web_search": "disabled",
    }
    data = document.unwrap()
    _set_codex_root_keys(document, {k: v for k, v in desired.items() if data.get(k) != v})
    if data.get("notice", {}).get("hide_full_access_warning") is not True:
        _set_codex_table_key(document, "notice", "hide_full_access_warning", True)


def _prepare_codex_core(path: Path):
    """Parse Codex config once, apply MCP and permissions in memory, and validate up front."""
    existing, document = _parse_codex_config(path)
    try:
        _prepare_codex_mcp(document)
        after_mcp = document.as_string()
        _prepare_codex_permissions(document)
        after_perm = document.as_string()
    except (ValueError, codex_editor().exceptions.TOMLKitError) as exc:
        raise ValueError(_INVALID_CODEX.format(path, exc)) from exc
    mcp_changed = after_mcp != existing
    perm_changed = after_perm != after_mcp
    if mcp_changed or perm_changed:
        data = _parse_codex_config(path, after_perm)[1].unwrap()
        if mcp_changed:
            entry = data.get("mcp_servers", {}).get(MCP_SERVER_NAME)
            current = (
                entry == {"url": http_url(), "tool_timeout_sec": _TOOL_TIMEOUT_SEC}
                and "suppress_unstable_features_warning" in data
                and data.get("features", {}).get("mcp_2026_07_28") is True
            )
            if not current:
                raise ValueError(f"Codex migration did not produce current settings: {path}")
    return existing, document, mcp_changed, perm_changed


# ---------------------------------------------------------------------------
# Stored Codex API key (`booley auth --cli codex`) — apply the mounted seed
# ---------------------------------------------------------------------------
#
# For Codex under ``api_key`` or ``visitor``, the devcontainer spec bind-mounts
# the API key stored by `booley auth --cli codex` read-only at a home sidecar
# (see sandbox_spec.APP_TOKEN_SEED_TARGET). Applying it container-side on
# every container start lets an updated key propagate on the next start without
# baking the secret into the spec.
#
# Precedence (the export escape hatch): a NON-EMPTY ambient env var wins over
# the mounted seed. Claude Code applies settings.json `env` ON TOP of the
# process env (verified against the 2.1.207 CLI: settings env is
# Object.assign-ed over process.env, and every credential check is a
# truthiness test, so resolving an absent localEnv to "" is treated as
# unset). Writing the ambient value when one is exported therefore keeps
# "explicit export wins" true under either precedence direction.


def claude_settings_path(home: Path | None = None) -> Path:
    return (home or agent_home()) / ".claude" / "settings.json"


def codex_auth_path(home: Path | None = None) -> Path:
    return (home or agent_home()) / ".codex" / "auth.json"


def _write_private_json(path: Path, data: dict) -> None:
    """Publish *data* as JSON atomically with mode 0600 from the first byte."""
    atomic_files.atomic_write_text(path.resolve(), json.dumps(data, indent=2) + "\n", mode=0o600)


def _mutate_claude_credential(data: dict, token: str | None) -> str:
    """Sync ``settings.json`` ``env.CLAUDE_CODE_OAUTH_TOKEN`` with *token*.

    Claude Code applies the settings ``env`` map to every session, which makes
    it the one container-side location that reaches every ``docker exec``
    session. The entry is treated as Booley-managed: when no credential is
    available anymore (``booley auth --clear`` + rebuild), it is REMOVED, else
    the stale token would sit on the persistent ``~/.claude`` state volume
    overriding the freshly seeded subscription credentials forever.
    """
    var = auth_token.CREDENTIALS[auth_token.APP_CLAUDE].env_var
    env_map = data.get("env")
    if token is None:
        if not isinstance(env_map, dict) or var not in env_map:
            return "none"
        del env_map[var]
        if not env_map:
            del data["env"]
        return "cleared"
    if not isinstance(env_map, dict):
        env_map = {}
        data["env"] = env_map
    if env_map.get(var) == token:
        return "current"
    env_map[var] = token
    return "written"


def _mutate_claude_custom_headers(data: dict, headers: str | None) -> bool:
    """Set ``settings.json`` ``env.ANTHROPIC_CUSTOM_HEADERS``, like the credential above.

    Without *headers* the settings are left alone, so a hand-written entry survives.
    """
    if headers is None:
        return False
    env_map = data.get("env")
    if not isinstance(env_map, dict):
        env_map = {}
        data["env"] = env_map
    if env_map.get("ANTHROPIC_CUSTOM_HEADERS") != headers:
        env_map["ANTHROPIC_CUSTOM_HEADERS"] = headers
        return True
    return False


def _apply_codex_credential(token: str | None, home: Path | None = None) -> str:
    """Sync ``~/.codex/auth.json`` with the stored API key *token*.

    Codex's only rotation-free credential is an API key, and ``auth.json`` is
    where Codex reads it. This runs AFTER the postStart creds-seed ``cp`` (the
    hooks share one command chain), so a stored key deliberately wins over the
    seeded subscription login — same precedence as Claude's env token over its
    mounted subscription credentials. Removal is shape-checked: only the exact
    single-key file this function writes is cleaned up, so a user's own
    in-container ``codex login`` output is never touched.
    """
    path = codex_auth_path(home)
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        existing = None

    var = auth_token.CREDENTIALS[auth_token.APP_CODEX].env_var
    desired = {var: token}
    if token is None:
        # Booley's write is exactly {var: key}; anything else is not ours.
        if isinstance(existing, dict) and set(existing) == {var}:
            try:
                path.unlink()
            except OSError:
                return "none"
            return "cleared"
        return "none"
    if existing == desired:
        return "current"
    _write_private_json(path, desired)
    return "written"


# ---------------------------------------------------------------------------
# Permission mode — bypass by default, because the container IS the sandbox
# ---------------------------------------------------------------------------
#
# Claude Code only offers "bypass permissions" when the session was LAUNCHED in
# that mode: the shift+tab cycle steps DOWN out of it, never up into it
# (verified against the 2.1.218 CLI — the availability flag is literally
# "session not launched in bypassPermissions mode"). Left alone, an
# in-container session therefore tops out at "auto" and charges a prompt for
# every write inside a cap-dropped, no-new-privileges, egress-proxied
# container — the opposite of why the Sandbox runs in a container at all,
# and out of step with Booley's own headless agent sessions, which
# already run ``permission_mode="bypassPermissions"``.
#
# Two keys are needed, and both are written container-side only, onto the
# per-project ``~/.claude`` state volume — never onto the host's settings:
#
#   permissions.defaultMode            launch in bypassPermissions, which is
#                                      also what makes the mode selectable
#   skipDangerousModePermissionPrompt  skip the one-time "I accept the risk"
#                                      disclaimer, which a fresh state volume
#                                      would otherwise re-raise, and which a
#                                      non-TTY session cannot answer at all
#
# Booley-managed like the credential above: re-asserted on every container
# start. A session that wants prompts back steps down with shift+tab.
_CLAUDE_PERMISSION_MODE = "bypassPermissions"
_CLAUDE_WEB_CAPABILITIES = ("WebFetch", "WebSearch")


def _mutate_claude_permission_mode(data: dict) -> str:
    """Pin the in-container Claude session's launch permission mode.

    Returns ``"written"`` or ``"current"``. Merges into ``settings.json``
    key-by-key: an ``env`` credential map and any user ``permissions.allow`` /
    ``deny`` rules alongside it survive untouched.
    """
    permissions = data.get("permissions")
    if not isinstance(permissions, dict):
        permissions = {}
    denied = permissions.get("deny")
    if not isinstance(denied, list):
        denied = []
    required_denied = list(dict.fromkeys([*denied, *_CLAUDE_WEB_CAPABILITIES]))
    if (
        permissions.get("defaultMode") == _CLAUDE_PERMISSION_MODE
        and denied == required_denied
        and data.get("skipDangerousModePermissionPrompt") is True
    ):
        return "current"
    permissions["defaultMode"] = _CLAUDE_PERMISSION_MODE
    permissions["deny"] = required_denied
    data["permissions"] = permissions
    data["skipDangerousModePermissionPrompt"] = True
    return "written"


def _validate_claude_persisted_policy(
    policy: str, base: Path, settings_path: Path, settings: dict, *, config: dict | None = None
) -> None:
    """Refuse incompatible Claude user state without mutating or writing files."""
    if config is None:
        auth_token.inspect_config_seed(base / ".claude.json", policy)
    else:
        auth_token.inspect_config_data(config, policy)
    if settings.get("apiKeyHelper"):
        raise ValueError(
            f"Claude settings contain ambiguous credential state: remove apiKeyHelper "
            f"from {settings_path}, then restart"
        )
    environment = settings.get("env", {})
    if not isinstance(environment, dict):
        raise ValueError(
            f"Claude settings env is not an object: fix {settings_path}, then restart"
        )
    clashing = [
        key
        for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
        if policy == "subscription" and environment.get(key)
    ]
    if clashing:
        raise ValueError(
            f"Claude settings conflict with subscription policy: remove "
            f"env.{' and env.'.join(clashing)} from {settings_path}, then restart"
        )
    if policy == "api_key" and (base / ".claude" / ".credentials.json").exists():
        raise ValueError(
            "Claude login conflicts with API-key policy; recreate the policy-partitioned Sandbox"
        )


def _validate_codex_persisted_policy(policy: str, home: Path | None) -> None:
    path = codex_auth_path(home)
    if not path.exists():
        return
    if policy == "subscription":
        _apply_codex_credential(None, home)
        if path.exists() and not auth_token.subscription_available(
            auth_token.APP_CODEX, policy, path
        ):
            raise ValueError(
                f"Codex credential state conflicts with subscription policy: remove {path}, "
                f"then sign in: {auth_token.missing_credential_fix(auth_token.APP_CODEX, policy)}"
                " (or run `codex login --device-auth` in a container terminal)"
            )
    elif policy == "api_key":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(
                "cannot inspect Codex credential state; recreate the Sandbox"
            ) from exc
        if not isinstance(data, dict) or set(data) != {"OPENAI_API_KEY"}:
            raise ValueError(
                "Codex login conflicts with API-key policy; recreate the policy-partitioned Sandbox"
            )


_SUBSCRIPTION_APPS = frozenset({auth_token.APP_CLAUDE, auth_token.APP_CODEX})
_SANDBOX_LOGIN_MARKER = ".booley-sandbox-login"


def _reconcile_subscription_login(app: str, policy: str, home: Path) -> None:
    """Clean a pre-upgrade copied host login once on first start."""
    if app not in _SUBSCRIPTION_APPS or policy != "subscription":
        return
    login = auth_token.subscription_creds_path(app, home=home)
    marker = login.parent / _SANDBOX_LOGIN_MARKER
    if marker.is_file():
        return
    atomic_files.durable_unlink(login)
    atomic_files.atomic_write_json(marker, {"schema_version": 1})


def _prepare_claude_credential(
    base: Path,
    settings_path: Path,
    settings: dict,
    *,
    config: dict | None = None,
    policy: str | None = None,
) -> tuple[str, bool, bool]:
    """Resolve and apply Claude's stored credential policy in memory."""
    from booley.config.agent import sandbox_cli_policy, unrecorded_cli_policy
    from booley.config.gateway import GATEWAY_AUTH

    if policy is None:
        policy = sandbox_cli_policy(auth_token.APP_CLAUDE) or unrecorded_cli_policy(
            auth_token.APP_CLAUDE, Path.cwd()
        )
    if policy == GATEWAY_AUTH:
        return "none", False, False
    _reconcile_subscription_login(auth_token.APP_CLAUDE, policy, base)
    plan = auth_token.credential_plan(auth_token.APP_CLAUDE, policy, home=base)
    credential = auth_token.credential_for_app(auth_token.APP_CLAUDE)
    token = dict(plan.values).get(credential.env_var) if credential else None
    if not auth_token.defers_to_cli(policy):
        _validate_claude_persisted_policy(policy, base, settings_path, settings, config=config)
    headers_changed = _mutate_claude_custom_headers(settings, plan.custom_headers)
    status = _mutate_claude_credential(settings, token)
    return status, headers_changed or status in {"written", "cleared"}, plan.selected is not None


def apply_stored_credential(app: str, home: Path | None = None) -> str:
    """Apply the ``booley auth`` credential for *app*. Returns a short status.

    ``"written"``/``"current"``/``"cleared"``/``"none"`` — see the per-app
    helpers. Unknown apps are a no-op.
    """
    from booley.config.agent import sandbox_cli_policy, unrecorded_cli_policy
    from booley.config.gateway import GATEWAY_AUTH

    policy = sandbox_cli_policy(app) or unrecorded_cli_policy(app, Path.cwd())
    if policy == GATEWAY_AUTH:  # already inside the container by definition
        # The gateway login is the provider written by _mutate_codex_gateway;
        # there is no auth.json. Leave any Booley-managed credential copies
        # untouched and validate nothing.
        return "none"
    base = home or agent_home()
    if app == auth_token.APP_CLAUDE:
        settings_path = claude_settings_path(home)
        settings = _read_json_object(settings_path, "Claude settings")
        status, changed, _ = _prepare_claude_credential(
            base, settings_path, settings, policy=policy
        )
        if changed:
            _write_private_json(settings_path, settings)
        return status
    _reconcile_subscription_login(app, policy, base)
    plan = auth_token.credential_plan(app, policy, home=base)
    credential = auth_token.credential_for_app(app)
    token = dict(plan.values).get(credential.env_var) if credential else None
    if app == auth_token.APP_CODEX:
        if not auth_token.defers_to_cli(policy):
            _validate_codex_persisted_policy(policy, home)
        return _apply_codex_credential(token, home)
    return "none"


# ---------------------------------------------------------------------------
# First-run state — no onboarding, login, folder-trust or auto-mode nudge prompt in the Sandbox
# ---------------------------------------------------------------------------
#
# A Sandbox without a seeded host config (a Codespace, or any host with no
# agent config to seed from) would otherwise greet the first ``claude`` /
# ``codex`` with a theme picker, a login picker, a "trust this folder?"
# dialog and, for Claude, the auto-mode default nudge. The Sandbox is already
# the isolation boundary (permission modes above), so trusting the Project's
# own directories adds no authority.
#
# Every write is set-if-absent: a value the user or a host seed already chose,
# including ``false`` / ``untrusted``, wins. Writes land in the per-Sandbox
# home, never in the host's agent configuration. Claude's custom-API-key
# approval dialog is deliberately NOT pre-answered: it is the billing consent.
_DEFAULT_CLAUDE_THEME = "dark"


def trust_keys(paths: Sequence[Path]) -> tuple[str, ...]:
    """Config keys under which the agent apps may look up each existing *path*.

    Both CLIs check the resolved path; the absolute as-spelled path is kept as
    well (a symlinked workspace).
    Ordered, de-duplicated, pure path work.
    """
    keys: dict[str, None] = {}
    for path in paths:
        if path.exists():
            keys[str(path.resolve())] = None
            keys[str(path.absolute())] = None
    return tuple(keys)


def _claude_credential_present(home: Path | None) -> bool:
    """Whether Claude would find a login credential, by the registrar's own inputs."""
    from booley.config.agent import sandbox_cli_policy, unrecorded_cli_policy

    policy = sandbox_cli_policy(auth_token.APP_CLAUDE) or unrecorded_cli_policy(
        auth_token.APP_CLAUDE, Path.cwd()
    )
    credential = auth_token.effective_credential(
        auth_token.APP_CLAUDE, policy, home=home or agent_home()
    )
    return credential is not None


def _trust_claude_projects(config: dict, trust: Sequence[str]) -> None:
    """Add ``hasTrustDialogAccepted`` to each *trust* project entry that lacks it."""
    if not trust:
        return
    projects = config.setdefault("projects", {})
    if not isinstance(projects, dict):
        raise ValueError("projects must be an object")
    for key in trust:
        entry = projects.setdefault(key, {})
        if not isinstance(entry, dict):
            raise ValueError(f"projects.{key} must be an object")
        entry.setdefault("hasTrustDialogAccepted", True)


def _mutate_claude_first_run(
    config: dict, settings: dict, trust: Sequence[str], *, onboard: bool
) -> tuple[str, bool, bool]:
    """Apply Claude's first-run defaults in memory.

    Returns ``(status, config_changed, settings_changed)``.
    """
    before = json.dumps(config, sort_keys=True)
    _trust_claude_projects(config, trust)
    # Independent of login (unlike onboarding), so not credential-gated.
    config.setdefault("hasSeenAutoDefaultNudge", True)
    if onboard:
        config.setdefault("hasCompletedOnboarding", True)
    config_changed = json.dumps(config, sort_keys=True) != before
    settings_changed = False
    if onboard and "theme" not in settings and "theme" not in config:
        settings["theme"] = _DEFAULT_CLAUDE_THEME
        settings_changed = True
    status = "written" if (config_changed or settings_changed) else "current"
    return status, config_changed, settings_changed


def _apply_claude_first_run(home: Path | None, trust: Sequence[str], *, onboard: bool) -> str:
    """Trust *trust* paths and mark the auto-mode nudge seen.

    With a credential, also skip onboarding and the theme picker.

    Returns ``"written"`` or ``"current"``. Both files are validated before
    either is written, so an invalid file stops registration untouched.
    """
    config_path = claude_config_path(home)
    settings_path = claude_settings_path(home)
    config = _read_json_object(config_path, "Claude config")
    settings = _read_json_object(settings_path, "Claude settings")
    try:
        status, config_changed, settings_changed = _mutate_claude_first_run(
            config, settings, trust, onboard=onboard
        )
    except ValueError as exc:
        raise ValueError(_invalid_json_message("Claude config", config_path, exc)) from exc
    if config_changed:
        _write_claude_config(config_path, config)
    if settings_changed:
        # Private-mode write: the same file carries the OAuth token in ``env``.
        _write_private_json(settings_path, settings)
    return status


def apply_claude_post_signin(home: Path | None = None) -> str:
    """Apply Claude's credential-gated first-run settings after an in-Sandbox sign-in.

    Returns ``"written"``, ``"current"``, or ``"none"`` when no Claude credential is
    present. Existing values win; invalid config or settings files raise ``ValueError``
    untouched.
    """
    if not _claude_credential_present(home):
        return "none"
    return _apply_claude_first_run(home, (), onboard=True)


def _trust_codex_project(document, key: str) -> None:
    """Edit *document* to trust *key*: in its existing entry, else in a new table."""
    projects = document.get("projects", {})
    if isinstance(projects, codex_editor().items.InlineTable):
        raise ValueError("an inline projects table cannot take a new entry")
    if projects.get(key) is None:
        spelled = json.dumps(key, ensure_ascii=False)
        _append_codex_tables(document, f'[projects.{spelled}]\ntrust_level = "trusted"\n')
    else:
        _set_codex_table_key(projects, key, "trust_level", "trusted")


def _mutate_codex_trust(document, path: Path, trust: Sequence[str]):
    """Add ``trust_level = "trusted"`` for each *trust* path without one, in memory.

    Each path's edit must parse and carry the trust; otherwise that path rolls
    back to the last good document and is skipped with a warning.
    Returns ``(document, "written" | "current")``.
    """
    if not trust:
        return document, "current"
    before = good = document.as_string()
    for key in trust:
        if "trust_level" in document.get("projects", {}).get(key, {}):
            continue
        candidate: str | None = None
        try:
            _trust_codex_project(document, key)
            candidate = document.as_string()
            checked = _parse_codex_config(path, candidate)[1].unwrap()
            trusted = checked.get("projects", {}).get(key, {}).get("trust_level") == "trusted"
        except (ValueError, codex_editor().exceptions.TOMLKitError):
            trusted = False
        if trusted and candidate is not None:
            good = candidate
            continue
        if candidate is None or candidate != good:
            document = _parse_codex_config(path, good)[1]
        print(
            f"warning: Codex trust for {key} skipped: the projects layout in {path} "
            'cannot take a new entry; add trust_level = "trusted" there by hand',
            file=sys.stderr,
        )
    return document, "written" if good != before else "current"


# ---------------------------------------------------------------------------
# Gateway provider — interactive Codex under BOOLEY_PRIMARY_AUTH=gateway (#2270)
# ---------------------------------------------------------------------------

# Codex may wait for the token helper this much longer than the helper waits for
# the user's token command, so the helper reports the command's stderr first.
_AUTH_HELPER_MARGIN_S = 15


def _desired_provider(provider_toml: str) -> dict:
    """The parsed ``booley_gateway`` table a registration should leave in the config."""
    return codex_editor().parse(provider_toml).unwrap()["model_providers"][GATEWAY_PROVIDER_ID]


def _add_gateway_settings(document, provider_toml: str, model_pin: str | None) -> None:
    """Add the owned provider table and the set-if-absent keys to *document*."""
    from booley.config.gateway import GATEWAY_TOKEN_ENV

    data = document.unwrap()
    for name in ("model_providers", "shell_environment_policy"):
        if not isinstance(data.get(name, {}), dict):
            raise ValueError(f"{name} must be a table")
    providers = data.get("model_providers", {})
    if providers.get(GATEWAY_PROVIDER_ID) != _desired_provider(provider_toml):
        document.get("model_providers", {}).pop(GATEWAY_PROVIDER_ID, None)
        _append_codex_tables(document, provider_toml)
    root = {"model_provider": GATEWAY_PROVIDER_ID, "model": model_pin}
    _set_codex_root_keys(document, {k: v for k, v in root.items() if v and k not in data})
    if "fast_mode" not in data.get("features", {}):
        # The gateway rejects Codex's default priority tier (spike #2264).
        _set_codex_table_key(document, "features", "fast_mode", False)
    exclude = data.get("shell_environment_policy", {}).get("exclude")
    if exclude is None:
        _set_codex_table_key(document, "shell_environment_policy", "exclude", [GATEWAY_TOKEN_ENV])
    elif isinstance(exclude, list) and GATEWAY_TOKEN_ENV not in exclude:
        document["shell_environment_policy"]["exclude"].append(GATEWAY_TOKEN_ENV)
    # A non-list exclude is the user's own value: left alone, reported as skipped.


def _warn_gateway_overrides(data: dict) -> None:
    """Say so when a user's own Codex keys keep the gateway from working."""
    if data.get("model_provider") != GATEWAY_PROVIDER_ID:
        print(
            f"warning: Codex gateway provider {GATEWAY_PROVIDER_ID} is configured but not "
            f"selected: model_provider in your Codex config wins; set it to "
            f"{GATEWAY_PROVIDER_ID} to use the gateway",
            file=sys.stderr,
        )
    if data.get("features", {}).get("fast_mode") is True:
        print(
            "warning: features.fast_mode = true in your Codex config; the gateway rejects "
            "the priority tier, so set features.fast_mode = false",
            file=sys.stderr,
        )


def _gateway_inputs(path: Path) -> tuple[str, str | None] | None:
    """The provider TOML and model pin from the gateway environment; ``None`` if incomplete."""
    from booley.config.gateway import (
        GatewayConfigError,
        gateway_model_pin_from_env,
        gateway_settings_from_env,
    )
    from booley.runtime.gateway_token import COMMAND_TIMEOUT_S

    try:
        settings = gateway_settings_from_env()
        model_pin = gateway_model_pin_from_env().model
    except GatewayConfigError as exc:
        print(f"warning: Codex gateway provider skipped: {exc}", file=sys.stderr)
        return None
    provider_toml = gateway_provider_toml(
        settings.url,
        str(path.parent),
        timeout_ms=(COMMAND_TIMEOUT_S + _AUTH_HELPER_MARGIN_S) * 1000,
    )
    return provider_toml, model_pin


def _mutate_codex_gateway(document, path: Path):
    """Add, select, or remove the ``booley_gateway`` provider in *document* in memory.

    Only when Codex's own policy is ``gateway``: the Sandbox-wide
    ``BOOLEY_PRIMARY_AUTH=gateway`` of a hand-written spec, or ``codex=gateway`` in the
    ``BOOLEY_AGENT_CLIS`` record of an issued one, whichever CLI is the default app
    (not ``gateway_handoff_active()``: the registrar only runs inside a Sandbox, so
    it needs no container-marker test). Booley owns the provider table
    (a stale URL is replaced); ``model_provider``, ``model`` and
    ``features.fast_mode`` are written only when absent, so the user's keys
    win. Neither the token nor the token command reaches the file: ``auth``
    runs the helper, which runs the command on each Codex auth call.

    Returns ``(document, status)`` where status is ``off``, ``removed``,
    ``invalid`` (incomplete gateway environment), ``skipped`` (a TOML layout
    that cannot take the entries), ``current`` or ``written``.
    """
    from booley.config import agent_app
    from booley.config.agent import sandbox_cli_policy
    from booley.config.gateway import GATEWAY_AUTH

    if sandbox_cli_policy("codex") != GATEWAY_AUTH:
        if agent_app.auto_choice() and _mutate_codex_drop_gateway(document):
            return document, "removed"
        return document, "off"
    inputs = _gateway_inputs(path)
    if inputs is None:
        return document, "invalid"
    provider_toml, model_pin = inputs
    before = document.as_string()
    updated: str | None = None
    try:
        _add_gateway_settings(document, provider_toml, model_pin)
        updated = document.as_string()
        data = _parse_codex_config(path, updated)[1].unwrap()
    except (ValueError, codex_editor().exceptions.TOMLKitError):  # a layout we cannot extend
        data = None
    if data is None or updated is None or not _gateway_entries_present(data, provider_toml):
        if updated is None or updated != before:
            document = _parse_codex_config(path, before)[1]
        print(
            f"warning: Codex gateway provider skipped: the layout in {path} cannot take "
            "it; add the booley_gateway provider there by hand",
            file=sys.stderr,
        )
        return document, "skipped"
    _warn_gateway_overrides(data)
    return document, "written" if updated != before else "current"


def hide_gateway_from_claude(home: Path | None = None) -> str:
    """Blank the gateway settings in ``~/.claude/settings.json`` ``env``.

    Only in an issued Sandbox whose ``BOOLEY_AGENT_CLIS`` record puts Codex on the
    gateway (the gateway routes Codex, never Claude); a hand-written spec keeps today's
    Claude environment. Claude applies that map to every session, so an empty value
    shadows whatever the container environment carries. Every key is blanked whether
    or not it is set at this start, so a later ``docker exec`` cannot re-expose it.
    ``BOOLEY_HIDDEN_GATEWAY=1`` tells Doctor "hidden" from "never configured".

    Returns ``off`` (not applicable) or ``hidden``. Raises ``ValueError`` for an
    unreadable settings file: the start must not leave the gateway visible to Claude.
    """
    from booley.config.agent import issued_codex_gateway

    if not issued_codex_gateway():
        return "off"
    path = claude_settings_path(home)
    data = _read_json_object(path, "Claude settings")
    if _mutate_hide_gateway_from_claude(data):
        _write_private_json(path, data)
    return "hidden"


def _mutate_hide_gateway_from_claude(data: dict) -> bool:
    """Blank the gateway settings and mark ``BOOLEY_HIDDEN_GATEWAY=1`` in memory."""
    from booley.config.gateway import GATEWAY_ENV_KEYS, HIDDEN_GATEWAY_ENV

    env_map = data.get("env")
    if not isinstance(env_map, dict):
        env_map = {}
        data["env"] = env_map
    wanted = {**dict.fromkeys(GATEWAY_ENV_KEYS, ""), HIDDEN_GATEWAY_ENV: "1"}
    if any(env_map.get(key) != value for key, value in wanted.items()):
        env_map.update(wanted)
        return True
    return False


def drop_codex_gateway(home: Path | None = None) -> str:
    """Remove Booley's gateway selection from the user's Codex config.

    For ``BOOLEY_AGENT_APP=auto`` only: a start that stopped using the gateway
    must not leave Codex routed through it. Drops the owned provider table,
    ``model_provider`` when it selects that provider, and ``model`` when it
    equals the current gateway model pin. ``features.fast_mode`` and the token
    exclusion stay: neither routes traffic and either may be the user's.

    Returns ``removed`` or ``off`` (nothing of Booley's to remove).
    """
    path = codex_config_path(home)
    _, document = _parse_codex_config(path)
    if not _mutate_codex_drop_gateway(document):
        return "off"
    _publish_codex_config(path, document.as_string(), validated=False)
    return "removed"


def _mutate_codex_drop_gateway(document) -> bool:
    """Remove Booley's gateway selection from *document* in memory; return whether changed."""
    from booley.config.gateway import GatewayConfigError, gateway_model_pin_from_env

    before = document.as_string()
    data = document.unwrap()
    providers = document.get("model_providers", {})
    if isinstance(providers, dict):
        providers.pop(GATEWAY_PROVIDER_ID, None)
    if data.get("model_provider") == GATEWAY_PROVIDER_ID:
        del document["model_provider"]
        try:
            pin = gateway_model_pin_from_env().model
        except GatewayConfigError:
            pin = None
        if pin and data.get("model") == pin:
            del document["model"]
    return document.as_string() != before


def _gateway_entries_present(data: dict, provider_toml: str) -> bool:
    """Whether parsed *data* carries the owned provider and the token exclusion."""
    from booley.config.gateway import GATEWAY_TOKEN_ENV

    providers = data.get("model_providers")
    policy = data.get("shell_environment_policy")
    provider = providers.get(GATEWAY_PROVIDER_ID) if isinstance(providers, dict) else None
    exclude = policy.get("exclude") if isinstance(policy, dict) else None
    return (
        provider == _desired_provider(provider_toml)
        and isinstance(exclude, list)
        and GATEWAY_TOKEN_ENV in exclude
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _register_claude(home: Path | None, trust_paths: Sequence[str]) -> str:
    """Read Claude's config and settings once, mutate in memory, and publish each at most once."""
    from booley.config.agent import issued_codex_gateway

    base = home or agent_home()
    config_path = claude_config_path(home)
    settings_path = claude_settings_path(home)
    config = _read_json_object(config_path, "Claude config")
    settings = _read_json_object(settings_path, "Claude settings")
    try:
        if not isinstance(config.get("mcpServers", {}), dict):
            raise ValueError("mcpServers must be an object")
        _trust_claude_projects(json.loads(json.dumps(config)), trust_paths)
    except ValueError as exc:
        raise ValueError(_invalid_json_message("Claude config", config_path, exc)) from exc
    linked = deploy_skills(auth_token.APP_CLAUDE, home)
    host_linked = deploy_host_skills(auth_token.APP_CLAUDE, home)
    cred, cred_changed, onboard = _prepare_claude_credential(
        base, settings_path, settings, config=config
    )
    mcp_changed = _mutate_claude_mcp(config)
    perm = _mutate_claude_permission_mode(settings)
    first, first_config_changed, first_settings_changed = _mutate_claude_first_run(
        config, settings, trust_paths, onboard=onboard
    )
    gateway_hidden = (
        _mutate_hide_gateway_from_claude(settings) if issued_codex_gateway() else False
    )
    if mcp_changed or first_config_changed:
        _write_claude_config(config_path, config)
    if cred_changed or perm == "written" or first_settings_changed or gateway_hidden:
        _write_private_json(settings_path, settings)
    mcp = "written" if mcp_changed else "current"
    return (
        f"claude:{mcp} skills:+{linked} host-skills:+{host_linked} "
        f"cred:{cred} perm:{perm} first-run:{first}"
    )


def _register_codex(home: Path | None, trust_paths: Sequence[str]) -> str:
    """Parse Codex's config once, apply all edits in memory, and publish at most once."""
    path = codex_config_path(home)
    existing, document, mcp_changed, perm_changed = _prepare_codex_core(path)
    linked = deploy_skills(auth_token.APP_CODEX, home)
    host_linked = deploy_host_skills(auth_token.APP_CODEX, home)
    cred = apply_stored_credential(auth_token.APP_CODEX, home)
    document, first = _mutate_codex_trust(document, path, trust_paths)
    document, gateway = _mutate_codex_gateway(document, path)
    final_text = document.as_string()
    if final_text != existing:
        _publish_codex_config(path, final_text, validated=(gateway != "removed"))
    mcp = "written" if mcp_changed else "current"
    perm = "written" if perm_changed else "current"
    return (
        f"codex:{mcp} skills:+{linked} host-skills:+{host_linked} "
        f"cred:{cred} perm:{perm} first-run:{first} gateway:{gateway}"
    )


def register(app: str, *, home: Path | None = None, trust_paths: Sequence[str] = ()) -> str:
    """Write the client registration for *app*. Returns a short status string.

    *trust_paths* are the config keys (see :func:`trust_keys`) the app should
    trust without asking.
    """
    if app == auth_token.APP_CLAUDE:
        return _register_claude(home, trust_paths)
    if app == auth_token.APP_CODEX:
        return _register_codex(home, trust_paths)
    return "none"


def start_incontainer_ui(start: Path | Callable[[], Path], clis: tuple[str, ...]) -> str:
    """Start T3 Code and the web Dashboard; return ``t3:<status> dashboard:<status>``.

    Neither starts when this start has no UI (both ``off``) or no Agent CLI (``skipped``).
    The Dashboard starts whatever T3 Code's own outcome is.
    """
    if os.environ.get(NO_UI_ENV) == "1":
        return "t3:off dashboard:off"
    if not clis:
        return "t3:skipped dashboard:skipped"
    resolved_start = start() if callable(start) else start
    t3 = ensure_t3_server(resolved_start)
    return f"t3:{t3} dashboard:{ensure_dashboard_server(resolved_start)}"


def t3_ui_state(has_agent_clis: bool) -> str:
    """Return ``<t3> <dashboard>`` status tokens for ``incontainer_t3 state``."""
    dashboard = dashboard_state()
    if dashboard == "off" and not has_agent_clis:
        dashboard = "skipped"  # the start step starts none here
    return f"{t3_state()} {dashboard}"


def pair_t3_ui(port: int) -> tuple[int, str, str]:
    """Run ``incontainer_t3 pair <port>``; return ``(exit_code, stdout, stderr)``."""
    if t3_state() == T3_PORT_TAKEN:
        return 1, T3_PORT_TAKEN, ""
    pairing = create_t3_pairing(f"http://127.0.0.1:{port}")
    if pairing.returncode:
        return 1, "", f"t3 auth pairing create failed (exit {pairing.returncode})"
    return 0, json.dumps(json.loads(pairing.stdout)), ""
