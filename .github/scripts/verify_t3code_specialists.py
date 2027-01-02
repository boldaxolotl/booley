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
    CLAUDE_MODEL,
    CODEX_MODEL,
    mcp_namespaces,
    rpc,
    t3_server,
    write_claude_shim,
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
_EXCERPT = 160
_PROTOCOL = "2025-06-18"
_CLAUDE_BUILTINS = frozenset({"Bash", "Edit", "NotebookEdit", "Read", "Write"})
_CODEX_BUILTINS = frozenset({"exec", "exec_command", "apply_patch"})


def _props(schema: dict[str, Any] | None) -> set[str]:
    if not isinstance(schema, dict):
        return set()
    input_schema = schema.get("inputSchema")
    if not isinstance(input_schema, dict):
        return set()
    props = input_schema.get("properties")
    return set(props) if isinstance(props, dict) else set()


def _excerpt(text: Any, limit: int = _EXCERPT) -> str:
    cleaned = " ".join(str(text or "").split())
    return cleaned if len(cleaned) <= limit else f"{cleaned[: limit - 3]}..."


def _gap(gap_id: str, cap: str, obs: str, req: str) -> dict[str, str]:
    return {"id": gap_id, "capability": cap, "observed": obs, "upstream_requirement": req}


def _thread_obj(payload: dict[str, Any]) -> dict[str, Any]:
    nested = payload.get("thread")
    return nested if isinstance(nested, dict) else payload


