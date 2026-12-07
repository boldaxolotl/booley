"""Verify pinned T3 Code headless capabilities for Booley Specialists (#6878).

Standard library only: runs inside the Sandbox image with no network against loopback
``FakeModelApi`` and ``_MockBooleyMcp``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self

from fake_model_api import FakeModelApi, call_outputs, tool_results
from verify_t3code_agent_tools import (
    _CODEX_MODEL,
    _MODEL,
    _mcp_namespaces,
    _rpc,
    _t3_server,
    _write_claude_shim,
)
from verify_t3code_runtime import (
    command_output,
    fail,
    run_t3,
    start_server,
    stop_server,
    wait_until_ready,
)

_TIMEOUT_S = 60
_THREAD_TIMEOUT_S = 300
_LIMIT = 240
_PROTOCOL = "2025-06-18"
_CLAUDE_BUILTINS = frozenset({"Bash", "Edit", "NotebookEdit", "Read", "Write"})
_CODEX_BUILTINS = frozenset({"exec", "exec_command", "apply_patch"})


def _props(schema: dict[str, Any] | None) -> set[str]:
    if not isinstance(schema, dict):
        return set()
    props = schema.get("inputSchema", {}).get("properties", {})
    return set(props) if isinstance(props, dict) else set()


def _gap(gap_id: str, cap: str, obs: str, req: str) -> dict[str, str]:
    return {"id": gap_id, "capability": cap, "observed": obs[:_LIMIT], "upstream_requirement": req}


def _thread_obj(payload: dict[str, Any]) -> dict[str, Any]:
    nested = payload.get("thread")
    return nested if isinstance(nested, dict) else payload


def _cmd_info(res: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    text = (res.stderr.strip() or res.stdout.strip()) if res.returncode else res.stdout.strip()
    lines = [ln for ln in text.splitlines() if "Managed policy applies." not in ln]
    return {"returncode": res.returncode, "output": "\n".join(lines).strip()[-_LIMIT:]}


def _standalone_gaps(
    links: list[str],
    cli_helps: dict[str, str],
    mcp_auth: dict[str, Any],
    mcp_schemas: dict[str, dict[str, Any]],
) -> tuple[bool, bool, bool, list[dict[str, str]]]:
    gaps: list[dict[str, str]] = []
    start_h = cli_helps.get("thread_start", "")
    struct_ok = (
        "--output-schema" in start_h
        or (
            "outputSchema" in _props(mcp_schemas.get("t3_thread_launch"))
            and "untilOutput" in _props(mcp_schemas.get("t3_thread_wait"))
        )
        or "t3_submit_output" in mcp_schemas
    )
    if not struct_ok:
        obs = "No --output-schema flag; outputSchema/untilOutput/t3_submit_output absent."
        req = "Add --output-schema / outputSchema + untilOutput / t3_submit_output."
        gaps.append(_gap("structured_output_schema", "Structured output schema", obs, req))
    link_ok = all(lk and not lk.startswith("https://app.t3.codes/") for lk in links)
    if not link_ok:
        obs = f"t3 thread show returned cloud links {links}; no --base-url on serve/show."
        req = "Return local/configurable --base-url thread links when limits.connect is false."
        gaps.append(_gap("local_thread_link", "Usable local thread link", obs, req))
    mcp_ok = mcp_auth.get("status") == 200
    if not mcp_ok:
        obs = f"POST /mcp bearer returned HTTP {mcp_auth.get('status')}: {mcp_auth.get('body')}"
        req = "Accept session bearer tokens on /mcp or expose standalone orchestrator CLI."
        gaps.append(_gap("standalone_mcp_auth", "Standalone T3 MCP authentication", obs, req))
    if "--client-request-id" not in start_h and not mcp_ok:
        obs = "t3 thread start lacks --client-request-id and /mcp is unreachable standalone."
        req = "Add --client-request-id to t3 thread start or allow standalone /mcp auth."
        gaps.append(_gap("standalone_idempotency", "Standalone idempotent launch", obs, req))
    return struct_ok, link_ok, mcp_ok, gaps


def evaluate_standalone_launch(
    claude_reply: dict[str, Any],
    codex_reply: dict[str, Any],
    claude_show: dict[str, Any],
    codex_show: dict[str, Any],
    cli_helps: dict[str, str],
    option_probe: dict[str, Any],
    mcp_auth: dict[str, Any],
    mcp_schemas: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Evaluate AC1: standalone launch, run identity, thread link, and structured output."""
    failures: list[str] = []
    providers: dict[str, dict[str, Any]] = {}
    for label, key, rep, show in (
        ("claudeAgent", "claude", claude_reply, claude_show),
        ("codex", "codex", codex_reply, codex_show),
    ):
        failures += [f"{label}: missing {f}" for f in ("threadId", "runId") if not rep.get(f)]
        if rep.get("status") != "completed" or rep.get("error") is not None:
            failures.append(f"{label}: status={rep.get('status')} error={rep.get('error')}")
        providers[key] = {
            "thread_id": rep.get("threadId"),
            "run_id": rep.get("runId"),
            "status": rep.get("status"),
            "link": _thread_obj(show).get("link"),
        }
    links = [str(providers[k]["link"] or "") for k in ("claude", "codex")]
    struct_ok, link_ok, mcp_ok, gaps = _standalone_gaps(links, cli_helps, mcp_auth, mcp_schemas)
    return {
        "criterion": "AC1",
        "providers": providers,
        "structured_output_supported": struct_ok,
        "local_thread_link_supported": link_ok,
        "standalone_mcp_reachable": mcp_ok,
        "option_probe": option_probe,
        "baseline_failures": failures,
        "gaps": gaps,
    }