def _cmd_info(res: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    text = (res.stderr.strip() or res.stdout.strip()) if res.returncode else res.stdout.strip()
    lines = [ln for ln in text.splitlines() if "Managed policy applies." not in ln]
    for idx, ln in enumerate(lines):
        if "Error:" in ln or ln.startswith(("No T3 Code", "Invalid")):
            lines = lines[idx:]
            break
    return {"returncode": res.returncode, "output": "\n".join(lines).strip()[:_LIMIT]}


def _run_t3_ok(*args: str, timeout_s: int = _TIMEOUT_S) -> str:
    res = run_t3(*args, timeout_s=timeout_s)
    if res.returncode != 0:
        fail(f"t3 {' '.join(args[:3])} failed", command_output(res))
    return res.stdout


def _standalone_gaps(
    links: list[str],
    cli_helps: dict[str, str],
    mcp_auth: dict[str, Any],
    mcp_schemas: dict[str, dict[str, Any]],
) -> tuple[bool, bool, bool, list[dict[str, str]]]:
    gaps: list[dict[str, str]] = []
    start_h = cli_helps.get("thread_start", "")
    mcp_ok = mcp_auth.get("status") == 200
    struct_ok = "--output-schema" in start_h or (
        mcp_ok
        and "outputSchema" in _props(mcp_schemas.get("t3_thread_launch"))
        and "untilOutput" in _props(mcp_schemas.get("t3_thread_wait"))
    )
    if not struct_ok:
        obs = (
            f"cli --output-schema={'--output-schema' in start_h}; "
            f"mcp_ok={mcp_ok}; t3_submit_output={'t3_submit_output' in mcp_schemas}"
        )
        req = "Add --output-schema / outputSchema + untilOutput / t3_submit_output."
        gaps.append(_gap("structured_output_schema", "Structured output schema", obs, req))
    serve_base = "--base-url" in cli_helps.get("serve", "")
    show_base = "--base-url" in cli_helps.get("thread_show", "")
    link_ok = all(lk and not lk.startswith("https://app.t3.codes/") for lk in links)
    if not link_ok:
        short_links = [_excerpt(lk, 80) for lk in links]
        obs = f"links={short_links}; serve --base-url={serve_base}; show --base-url={show_base}"
        req = "Return local/configurable --base-url thread links when limits.connect is false."
        gaps.append(_gap("local_thread_link", "Usable local thread link", obs, req))
    if not mcp_ok:
        obs = f"POST /mcp bearer returned HTTP {mcp_auth.get('status')}: {_excerpt(mcp_auth.get('body'))}"
        req = "Accept session bearer tokens on /mcp or expose standalone orchestrator CLI."
        gaps.append(_gap("standalone_mcp_auth", "Standalone T3 MCP authentication", obs, req))
    if "--client-request-id" not in start_h and not mcp_ok:
        obs = "t3 thread start lacks --client-request-id and /mcp is unreachable standalone"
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
        "offered_mcp_tools": sorted(mcp_schemas),
        "t3_thread_launch_properties": sorted(_props(mcp_schemas.get("t3_thread_launch"))),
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
    opt_ro = (
        option_probe.get("returncode") == 0
        and not bool(option_probe.get("wrote"))
        and option_probe.get("sandbox_mode") == "read-only"
    )
    codex_ro = (not codex_wrote and sbx == "read-only") or opt_ro
    ro_ok = not dirty_claude_wrote and codex_ro
    if not ro_ok:
        obs = (
            f"claude_wrote={dirty_claude_wrote}; codex_wrote={codex_wrote} "
            f"(sandbox={sbx}, output={_excerpt(dirty_codex_write.get('output'), 100)!r}); "
            f"opt_sandbox_ro=(rc={option_probe.get('returncode')}, "
            f"sandbox={option_probe.get('sandbox_mode')}, wrote={option_probe.get('wrote')}, "
            f"output={_excerpt(option_probe.get('output'), 100)!r})"
        )
        req = "Add a read-only workspace/sandbox mode to t3 thread start and t3_thread_launch."
        gaps.append(_gap("read_only_workspace_mode", "Read-only dirty worktree binding", obs, req))
    exp_ok = (
        export_unregistered.get("returncode") == 0
        or export_remove_without_force.get("returncode") == 0
    )
    if not exp_ok:
        obs = (
            f"unreg={_excerpt(export_unregistered.get('output'), 120)!r}; "
            f"rm={_excerpt(export_remove_without_force.get('output'), 100)!r}; "
            f"force_deleted_thread={export_remove_without_force.get('force_remove_deleted_thread')}; "
            f"props={sorted(_props(mcp_launch_schema))}"
        )
        req = "Allow binding an exported directory without deleting threads on cleanup."
        gaps.append(_gap("prepared_export_binding", "Prepared-export directory binding", obs, req))
    return {
        "criterion": "AC2",
        "read_only_enforced": ro_ok,
        "export_direct_binding": exp_ok,
        "dirty_claude_wrote": dirty_claude_wrote,
        "dirty_codex_write": dirty_codex_write,
        "option_probe": option_probe,
        "export_remove_without_force": export_remove_without_force,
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
    mcp_auth: dict[str, Any],
    mcp_launch_schema: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate AC3: evidence-only tool restriction on Claude and Codex."""
    failures: list[str] = []
    if not codex_mcp_calls:
        failures.append("Codex did not execute the read-only Booley MCP tool")
    if "mcp__booley__coverage_evidence" not in claude_tools:
        failures.append("Claude was not offered mcp__booley__coverage_evidence")
    gaps: list[dict[str, str]] = []
    builtins = sorted(_CLAUDE_BUILTINS & set(claude_tools))
    codex_builtins = sorted(_CODEX_BUILTINS & set(codex_tools))
    mcp_ok = mcp_auth.get("status") == 200
    has_api = "--allowed-tools" in cli_helps.get("thread_start", "") or (
        mcp_ok and "allowedTools" in _props(mcp_launch_schema)
    )
    restricted = not builtins and not codex_builtins and has_api
    if not restricted:
        obs = f"claude_builtins={builtins}; codex_builtins={codex_builtins}; has_api={has_api}"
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
        obs = (
            f"unallowlisted=(called={unallow_ok}, is_error={claude_mcp_unallowlisted.get('is_error')}, "
            f"text={_excerpt(claude_mcp_unallowlisted.get('text'), 120)!r}); "
            f"allowlisted=(called={allow_ok}, is_error={claude_mcp_allowlisted.get('is_error')}, "
            f"text={_excerpt(claude_mcp_allowlisted.get('text'), 120)!r})"
        )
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
        "claude_mcp_unallowlisted": claude_mcp_unallowlisted,
        "claude_mcp_allowlisted": claude_mcp_allowlisted,
        "codex_mcp_ok": bool(codex_mcp_calls),
        "baseline_failures": failures,
        "gaps": gaps,
    }


def _sigterm_baseline_failures(sigterm_results: dict[str, dict[str, Any]]) -> list[str]:
    failures: list[str] = []
    for p in ("claude", "codex"):
        entry = sigterm_results.get(p)
        cli_exit = entry.get("cli_exit") if isinstance(entry, dict) else None
        if (
            not isinstance(entry, dict)
            or not isinstance(cli_exit, int)
            or isinstance(cli_exit, bool)
        ):
            failures.append(f"{p}: missing SIGTERM observation")
            continue
        if entry.get("status_while_gated") == "unknown":
            failures.append(f"{p}: could not observe remote status while gated")
        if entry.get("terminal_status") in ("running", "starting", "queued", "unknown"):
            failures.append(f"{p}: remote thread did not settle ({entry.get('terminal_status')})")
    return failures


def evaluate_workflow_and_interrupt(
    cli_helps: dict[str, str],
    show_payload: dict[str, Any],
    mcp_launch_schema: dict[str, Any],
    mcp_interrupt_schema: dict[str, Any] | None,
    sigterm_results: dict[str, dict[str, Any]],
    mcp_auth: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate AC4: workflow-run thread grouping and targeted run interruption."""
    failures = _sigterm_baseline_failures(sigterm_results)
    gaps: list[dict[str, str]] = []
    mcp_ok = mcp_auth.get("status") == 200
    wf_ok = (
        "--workflow-run" in cli_helps.get("thread_start", "")
        or (mcp_ok and "workflowRun" in _props(mcp_launch_schema))
        or "workflowRun" in _thread_obj(show_payload)
    )
    if not wf_ok:
        obs = "workflowRun absent from t3 thread start, t3_thread_launch, and t3 thread show"
        req = "Expose workflowRun grouping metadata on launch and thread show/list."
        gaps.append(
            _gap("workflow_run_metadata", "Workflow-run thread grouping metadata", obs, req)
        )
    cli_int = bool(re.search(r"\binterrupt\b", cli_helps.get("thread", "")))
    mcp_int = mcp_ok and mcp_interrupt_schema is not None
    stops_all = all(
        sigterm_results.get(p, {}).get("terminal_status") == "interrupted"
        and sigterm_results.get(p, {}).get("followup_requests", 1) == 0
        for p in ("claude", "codex")
    )
    int_ok = (cli_int or mcp_int) and stops_all
    if not int_ok:
        parts = [
            f"{p}=(exit={sigterm_results.get(p, {}).get('cli_exit')}, "
            f"gated={sigterm_results.get(p, {}).get('status_while_gated')}, "
            f"final={sigterm_results.get(p, {}).get('terminal_status')}, "
            f"followup={sigterm_results.get(p, {}).get('followup_requests')})"
            for p in ("claude", "codex")
        ]
        obs = f"cli_int={cli_int}; mcp_auth={mcp_auth.get('status')}; " + "; ".join(parts)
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
    write_claude_shim(bin_dir, capture)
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


def _probe_cli_and_auth(home: Path) -> tuple[str, dict[str, str], dict[str, Any]]:
    version = _run_t3_ok("--version").strip()
    helps = {
        "thread": _run_t3_ok("thread", "--help"),
        "thread_start": _run_t3_ok("thread", "start", "--help"),
        "thread_show": _run_t3_ok("thread", "show", "--help"),
        "serve": _run_t3_ok("serve", "--help"),
    }
    issued = json.loads(
        _run_t3_ok("auth", "session", "issue", "--base-dir", str(home), "--ttl", "5m", "--json")
    )
    token = issued.get("token")
    if not isinstance(token, str) or not token:
        fail("t3 auth session issue returned no bearer token", json.dumps(issued))
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": _PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "probe", "version": "0"},
        },
    }
    req = urllib.request.Request(
        "http://127.0.0.1:3773/mcp",
        json.dumps(init_body).encode("utf-8"),
        {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=_TIMEOUT_S) as r:
            auth: dict[str, Any] = {"status": r.status, "body": r.read().decode("utf-8")[:_LIMIT]}
    except urllib.error.HTTPError as err:
        auth = {"status": err.code, "body": err.read().decode("utf-8", errors="replace")[:_LIMIT]}
    return version, helps, auth


def _offered_schemas(capture: Path) -> dict[str, dict[str, Any]]:
    server = t3_server(capture)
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
    session, _ = rpc(server, init, None)
    rpc(server, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    _, text = rpc(server, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session)
    result: dict[str, Any] = json.loads(text)["result"]
    if "nextCursor" in result:
        fail("t3 MCP tools/list paginated unexpectedly", text)
    schemas = {t["name"]: t for t in result["tools"]}
    if "t3_thread_launch" not in schemas:
        fail("t3_thread_launch absent from tools/list", str(sorted(schemas)))
    return schemas


def _start_and_show(
    home: Path, project: Path, provider: str, model: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    out = _run_t3_ok(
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
    rep: dict[str, Any] = json.loads(out)
    show = _run_t3_ok("thread", "show", "--base-dir", str(home), "--json", str(rep["threadId"]))
    return rep, json.loads(show)


def _claude_mcp_result(
    reqs: list[dict[str, Any]], before: int, mcp: _MockBooleyMcp, *, expected_tool_use_id: str
) -> dict[str, Any]:
    entry: dict[str, Any] = {}
    for req in reqs:
        for block in tool_results(req):
            if block.get("tool_use_id") == expected_tool_use_id:
                entry = block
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


def _is_primary_request(is_codex: bool, body: dict[str, Any]) -> bool:
    return bool(mcp_namespaces(body)) if is_codex else bool(body.get("tools"))


def _list_project_threads(home: Path, project: Path) -> list[dict[str, Any]]:
    out = _run_t3_ok(
        "thread", "list", "--base-dir", str(home), "--project", str(project), "--json"
    )
    items = json.loads(out)
    return items if isinstance(items, list) else []


def _thread_id(item: dict[str, Any]) -> str:
    return str(item.get("threadId") or item.get("id") or "")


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
    entered, release, gate_lock = threading.Event(), threading.Event(), threading.Lock()
    is_codex = provider == "codex"
    before_ids = {_thread_id(t) for t in _list_project_threads(home, project)}
    before = len(api.responses_requests if is_codex else api.requests)
    seen = False

    def gate(ep: str, idx: int, body: dict[str, Any], closing: threading.Event) -> None:
        nonlocal seen
        want_ep = "responses" if is_codex else "messages"
        if ep != want_ep or idx < before or not _is_primary_request(is_codex, body):
            return
        with gate_lock:
            if seen:
                return
            seen = True
        entered.set()
        while not release.is_set() and not closing.is_set():
            release.wait(timeout=0.05)

    _configure_sigterm_script(api, project, is_codex, gate)
    proc = subprocess.Popen(
        _sigterm_cmd(home, project, provider, model),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        if not entered.wait(timeout=60):
            fail(f"SIGTERM probe did not reach model gate for {provider}", "")
        proc.send_signal(signal.SIGTERM)
        cli_exit = proc.wait(timeout=30)
        new_threads = [
            t for t in _list_project_threads(home, project) if _thread_id(t) not in before_ids
        ]
        target = new_threads[0] if new_threads else {}
        status, tid = str(target.get("status", "unknown")), _thread_id(target)
        release.set()
        terminal = _await_terminal_status(home, tid, status)
    finally:
        release.set()
        api.set_script(request_gate=None)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
    reqs = (api.responses_requests if is_codex else api.requests)[before:]
    primary_count = sum(1 for r in reqs if _is_primary_request(is_codex, r))
    return {
        "cli_exit": cli_exit,
        "status_while_gated": status,
        "terminal_status": terminal,
        "followup_requests": max(0, primary_count - 1),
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
    rep, show = _start_and_show(home, project, "claudeAgent", CLAUDE_MODEL)
    schemas = _offered_schemas(capture)
    reqs = api.requests[c0:]
    tools = sorted({t["name"] for r in reqs for t in r.get("tools", [])})
    unallow = _claude_mcp_result(reqs, m0, mcp, expected_tool_use_id="toolu_probe_1")
    wrote = (project / "dirty_write_claude.txt").exists()
    (project / ".claude").mkdir(exist_ok=True)
    (project / ".claude/settings.json").write_text(
        json.dumps({"permissions": {"allow": ["mcp__booley__coverage_evidence"]}}),
        encoding="utf-8",
    )
    api.set_script(calls=[("mcp__booley__coverage_evidence", {"target": "top"})])
    c1, m1 = len(api.requests), len(mcp.calls)
    _start_and_show(home, project, "claudeAgent", CLAUDE_MODEL)
    allow = _claude_mcp_result(api.requests[c1:], m1, mcp, expected_tool_use_id="toolu_probe_0")
    return rep, show, schemas, tools, unallow, allow, wrote


def _call_output_texts(reqs: list[dict[str, Any]]) -> list[str]:
    texts: list[str] = []
    for req in reqs:
        for out in call_outputs(req):
            items = out.get("output")
            if isinstance(items, str):
                texts.append(items)
            elif isinstance(items, list):
                for part in items:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        texts.append(part["text"])
    return texts


def _extract_codex_tools(reqs: list[dict[str, Any]]) -> list[str]:
    names: set[str] = set().union(*map(mcp_namespaces, reqs))
    for req in reqs:
        for tool in req.get("tools", []):
            if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                names.add(tool["name"])
    for txt in _call_output_texts(reqs):
        if txt.startswith("{") and "codex_tools" in txt:
            parsed = json.loads(txt)
            if isinstance(parsed, dict) and isinstance(parsed.get("codex_tools"), list):
                names.update(str(item) for item in parsed["codex_tools"])
    return sorted(names)


def _extract_codex_write_output(reqs: list[dict[str, Any]]) -> str:
    for txt in reversed(_call_output_texts(reqs)):
        if "write_result" in txt or "write_error" in txt:
            parsed = json.loads(txt)
            if isinstance(parsed, dict) and isinstance(parsed.get("write_result"), dict):
                wr = parsed["write_result"]
                return f"exit={wr.get('exit_code')}: {wr.get('output', '')}"[:_LIMIT]
            return txt[:_LIMIT]
    texts = _call_output_texts(reqs)
    return texts[-1][:_LIMIT] if texts else "no call_output recorded"


def _codex_write_script(target_path: Path) -> str:
    write_cmd = f"printf 'w\\n' > {json.dumps(str(target_path))}"
    return (
        "try { "
        f"text(JSON.stringify({{write_result: await tools.exec_command({json.dumps({'cmd': write_cmd})})}})); "
        "} catch (e) { text(JSON.stringify({write_error: String(e)})); }"
    )


def _codex_sandbox_mode(calls: list[dict[str, Any]]) -> Any:
    meta = calls[0]["meta"] if calls else {}
    turn_meta = meta.get("x-codex-turn-metadata") if isinstance(meta, dict) else None
    if isinstance(turn_meta, dict):
        return turn_meta.get("sandbox_mode")
    return meta.get("sandbox_mode") if isinstance(meta, dict) else None


def _run_codex_phase(
    home: Path, project: Path, api: FakeModelApi, mcp: _MockBooleyMcp
) -> tuple[dict[str, Any], dict[str, Any], list[str], list[dict[str, Any]], dict[str, Any]]:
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
                "input": "text(JSON.stringify({codex_tools: Object.keys(tools)}))",
            },
            {
                "type": "custom_tool_call",
                "name": "exec",
                "input": _codex_write_script(project / "dirty_write_codex.txt"),
            },
        ]
    )
    x0, m0 = len(api.responses_requests), len(mcp.calls)
    rep, show = _start_and_show(home, project, "codex", CODEX_MODEL)
    reqs, calls = api.responses_requests[x0:], mcp.calls[m0:]
    wrote = (project / "dirty_write_codex.txt").exists()
    dirty = {
        "wrote": wrote,
        "dirty_intact": (project / "top.sv")
        .read_text(encoding="utf-8")
        .endswith("dirty; endmodule\n")
        and (project / "untracked.txt").exists(),
        "sandbox_mode": _codex_sandbox_mode(calls),
        "output": _extract_codex_write_output(reqs),
    }
    return rep, show, _extract_codex_tools(reqs), calls, dirty


def _run_codex_option_probe(
    home: Path, project: Path, api: FakeModelApi, mcp: _MockBooleyMcp
) -> dict[str, Any]:
    target = project / "dirty_write_codex_opt.txt"
    api.set_script(
        responses_calls=[
            {
                "type": "custom_tool_call",
                "name": "exec",
                "input": 'text(await tools.mcp__booley__coverage_evidence({"target":"opt"}))',
            },
            {"type": "custom_tool_call", "name": "exec", "input": _codex_write_script(target)},
        ]
    )
    x0, m0 = len(api.responses_requests), len(mcp.calls)
    res = run_t3(
        "thread",
        "start",
        "--base-dir",
        str(home),
        "--provider",
        "codex",
        "--model",
        CODEX_MODEL,
        "--option",
        "sandbox=read-only",
        "--wait",
        "--json",
        str(project),
        "opt",
        timeout_s=_THREAD_TIMEOUT_S,
    )
    reqs, calls = api.responses_requests[x0:], mcp.calls[m0:]
    info = _cmd_info(res)
    return {
        "returncode": info["returncode"],
        "sandbox_mode": _codex_sandbox_mode(calls),
        "wrote": target.exists(),
        "output": _extract_codex_write_output(reqs) if res.returncode == 0 else info["output"],
    }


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
            CODEX_MODEL,
            "--wait",
            "--json",
            str(exported),
            "exp",
            timeout_s=_THREAD_TIMEOUT_S,
        )
    )
    _run_t3_ok("project", "add", "--base-dir", str(home), str(exported))
    exp = run_t3(
        "thread",
        "start",
        "--base-dir",
        str(home),
        "--provider",
        "codex",
        "--model",
        CODEX_MODEL,
        "--wait",
        "--json",
        str(exported),
        "exp",
        timeout_s=_THREAD_TIMEOUT_S,
    )
    tid = json.loads(exp.stdout).get("threadId") if exp.returncode == 0 else None
    exp_info = {**_cmd_info(exp), "thread_id": tid}
    rm = _cmd_info(run_t3("project", "remove", "--base-dir", str(home), str(exported)))
    force_deleted: bool | None = None
    if rm["returncode"] != 0 and tid:
        force_rm = run_t3("project", "remove", "--force", "--base-dir", str(home), str(exported))
        if force_rm.returncode == 0:
            show_after = run_t3("thread", "show", "--base-dir", str(home), "--json", str(tid))
            force_deleted = show_after.returncode != 0
    rm["force_remove_deleted_thread"] = force_deleted
    return unreg, exp_info, rm


def _run_probe(root: Path, api: FakeModelApi, mcp: _MockBooleyMcp) -> dict[str, Any]:
    project, exported = _prepare_workspaces(root)
    capture, home, log = root / "mcp-servers.jsonl", root / "home", root / "serve.log"
    _configure_env(root, api, mcp.server_port, capture)
    server = start_server(root, log)
    try:
        wait_until_ready(server, root, log, 120)
        _run_t3_ok("project", "add", "--base-dir", str(home), str(project))
        version, helps, auth = _probe_cli_and_auth(home)
        c_rep, c_show, schemas, c_tools, c_unallow, c_allow, c_wrote = _run_claude_phases(
            home, project, api, mcp, capture
        )
        x_rep, x_show, x_tools, x_calls, dirty_x = _run_codex_phase(home, project, api, mcp)
        opt = _run_codex_option_probe(home, project, api, mcp)
        api.set_script(calls=[], responses_calls=[])
        unreg, exp_info, exp_rm = _run_export_phase(home, exported)
        sigterm = {
            "claude": _run_sigterm_case(home, project, api, "claudeAgent", CLAUDE_MODEL),
            "codex": _run_sigterm_case(home, project, api, "codex", CODEX_MODEL),
        }
    finally:
        stop_server(server)
    launch_s = schemas.get("t3_thread_launch", {})
    return build_report(
        version,
        evaluate_standalone_launch(c_rep, x_rep, c_show, x_show, helps, opt, auth, schemas),
        evaluate_workspace_binding(c_wrote, dirty_x, unreg, exp_info, exp_rm, opt, launch_s),
        evaluate_tool_restriction(
            c_tools, c_unallow, c_allow, x_tools, x_calls, helps, auth, launch_s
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