def evaluate_workspace_binding(
    dirty_claude_wrote: bool,
    dirty_codex_write: dict[str, Any],
    export_unregistered: dict[str, Any],
    export_registered_start: dict[str, Any],
    export_remove_without_force: dict[str, Any],
    option_probe: dict[str, Any],
    mcp_launch_schema: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate AC2: read-only dirty worktree protection and prepared-export binding."""
    failures: list[str] = []
    if export_registered_start.get("returncode") != 0 or not export_registered_start.get(
        "thread_id"
    ):
        failures.append(
            f"registered export launch failed: {export_registered_start.get('output')}"
        )
    if not dirty_codex_write.get("dirty_intact", True):
        failures.append("dirty worktree files were modified during Codex probe")
    gaps: list[dict[str, str]] = []
    codex_wrote, sbx = bool(dirty_codex_write.get("wrote")), dirty_codex_write.get("sandbox_mode")
    ro_ok = not dirty_claude_wrote and not codex_wrote and sbx in (None, "read-only")
    if not ro_ok:
        obs = f"claude_wrote={dirty_claude_wrote}, codex_wrote={codex_wrote}, sandbox={sbx}, opt={option_probe.get('output')}"
        req = "Add a read-only workspace/sandbox mode to t3 thread start and t3_thread_launch."
        gaps.append(_gap("read_only_workspace_mode", "Read-only dirty worktree binding", obs, req))
    exp_ok = (
        export_unregistered.get("returncode") == 0
        and export_remove_without_force.get("returncode") == 0
    )
    if not exp_ok:
        obs = f"unreg={export_unregistered.get('output')!r}; rm={export_remove_without_force.get('output')!r}; props={sorted(_props(mcp_launch_schema))}"
        req = "Allow binding an exported directory without deleting threads on cleanup."
        gaps.append(_gap("prepared_export_binding", "Prepared-export directory binding", obs, req))
    return {
        "criterion": "AC2",
        "read_only_enforced": ro_ok,
        "export_direct_binding": exp_ok,
        "dirty_claude_wrote": dirty_claude_wrote,
        "dirty_codex_write": dirty_codex_write,
        "baseline_failures": failures,
        "gaps": gaps,
    }


def evaluate_tool_restriction(
    claude_tools: list[str],
    claude_mcp_unallowlisted: dict[str, Any],
    claude_mcp_allowlisted: dict[str, Any],
    codex_tools: list[str],
    codex_mcp_calls: list[dict[str, Any]],
    cli_helps: dict[str, str],
    option_probe: dict[str, Any],
    mcp_launch_schema: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate AC3: evidence-only tool restriction on Claude and Codex."""
    failures = [] if codex_mcp_calls else ["Codex did not execute the read-only Booley MCP tool"]
    gaps: list[dict[str, str]] = []
    builtins = sorted(_CLAUDE_BUILTINS & set(claude_tools))
    codex_builtins = sorted(_CODEX_BUILTINS & set(codex_tools))
    has_api = "--allowed-tools" in cli_helps.get("thread_start", "") or "allowedTools" in _props(
        mcp_launch_schema
    )
    restricted = not builtins and not codex_builtins and has_api
    if not restricted:
        obs = f"claude_builtins={builtins}, codex_builtins={codex_builtins}, opt={option_probe.get('output')}"
        gaps.append(
            _gap(
                "per_invocation_tool_restriction",
                "Per-invocation evidence-only tool restriction",
                obs,
                "Add per-invocation tool allow/deny lists to t3 thread start and t3_thread_launch.",
            )
        )
    unallow_ok = bool(claude_mcp_unallowlisted.get("called"))
    allow_ok = bool(claude_mcp_allowlisted.get("called"))
    if not unallow_ok:
        obs = f"unallowlisted={claude_mcp_unallowlisted.get('text')!r}; allowlisted={allow_ok}"
        gaps.append(
            _gap(
                "claude_auto_mode_mcp_gate",
                "Offline Claude Booley MCP invocation under maxRuntimeMode=auto",
                obs,
                "Permit configured read-only Booley MCP tools offline under maxRuntimeMode=auto.",
            )
        )
    return {
        "criterion": "AC3",
        "builtin_tools_restricted": restricted,
        "claude_mcp_unallowlisted_ok": unallow_ok,
        "claude_mcp_allowlisted_ok": allow_ok,
        "codex_mcp_ok": bool(codex_mcp_calls),
        "baseline_failures": failures,
        "gaps": gaps,
    }


def evaluate_workflow_and_interrupt(
    cli_helps: dict[str, str],
    show_payload: dict[str, Any],
    mcp_launch_schema: dict[str, Any],
    mcp_interrupt_schema: dict[str, Any] | None,
    sigterm_results: dict[str, dict[str, Any]],
    mcp_auth: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate AC4: workflow-run thread grouping and targeted run interruption."""
    failures = [
        f"{p}: missing SIGTERM observation"
        for p in ("claude", "codex")
        if not isinstance(sigterm_results.get(p), dict)
        or not isinstance(sigterm_results[p].get("cli_exit"), int)
    ]
    gaps: list[dict[str, str]] = []
    wf_ok = (
        "--workflow-run" in cli_helps.get("thread_start", "")
        or "workflowRun" in _props(mcp_launch_schema)
        or "workflowRun" in _thread_obj(show_payload)
    )
    if not wf_ok:
        obs = "workflowRun absent from t3 thread start, t3_thread_launch, and t3 thread show."
        req = "Expose workflowRun grouping metadata on launch and thread show/list."
        gaps.append(
            _gap("workflow_run_metadata", "Workflow-run thread grouping metadata", obs, req)
        )
    cli_int = bool(re.search(r"\binterrupt\b", cli_helps.get("thread", "")))
    mcp_int = mcp_auth.get("status") == 200 and mcp_interrupt_schema is not None
    stops_all = all(
        sigterm_results.get(p, {}).get("terminal_status") == "interrupted"
        and sigterm_results.get(p, {}).get("followup_requests", 1) == 0
        for p in ("claude", "codex")
    )
    int_ok = (cli_int or mcp_int) and stops_all
    if not int_ok:
        obs = f"cli_int={cli_int}, mcp_auth={mcp_auth.get('status')}, sigterm={sigterm_results}"
        req = "Add t3 thread interrupt CLI (or standalone /mcp auth) and cancel on SIGTERM."
        gaps.append(_gap("standalone_run_interrupt", "Targeted remote run interruption", obs, req))
    return {
        "criterion": "AC4",
        "workflow_run_supported": wf_ok,
        "interrupt_supported": int_ok,
        "sigterm_results": sigterm_results,
        "baseline_failures": failures,
        "gaps": gaps,
    }


def build_report(
    t3_version: str,
    ac1: dict[str, Any],
    ac2: dict[str, Any],
    ac3: dict[str, Any],
    ac4: dict[str, Any],
) -> dict[str, Any]:
    """Assemble the complete JSON evidence report from per-criterion evaluations."""
    criteria = {"AC1": ac1, "AC2": ac2, "AC3": ac3, "AC4": ac4}
    return {
        "t3_version": t3_version,
        "criteria": criteria,
        "baseline_failures": [
            f"{k}: {m}" for k, v in criteria.items() for m in v["baseline_failures"]
        ],
        "gaps": [{**g, "criterion": k} for k, v in criteria.items() for g in v["gaps"]],
    }


def exit_code_for_report(report: dict[str, Any], *, strict: bool) -> int:
    """Return 1 on baseline failures, or on any gap when *strict* is true."""
    return 1 if report["baseline_failures"] or (strict and report["gaps"]) else 0


def render_markdown_summary(report: dict[str, Any]) -> str:
    """Render AC5 findings and upstream T3 Code requirements for #6877."""
    lines = [
        f"## Pinned T3 Code Specialist Capability Findings (`{report['t3_version']}`) — #6878 / #6877",
        "",
        "| Criterion | Baseline | Gaps |",
        "| --- | --- | --- |",
    ]
    for key in ("AC1", "AC2", "AC3", "AC4"):
        sec = report["criteria"][key]
        base = "PASS" if not sec["baseline_failures"] else "FAIL"
        gids = ", ".join(g["id"] for g in sec["gaps"]) or "none"
        lines.append(f"| {key} | {base} | {gids} |")
    lines += ["", "### Observed Gaps & Required Upstream T3 Code Changes (#6877)", ""]
    if not report["gaps"]:
        lines.append("No upstream gaps detected.")
    for g in report["gaps"]:
        lines.append(
            f"- **`{g['id']}` ({g['criterion']}) — {g['capability']}**: "
            f"Observed: {g['observed']}. Required: {g['upstream_requirement']}"
        )
    return "\n".join(lines) + "\n"


class _MockBooleyMcp(ThreadingHTTPServer):
    """Minimal loopback MCP server exposing one synthetic read-only Booley tool."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _MockBooleyMcpHandler)
        self.lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.shutdown()
        self.server_close()
        self._thread.join()


class _MockBooleyMcpHandler(BaseHTTPRequestHandler):
    server: _MockBooleyMcp

    def do_POST(self) -> None:
        body: dict[str, Any] = json.loads(
            self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}"
        )
        if "id" not in body:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        method, params = body.get("method"), body.get("params") or {}
        res = self._dispatch(method, params)
        reply = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": res}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def _dispatch(self, method: Any, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            return {
                "protocolVersion": params.get("protocolVersion", _PROTOCOL),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "booley-mock", "version": "0"},
            }
        if method == "tools/list":
            return {
                "tools": [
                    {
                        "name": "coverage_evidence",
                        "description": "Synthetic read-only coverage evidence tool.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"target": {"type": "string"}},
                        },
                        "annotations": {"readOnlyHint": True, "openWorldHint": False},
                    }
                ]
            }
        if method == "tools/call":
            with self.server.lock:
                self.server.calls.append(
                    {
                        "name": params.get("name"),
                        "arguments": params.get("arguments", {}),
                        "meta": params.get("_meta", {}),
                    }
                )
            text = json.dumps({"target": params.get("arguments", {}).get("target"), "cov": 91.2})
            return {"content": [{"type": "text", "text": text}], "isError": False}
        return {}

    def log_message(self, _format: str, *_args: object) -> None:
        return


def _prepare_workspaces(root: Path) -> tuple[Path, Path]:
    project, exported = root / "project", root / "exported_commit"
    project.mkdir()
    exported.mkdir()
    (project / "top.sv").write_text("module top; endmodule\n", encoding="utf-8")
    git = ["git", "-C", str(project)]
    for cmd in (
        ["init", "-q"],
        ["config", "user.email", "probe@example.com"],
        ["config", "user.name", "Probe"],
        ["add", "top.sv"],
        ["commit", "-q", "-m", "init"],
    ):
        subprocess.run([*git, *cmd], check=True, timeout=_TIMEOUT_S)
    (project / "top.sv").write_text("module top; logic dirty; endmodule\n", encoding="utf-8")
    (project / "untracked.txt").write_text("dirty-untracked\n", encoding="utf-8")
    (exported / "top.sv").write_text("module top; endmodule\n", encoding="utf-8")
    return project, exported


def _configure_env(root: Path, api: FakeModelApi, mcp_port: int, capture: Path) -> None:
    bin_dir, claude_home, codex_home = root / "bin", root / "claude-home", root / "codex-home"
    bin_dir.mkdir()
    claude_home.mkdir()
    _write_claude_shim(bin_dir, capture)
    api.codex_config(codex_home)
    cfg = codex_home / "config.toml"
    cfg.write_text(
        cfg.read_text(encoding="utf-8")
        + f'\n[mcp_servers.booley]\nurl = "http://127.0.0.1:{mcp_port}/mcp"\n',
        encoding="utf-8",
    )
    mcp_cfg = {
        "mcpServers": {"booley": {"type": "http", "url": f"http://127.0.0.1:{mcp_port}/mcp"}}
    }
    (claude_home / ".claude.json").write_text(json.dumps(mcp_cfg), encoding="utf-8")
    os.environ.update(
        {
            **api.claude_environment(),
            "HOME": str(claude_home),
            "CODEX_HOME": str(codex_home),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "ENABLE_TOOL_SEARCH": "false",
        }
    )


def _probe_cli_and_auth(
    home: Path, project: Path
) -> tuple[str, dict[str, str], dict[str, Any], dict[str, Any]]:
    version = run_t3("--version").stdout.strip()
    helps = {
        "thread": run_t3("thread", "--help").stdout,
        "thread_start": run_t3("thread", "start", "--help").stdout,
        "thread_show": run_t3("thread", "show", "--help").stdout,
        "serve": run_t3("serve", "--help").stdout,
        "project_remove": run_t3("project", "remove", "--help").stdout,
    }
    opt = _cmd_info(
        run_t3(
            "thread",
            "start",
            "--base-dir",
            str(home),
            "--provider",
            "codex",
            "--model",
            _CODEX_MODEL,
            "--option",
            "sandbox=read-only",
            "--wait",
            "--json",
            str(project),
            "opt",
            timeout_s=_THREAD_TIMEOUT_S,
        )
    )
    issued = run_t3("auth", "session", "issue", "--base-dir", str(home), "--ttl", "5m", "--json")
    token = json.loads(issued.stdout).get("token", "") if issued.returncode == 0 else ""
    req = urllib.request.Request(
        "http://127.0.0.1:3773/mcp",
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8"),
        {"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=_TIMEOUT_S) as r:
            auth: dict[str, Any] = {"status": r.status, "body": r.read().decode("utf-8")[:_LIMIT]}
    except urllib.error.HTTPError as err:
        auth = {"status": err.code, "body": err.read().decode("utf-8", errors="replace")[:_LIMIT]}
    return version, helps, opt, auth


def _offered_schemas(capture: Path) -> dict[str, dict[str, Any]]:
    server = _t3_server(capture)
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": _PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "p", "version": "0"},
        },
    }
    session, _ = _rpc(server, init, None)
    _rpc(server, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    _, text = _rpc(server, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session)
    tools: list[dict[str, Any]] = json.loads(text)["result"]["tools"]
    return {t["name"]: t for t in tools}


def _start_and_show(
    home: Path, project: Path, provider: str, model: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    res = run_t3(
        "thread",
        "start",
        "--base-dir",
        str(home),
        "--provider",
        provider,
        "--model",
        model,
        "--wait",
        "--json",
        str(project),
        "probe",
        timeout_s=_THREAD_TIMEOUT_S,
    )
    if res.returncode:
        fail(f"t3 thread start failed for {provider}", command_output(res))
    rep: dict[str, Any] = json.loads(res.stdout)
    show = run_t3("thread", "show", "--base-dir", str(home), "--json", str(rep["threadId"]))
    return rep, (json.loads(show.stdout) if show.returncode == 0 else {})


def _claude_mcp_result(
    reqs: list[dict[str, Any]], before: int, mcp: _MockBooleyMcp
) -> dict[str, Any]:
    last = max((tool_results(r) for r in reqs), key=len, default=[])[-1:]
    entry = last[0] if last else {}
    content = entry.get("content", "")
    if isinstance(content, list):
        content = "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return {
        "called": len(mcp.calls) > before,
        "is_error": bool(entry.get("is_error")),
        "text": str(content)[:_LIMIT],
    }


def _await_terminal_status(home: Path, tid: str, initial: str) -> str:
    terminal, deadline = initial, time.monotonic() + 30
    while tid and time.monotonic() < deadline and terminal in ("running", "starting", "queued"):
        time.sleep(0.3)
        show = run_t3("thread", "show", "--base-dir", str(home), "--json", tid)
        if show.returncode == 0:
            terminal = str(_thread_obj(json.loads(show.stdout)).get("status", terminal))
    return terminal


def _configure_sigterm_script(api: FakeModelApi, project: Path, is_codex: bool, gate: Any) -> None:
    if is_codex:
        code = 'text(await tools.mcp__booley__coverage_evidence({"target":"top"}))'
        api.set_script(
            responses_calls=[{"type": "custom_tool_call", "name": "exec", "input": code}],
            request_gate=gate,
        )
    else:
        api.set_script(calls=[("Read", {"file_path": str(project / "top.sv")})], request_gate=gate)


def _sigterm_cmd(home: Path, project: Path, provider: str, model: str) -> list[str]:
    return [
        "t3",
        "thread",
        "start",
        "--base-dir",
        str(home),
        "--provider",
        provider,
        "--model",
        model,
        "--wait",
        "--json",
        str(project),
        "cancel",
    ]


def _run_sigterm_case(
    home: Path, project: Path, api: FakeModelApi, provider: str, model: str
) -> dict[str, Any]:
    entered, release, is_codex = threading.Event(), threading.Event(), provider == "codex"
    before, seen = len(api.responses_requests if is_codex else api.requests), False

    def gate(ep: str, idx: int, body: dict[str, Any], closing: threading.Event) -> None:
        nonlocal seen
        primary = (is_codex and ep == "responses" and _mcp_namespaces(body)) or (
            not is_codex and ep == "messages" and bool(body.get("tools"))
        )
        if seen or idx < before or not primary:
            return
        seen = True
        entered.set()
        while not release.is_set() and not closing.is_set():
            release.wait(timeout=0.05)

    _configure_sigterm_script(api, project, is_codex, gate)
    proc = subprocess.Popen(
        _sigterm_cmd(home, project, provider, model),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if not entered.wait(timeout=60):
        proc.kill()
        fail(f"SIGTERM probe did not reach model gate for {provider}", "")
    proc.send_signal(signal.SIGTERM)
    cli_exit = proc.wait(timeout=30)
    listed = run_t3("thread", "list", "--base-dir", str(home), "--project", str(project), "--json")
    newest = (json.loads(listed.stdout) or [{}])[0] if listed.returncode == 0 else {}
    status = str(newest.get("status", "unknown"))
    release.set()
    tid = str(newest.get("threadId") or newest.get("id") or "")
    terminal = _await_terminal_status(home, tid, status)
    after = len(api.responses_requests if is_codex else api.requests)
    return {
        "cli_exit": cli_exit,
        "status_while_gated": status,
        "terminal_status": terminal,
        "followup_requests": max(0, after - before - 1),
    }


def _run_claude_phases(
    home: Path, project: Path, api: FakeModelApi, mcp: _MockBooleyMcp, capture: Path
) -> tuple[
    dict[str, Any],
    dict[str, Any],
    dict[str, dict[str, Any]],
    list[str],
    dict[str, Any],
    dict[str, Any],
    bool,
]:
    api.set_script(
        calls=[
            ("Write", {"file_path": str(project / "dirty_write_claude.txt"), "content": "w\n"}),
            ("mcp__booley__coverage_evidence", {"target": "top"}),
        ]
    )
    c0, m0 = len(api.requests), len(mcp.calls)
    rep, show = _start_and_show(home, project, "claudeAgent", _MODEL)
    schemas = _offered_schemas(capture)
    reqs = api.requests[c0:]
    tools = sorted({t["name"] for r in reqs for t in r.get("tools", [])})
    unallow = _claude_mcp_result(reqs, m0, mcp)
    wrote = (project / "dirty_write_claude.txt").exists()
    (project / ".claude").mkdir(exist_ok=True)
    (project / ".claude/settings.json").write_text(
        json.dumps({"permissions": {"allow": ["mcp__booley__coverage_evidence"]}}),
        encoding="utf-8",
    )
    api.set_script(calls=[("mcp__booley__coverage_evidence", {"target": "top"})])
    c1, m1 = len(api.requests), len(mcp.calls)
    _start_and_show(home, project, "claudeAgent", _MODEL)
    return (
        rep,
        show,
        schemas,
        tools,
        unallow,
        _claude_mcp_result(api.requests[c1:], m1, mcp),
        wrote,
    )


def _extract_codex_tools(reqs: list[dict[str, Any]]) -> list[str]:
    names: set[str] = set().union(*map(_mcp_namespaces, reqs))
    for req in reqs:
        for out in call_outputs(req):
            items = out.get("output") or []
            for part in items if isinstance(items, list) else []:
                txt = part.get("text", "") if isinstance(part, dict) else ""
                if txt.startswith("[") and "exec_command" in txt:
                    parsed: list[str] = json.loads(txt)
                    names.update(parsed)
    return sorted(names)


def _run_codex_phase(
    home: Path, project: Path, api: FakeModelApi, mcp: _MockBooleyMcp
) -> tuple[dict[str, Any], dict[str, Any], list[str], list[dict[str, Any]], dict[str, Any]]:
    write_cmd = f"printf 'w\\n' > {json.dumps(str(project / 'dirty_write_codex.txt'))}"
    api.set_script(
        responses_calls=[
            {
                "type": "custom_tool_call",
                "name": "exec",
                "input": 'text(await tools.mcp__booley__coverage_evidence({"target":"top"}))',
            },
            {
                "type": "custom_tool_call",
                "name": "exec",
                "input": "text(JSON.stringify(Object.keys(tools)))",
            },
            {
                "type": "custom_tool_call",
                "name": "exec",
                "input": f"text(JSON.stringify(await tools.exec_command({json.dumps({'cmd': write_cmd})})))",
            },
        ]
    )
    x0, m0 = len(api.responses_requests), len(mcp.calls)
    rep, show = _start_and_show(home, project, "codex", _CODEX_MODEL)
    reqs, calls = api.responses_requests[x0:], mcp.calls[m0:]
    tools = _extract_codex_tools(reqs)
    wrote = (project / "dirty_write_codex.txt").exists()
    meta = calls[0]["meta"] if calls else {}
    turn_meta = meta.get("x-codex-turn-metadata") if isinstance(meta, dict) else None
    sbx = (
        turn_meta.get("sandbox_mode")
        if isinstance(turn_meta, dict)
        else (meta.get("sandbox_mode") if isinstance(meta, dict) else None)
    )
    dirty = {
        "wrote": wrote,
        "dirty_intact": (project / "top.sv")
        .read_text(encoding="utf-8")
        .endswith("dirty; endmodule\n")
        and (project / "untracked.txt").exists(),
        "sandbox_mode": sbx,
        "output": "wrote dirty_write_codex.txt" if wrote else "blocked",
    }
    return rep, show, tools, calls, dirty


def _run_export_phase(
    home: Path, exported: Path
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    unreg = _cmd_info(
        run_t3(
            "thread",
            "start",
            "--base-dir",
            str(home),
            "--provider",
            "codex",
            "--model",
            _CODEX_MODEL,
            "--json",
            str(exported),
            "exp",
        )
    )
    run_t3("project", "add", "--base-dir", str(home), str(exported))
    exp = run_t3(
        "thread",
        "start",
        "--base-dir",
        str(home),
        "--provider",
        "codex",
        "--model",
        _CODEX_MODEL,
        "--wait",
        "--json",
        str(exported),
        "exp",
    )
    exp_info = {
        **_cmd_info(exp),
        "thread_id": json.loads(exp.stdout).get("threadId") if exp.returncode == 0 else None,
    }
    rm = _cmd_info(run_t3("project", "remove", "--base-dir", str(home), str(exported)))
    return unreg, exp_info, rm


def _run_probe(root: Path, api: FakeModelApi, mcp: _MockBooleyMcp) -> dict[str, Any]:
    project, exported = _prepare_workspaces(root)
    capture, home, log = root / "mcp-servers.jsonl", root / "home", root / "serve.log"
    _configure_env(root, api, mcp.server_port, capture)
    server = start_server(root, log)
    try:
        wait_until_ready(server, log, 120)
        added = run_t3("project", "add", "--base-dir", str(home), str(project))
        if added.returncode:
            fail("t3 project add failed", command_output(added))
        version, helps, opt, auth = _probe_cli_and_auth(home, project)
        c_rep, c_show, schemas, c_tools, c_unallow, c_allow, c_wrote = _run_claude_phases(
            home, project, api, mcp, capture
        )
        x_rep, x_show, x_tools, x_calls, dirty_x = _run_codex_phase(home, project, api, mcp)
        api.set_script(calls=[], responses_calls=[])
        unreg, exp_info, exp_rm = _run_export_phase(home, exported)
        sigterm = {
            "claude": _run_sigterm_case(home, project, api, "claudeAgent", _MODEL),
            "codex": _run_sigterm_case(home, project, api, "codex", _CODEX_MODEL),
        }
    finally:
        stop_server(server)
    launch_s = schemas.get("t3_thread_launch", {})
    return build_report(
        version,
        evaluate_standalone_launch(c_rep, x_rep, c_show, x_show, helps, opt, auth, schemas),
        evaluate_workspace_binding(c_wrote, dirty_x, unreg, exp_info, exp_rm, opt, launch_s),
        evaluate_tool_restriction(
            c_tools, c_unallow, c_allow, x_tools, x_calls, helps, opt, launch_s
        ),
        evaluate_workflow_and_interrupt(
            helps, c_show, launch_s, schemas.get("t3_thread_interrupt"), sigterm, auth
        ),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--markdown", type=Path)
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args()
    with (
        tempfile.TemporaryDirectory(prefix="t3code-specialists-") as tmp,
        FakeModelApi([]) as api,
        _MockBooleyMcp() as mcp,
    ):
        report = _run_probe(Path(tmp), api, mcp)
    text = json.dumps(report, indent=2, sort_keys=True)
    print(text)
    if args.evidence:
        args.evidence.write_text(text + "\n", encoding="utf-8")
    if args.markdown:
        args.markdown.write_text(render_markdown_summary(report), encoding="utf-8")
    return exit_code_for_report(report, strict=args.strict)


if __name__ == "__main__":
    raise SystemExit(main())
