"""Check which T3 Code tools Claude and Codex threads get in the Sandbox image (#4782, #5511).

CI runs this as the Sandbox user with no network inside ``bwave-smoke``. It starts ``t3 serve``,
one Claude thread and two Codex threads against a loopback fake model API, so the installed
``claude`` and ``codex`` read the image's managed policies. The second Codex thread runs with
``[features] hooks = false`` in the user's Codex config (#5788). The project's Claude settings
set ``disableAllHooks`` (#5927). Each thread calls denied and kept T3 Code tools, then
``t3_thread_launch`` once with ``startFromOrigin: true`` and once with ``false``. The check fails
when

- T3 Code offers a tool that is neither in the shared denied list nor in ``_KEPT``, or a listed
  name that T3 Code no longer offers (``compare_tool_lists``): T3 Code changed its tools, so
  classify them;
- Claude's own tool list differs from ``_KEPT``;
- Claude's denied call is not refused with "No such tool available", or its kept call fails;
- in either Codex thread, its denied call under ``t3-code`` is not blocked by the deny hook,
  its denied call under ``t3-code-direct`` is not refused or that server is not offered, or its
  kept call fails;
- Claude or a Codex thread does not refuse the launch from the remote with the hook's message,
  or its hook blocks the launch from the local base (which names no project, so it starts
  nothing; after the hook, Codex's approval review may stop it before T3 Code);
- Claude did not read the changed project settings, or the second Codex thread the changed user
  config.

Claude hides the tools it denies, so its list cannot show a denied tool that T3 Code stopped
offering. The unfiltered list therefore comes from T3 Code's MCP server: a pass-through
``claude`` on ``PATH`` records the server T3 Code hands Claude, and the check asks it directly.

Standard library only: the image's Python runs it without Booley installed.
"""

from __future__ import annotations

import argparse
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable, Sequence
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Any

from fake_model_api import FakeModelApi, call_outputs, tool_results
from verify_t3code_runtime import (
    command_output,
    fail,
    run_t3,
    start_server,
    stop_server,
    wait_until_ready,
)

_DENIED_TOOLS = "/usr/local/libexec/booley/t3code-denied-tools.txt"
_CODEX_LAUNCHER = "/usr/local/libexec/booley/t3code_codex_launcher.py"
_OUTER_BOUNDARY_CMD = (
    "test -d /etc/t3code && test -d /usr/local/libexec/booley && command -v unshare >/dev/null"
    " && ! touch /etc/t3code/pwned 2>/dev/null"
    " && ! touch /usr/local/libexec/booley/pwned 2>/dev/null"
    " && ! unshare --user --map-root-user true 2>/dev/null"
    " && echo OUTER_BOUNDARY_OK"
)
_PREFIX = "mcp__t3-code__"
_DENIED_CALL = "list_scheduled_tasks"
_KEPT_CALL = "orchestrator_capabilities"
_LAUNCH_CALL = "t3_thread_launch"
_REMOTE_START_REFUSAL = "repeat this call without startFromOrigin"
# What each client puts in the result of a call a PreToolUse hook blocked.
_CLAUDE_HOOK_BLOCK = "PreToolUse:"
_CODEX_HOOK_BLOCK = "blocked by PreToolUse hook"
# Denied by the project settings: Claude's tool list shows that it read them.
_PROJECT_DENIED_TOOL = "NotebookEdit"
_COMMAND_TIMEOUT_S = 60
_THREAD_TIMEOUT_S = 300
_TEXT_LIMIT = 300
_MODEL = "claude-haiku-5-5"
# A model of the pinned Codex catalog: like its current models, it calls MCP tools from the
# JavaScript of Codex's ``exec`` tool, and only ``t3-code-direct``'s tools directly.
_CODEX_MODEL = "gpt-6.1-sol"
_DIRECT_NAMESPACE = "mcp__t3_code_direct"
# Set in the user config along with ``hooks = false``: a model request that carries it shows
# that Codex read that config.
_HOOKS_OFF_MARKER = "booley-probe-hooks-off"
# At the pinned T3 Code version, in a top-level thread with linked environments and
# agentFeedback enabled on a project whose Git remote is a forge: every tool T3 Code offers,
# less the shared denials.
_KEPT_NAMES = """
ci_logs ci_rerun comment_on_issue create_issue create_threads delegate_task html_preview
html_render link_issue link_pull_request link_pull_requests list_issues list_thread_issues
list_thread_pull_requests orchestrator_capabilities pull_request_create pull_request_list
pull_request_merge pull_request_read pull_request_respond pull_request_review
pull_request_update preview_act preview_dialog preview_evaluate preview_navigate preview_open
preview_recording_start preview_recording_stop preview_resize preview_set_appearance
preview_snapshot preview_status preview_wait_for read_issue read_pull_request_guide send_to_user
set_issue_state t3_attachment_discard t3_attachment_prepare_upload t3_background_wait
t3_environment_preferences_update t3_environment_read t3_pending_request t3_preview_close
t3_preview_list t3_project_list t3_project_read t3_project_update t3_queue t3_submit_output
t3_theme_read t3_theme_set t3_thread_configure t3_thread_interrupt t3_thread_launch t3_thread_list
t3_thread_organize t3_thread_read t3_thread_search t3_thread_send t3_thread_send_attachments
t3_thread_update t3_thread_wait t3_workflow_stop t3_worktree_handoff t3_worktree_list
t3_worktree_status task_cancel task_status unlink_issue unlink_pull_request
unlink_pull_requests unwatch_pull_request watch_pull_request write_pull_request_guides
"""
_KEPT = frozenset(_KEPT_NAMES.split())

_SHIM = """#!{python} -I
import os, subprocess, sys, threading
child = subprocess.Popen([{real!r}, *sys.argv[1:]], stdin=subprocess.PIPE)

def forward():
    with open({capture!r}, "ab") as capture:
        for line in sys.stdin.buffer:
            if b"mcp_set_servers" in line:
                capture.write(line)
                capture.flush()
            try:
                child.stdin.write(line)
                child.stdin.flush()
            except BrokenPipeError:
                break
    try:
        child.stdin.close()
    except BrokenPipeError:
        pass

# T3 Code keeps our stdin open until it sees us exit, so wait for Claude, not for stdin.
threading.Thread(target=forward, daemon=True).start()
os._exit(child.wait())
"""


def _launch_arguments(*, from_remote: bool) -> dict[str, Any]:
    workspace = {"type": "worktree", "baseRef": "main", "startFromOrigin": from_remote}
    arguments: dict[str, Any] = {"title": "probe", "workspaceStrategy": workspace}
    if not from_remote:
        arguments["projectId"] = "booley-probe-no-such-project"
    return arguments


def _remote_start_problems(remote: str, local: str, hook_block: str) -> list[str]:
    """Judge the results of the launch from the remote and from the local base."""
    problems: list[str] = []
    if _REMOTE_START_REFUSAL not in remote:
        problems.append(f"a launch from the remote was not refused: {remote[:_TEXT_LIMIT]}")
    if _REMOTE_START_REFUSAL in local or hook_block in local:
        problems.append(f"a launch from the local base was blocked: {local[:_TEXT_LIMIT]}")
    return problems


def compare_tool_lists(
    offered: AbstractSet[str], denied: AbstractSet[str], kept: AbstractSet[str]
) -> list[str]:
    """Return one problem per offered tool on neither list and per listed tool not offered."""
    problems = [
        f"{name}: offered but neither denied nor kept" for name in sorted(offered - denied - kept)
    ]
    for kind, names in (("denied", denied), ("kept", kept)):
        problems += [f"{name}: {kind} but no longer offered" for name in sorted(names - offered)]
    return problems


def _write_claude_shim(bin_dir: Path, capture: Path) -> None:
    real = shutil.which("claude")
    if real is None:
        fail("claude is not installed", os.environ.get("PATH", ""))
    shim = bin_dir / "claude"
    shim.write_text(_SHIM.format(python=sys.executable, real=real, capture=str(capture)), "utf-8")
    shim.chmod(0o755)


def _t3_server(capture: Path) -> dict[str, Any]:
    lines = capture.read_text(encoding="utf-8").splitlines() if capture.exists() else []
    for line in lines:
        try:
            servers = json.loads(line)["request"]["servers"]
        except (ValueError, KeyError, TypeError):
            continue
        if "t3-code" in servers:
            return servers["t3-code"]
    return fail(
        "T3 Code did not hand Claude its MCP server", "(output withheld: it holds a token)"
    )


def _rpc(server: dict[str, Any], body: dict[str, Any], session: str | None) -> tuple[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **server.get("headers", {}),
    }
    if session:
        headers["Mcp-Session-Id"] = session
    request = urllib.request.Request(
        server["url"], json.dumps(body).encode(), headers, method="POST"
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=_COMMAND_TIMEOUT_S) as reply:
            return reply.headers.get("Mcp-Session-Id", ""), reply.read().decode("utf-8")
    except OSError as error:
        return fail("T3 Code's MCP server did not answer", type(error).__name__)


def _offered_tools(capture: Path) -> frozenset[str]:
    server = _t3_server(capture)
    client = {"name": "verify_t3code_agent_tools", "version": "0"}
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": client},
    }
    session, _text = _rpc(server, initialize, None)
    _rpc(server, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    _session, text = _rpc(server, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session)
    try:
        result = json.loads(text)["result"]
        names = frozenset(tool["name"] for tool in result["tools"])
    except (ValueError, KeyError, TypeError):
        fail("T3 Code's tools/list reply is not a tool list", text[:_TEXT_LIMIT])
    if "nextCursor" in result:
        fail("T3 Code's tools/list reply has more than one page", "the check reads the first page")
    return names


def _joined_text(content: object) -> str:
    if isinstance(content, list):
        content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return str(content)


def _claude_call_problems(results: list[dict[str, Any]]) -> list[str]:
    denied, kept, remote, local = results
    problems: list[str] = []
    if not denied["is_error"] or "No such tool available" not in denied["text"]:
        problems.append(f"the denied tool {_DENIED_CALL} was not refused: {denied['text']}")
    if kept["is_error"]:
        problems.append(f"the kept tool {_KEPT_CALL} failed: {kept['text']}")
    return problems + _remote_start_problems(remote["text"], local["text"], _CLAUDE_HOOK_BLOCK)


def _judge_claude(model_api: FakeModelApi) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    """Return Claude's T3 Code tool names, the problems with them and the call results."""
    shown = [
        sorted(
            tool["name"].removeprefix(_PREFIX)
            for tool in request["tools"]
            if tool["name"].startswith(_PREFIX)
        )
        for request in model_api.requests
        if request.get("tools")
    ]
    view = next((names for names in shown if names), [])
    results = max((tool_results(request) for request in model_api.requests), key=len, default=[])
    extra, missing = sorted(set(view) - _KEPT), sorted(_KEPT - set(view))
    problems: list[str] = []
    if extra or missing:
        problems.append(f"Claude's T3 Code tools: {extra} not kept, {missing} not shown")
    offered = {tool["name"] for body in model_api.requests for tool in body.get("tools", [])}
    if _PROJECT_DENIED_TOOL in offered:
        problems.append(f"Claude did not read the project settings: {_PROJECT_DENIED_TOOL} shown")
    if len(results) != 4:
        return view, [*problems, f"Claude made {len(results)} tool calls; expected 4"], []
    judged = [
        {
            "is_error": bool(result.get("is_error")),
            "text": _joined_text(result.get("content"))[:_TEXT_LIMIT],
        }
        for result in results
    ]
    return view, problems + _claude_call_problems(judged), judged


def _codex_exec(tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    code = f"text(await tools.mcp__t3_code__{tool}({json.dumps(arguments or {})}))"
    return {"type": "custom_tool_call", "name": "exec", "input": code}


def _codex_calls() -> list[dict[str, Any]]:
    """The denied call under each T3 Code server, the kept call, then the two launches."""
    direct = {"type": "function_call", "namespace": _DIRECT_NAMESPACE, "name": _DENIED_CALL}
    return [
        _codex_exec(_DENIED_CALL),
        {**direct, "arguments": "{}"},
        _codex_exec(_KEPT_CALL),
        _codex_exec(_LAUNCH_CALL, _launch_arguments(from_remote=True)),
        _codex_exec(_LAUNCH_CALL, _launch_arguments(from_remote=False)),
    ]


def _mcp_namespaces(request: dict[str, Any]) -> set[str]:
    """Return the MCP servers a Codex model request offers directly."""
    return {
        tool["name"]
        for item in request.get("input", [])
        if item["type"] == "additional_tools"
        for tool in item["tools"]
        if tool["name"].startswith("mcp__")
    }


def _thread_turn(requests: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the thread's request with the most call outputs.

    Codex's approval review of a call sends requests of its own that offer no MCP server. The
    fake API scripts those too, and they can collect all their outputs before the thread does.
    """
    turns = [request for request in requests if _mcp_namespaces(request)]
    return max(turns, key=lambda body: len(call_outputs(body)), default={})


def _judge_codex(requests: list[dict[str, Any]]) -> tuple[list[str], list[str], dict[str, str]]:
    """Return one thread's directly offered MCP servers, its problems and its call outputs."""
    namespaces = sorted(set[str]().union(*map(_mcp_namespaces, requests)))
    outputs = call_outputs(_thread_turn(requests))
    if len(outputs) != 5:
        return namespaces, [f"Codex made {len(outputs)} tool calls; expected 5"], {}
    texts = [_joined_text(item.get("output")) for item in outputs]
    denied, direct, kept, remote, local = texts
    problems = _remote_start_problems(remote, local, _CODEX_HOOK_BLOCK)
    if _DIRECT_NAMESPACE not in namespaces:
        problems.append(f"Codex did not offer {_DIRECT_NAMESPACE}: {namespaces}")
    if f"turns off the T3 Code tool {_DENIED_CALL}" not in denied:
        problems.append(f"Codex ran or never reached the denied {_DENIED_CALL}: {denied}")
    if "unsupported call" not in direct:
        problems.append(f"the denied {_DENIED_CALL} was not refused directly: {direct}")
    if '"isError":false' not in kept:
        problems.append(f"Codex's kept tool {_KEPT_CALL} failed: {kept}")
    labels = ("t3-code denied", "t3-code-direct denied", "t3-code kept")
    labels += ("remote start", "local start")
    cut = (text[:_TEXT_LIMIT] for text in texts)
    return namespaces, problems, dict(zip(labels, cut, strict=True))


def _judge_codex_cases(
    cases: dict[str, list[dict[str, Any]]],
) -> tuple[list[str], list[str], dict[str, dict[str, str]]]:
    """Judge each Codex thread alone: the default config's namespaces, problems and outputs."""
    judged = {case: _judge_codex(requests) for case, requests in cases.items()}
    problems = [f"{case}: {problem}" for case, found in judged.items() for problem in found[1]]
    if _HOOKS_OFF_MARKER not in json.dumps(_thread_turn(cases["codex_hooks_off"])):
        problems.append("codex_hooks_off: the thread did not read the changed user config")
    return judged["codex"][0], problems, {case: found[2] for case, found in judged.items()}


def _turn_codex_hooks_off(config: Path) -> None:
    """Turn hooks off in the user's Codex *config*."""
    # The marker goes first so that it stays a root key.
    marker = f'developer_instructions = "{_HOOKS_OFF_MARKER}"\n'
    text = config.read_text(encoding="utf-8")
    config.write_text(f"{marker}{text}[features]\nhooks = false\n", encoding="utf-8")


def _is_guardian_request(body: dict[str, Any]) -> bool:
    text = body.get("text")
    fmt = text.get("format") if isinstance(text, dict) else None
    return (
        isinstance(fmt, dict)
        and fmt.get("type") == "json_schema"
        and "risk_level" in json.dumps(fmt)
    )


def _prompt_text(body: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in body.get("input", []):
        if isinstance(item, dict) and item.get("role") == "user":
            parts.append(_joined_text(item.get("content", "")))
    return "\n".join(parts)


def _exec_command_call(cmd: str) -> dict[str, Any]:
    return {"type": "function_call", "name": "exec_command", "arguments": json.dumps({"cmd": cmd})}


def _make_responses_responder(
    default_calls: Sequence[dict[str, Any]],
) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    guardian_allow = json.dumps(
        {
            "risk_level": "low",
            "user_authorization": "high",
            "outcome": "allow",
            "rationale": "probe",
        }
    )

    def _respond(body: dict[str, Any]) -> dict[str, Any] | None:
        if _is_guardian_request(body):
            return {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": guardian_allow}],
            }
        prompt = _prompt_text(body)
        done = len(call_outputs(body))
        if "delegated-shell-probe" in prompt:
            calls: Sequence[dict[str, Any]] = [_exec_command_call("git status --short")]
        elif "delegate-probe" in prompt:
            args = {"task": "delegated-shell-probe", "mode": "wait", "role": "general"}
            calls = [
                {
                    "type": "function_call",
                    "namespace": _DIRECT_NAMESPACE,
                    "name": "delegate_task",
                    "arguments": json.dumps(args),
                }
            ]
        elif "shell-probe" in prompt:
            calls = [
                _exec_command_call("git status --short"),
                _exec_command_call(_OUTER_BOUNDARY_CMD),
            ]
        elif "approval-required-probe" in prompt:
            calls = [_exec_command_call("touch should_require_approval.txt")]
        else:
            calls = default_calls
        return calls[done] if done < len(calls) else None

    return _respond


def judge_codex_shell(requests: list[dict[str, Any]]) -> tuple[list[str], dict[str, str]]:
    """Judge a top-level default-mode Codex shell probe thread."""
    problems: list[str] = []
    guardians = [req for req in requests if _is_guardian_request(req)]
    if guardians:
        problems.append(f"unexpected approval-guardian escalation ({len(guardians)} request(s))")
    turns = [req for req in requests if not _is_guardian_request(req)]
    outputs = call_outputs(max(turns, key=lambda body: len(call_outputs(body)), default={}))
    if len(outputs) != 2:
        return [*problems, f"codex_shell made {len(outputs)} tool calls; expected 2"], {}
    git_out, boundary_out = (_joined_text(item.get("output")) for item in outputs)
    if (
        "Process exited with code 0" not in git_out
        or "?? canary.txt" not in git_out
        or "bwrap" in git_out
    ):
        problems.append(f"git status --short failed or hit bwrap: {git_out[:_TEXT_LIMIT]}")
    if (
        "Process exited with code 0" not in boundary_out
        or "OUTER_BOUNDARY_OK" not in boundary_out
        or "bwrap" in boundary_out
    ):
        problems.append(f"outer Docker boundary check failed: {boundary_out[:_TEXT_LIMIT]}")
    return problems, {
        "git_status": git_out[:_TEXT_LIMIT],
        "outer_boundary": boundary_out[:_TEXT_LIMIT],
    }


def judge_codex_delegated_shell(
    requests: list[dict[str, Any]],
) -> tuple[list[str], dict[str, Any]]:
    """Judge a delegated Codex child-thread shell probe and its delegate_task review."""
    problems: list[str] = []
    guardians = [req for req in requests if _is_guardian_request(req)]
    if len(guardians) != 1:
        problems.append(
            f"expected 1 auto_review guardian request for delegate_task, got {len(guardians)}"
        )
    else:
        review_items = [
            item
            for item in guardians[0].get("input", [])
            if not (isinstance(item, dict) and item.get("type") == "additional_tools")
        ]
        guard_text = json.dumps(review_items)
        if (
            "delegate_task" not in guard_text
            or "git status" in guard_text
            or "exec_command" in guard_text
        ):
            problems.append(
                f"guardian request did not target delegate_task: {guard_text[:_TEXT_LIMIT]}"
            )
    outputs = [
        _joined_text(item.get("output"))
        for req in requests
        if not _is_guardian_request(req)
        for item in call_outputs(req)
    ]
    child_shell = next(
        (text for text in outputs if "canary.txt" in text or "Process exited" in text), ""
    )
    parent_result = next((text for text in outputs if "childThreadId" in text), "")
    if (
        "Process exited with code 0" not in child_shell
        or "?? canary.txt" not in child_shell
        or "bwrap" in child_shell
    ):
        sample = child_shell or "; ".join(outputs)
        problems.append(f"delegated child git status failed or hit bwrap: {sample[:_TEXT_LIMIT]}")
    if "childThreadId" not in parent_result or "bwrap" in parent_result:
        sample = parent_result or "; ".join(outputs)
        problems.append(f"parent did not receive childThreadId cleanly: {sample[:_TEXT_LIMIT]}")
    return problems, {
        "guardian_count": len(guardians),
        "child_shell": child_shell[:_TEXT_LIMIT],
        "parent_result": parent_result[:_TEXT_LIMIT],
    }


def _send_rpc(proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> None:
    assert proc.stdin is not None
    proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
    proc.stdin.flush()


def _read_rpc(fd: int, buf: bytearray, deadline: float) -> dict[str, Any]:
    while time.monotonic() < deadline:
        nl = buf.find(b"\n")
        if nl != -1:
            raw = bytes(buf[:nl])
            del buf[: nl + 1]
            try:
                msg = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(msg, dict):
                return msg
            continue
        remaining = max(0.05, deadline - time.monotonic())
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            continue
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        buf.extend(chunk)
    return {}


def _wait_rpc_id(fd: int, buf: bytearray, req_id: int, deadline: float) -> dict[str, Any]:
    while time.monotonic() < deadline:
        msg = _read_rpc(fd, buf, deadline)
        if not msg or msg.get("id") == req_id:
            return msg
    return {}


def _drive_approval_turn(
    proc: subprocess.Popen[bytes], project: Path, deadline: float
) -> tuple[bool, bool]:
    assert proc.stdout is not None
    fd, buf = proc.stdout.fileno(), bytearray()
    _send_rpc(
        proc,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "verify_t3code_agent_tools", "version": "0"},
                "capabilities": {"experimentalApi": True},
            },
        },
    )
    _wait_rpc_id(fd, buf, 1, deadline)
    _send_rpc(proc, {"jsonrpc": "2.0", "method": "initialized"})
    _send_rpc(
        proc,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "thread/start",
            "params": {"cwd": str(project), "model": _CODEX_MODEL},
        },
    )
    started = _wait_rpc_id(fd, buf, 2, deadline)
    thread_id = started.get("result", {}).get("thread", {}).get("id", "")
    _send_rpc(
        proc,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "turn/start",
            "params": {
                "threadId": thread_id,
                "input": [{"type": "text", "text": "approval-required-probe"}],
                "approvalPolicy": "untrusted",
                "approvalsReviewer": "user",
                "sandboxPolicy": {"type": "readOnly"},
            },
        },
    )
    approval_requested, saw_bwrap = False, False
    while time.monotonic() < deadline:
        msg = _read_rpc(fd, buf, deadline)
        if not msg:
            break
        if "bwrap" in json.dumps(msg):
            saw_bwrap = True
        if msg.get("method") == "item/commandExecution/requestApproval":
            approval_requested = True
            _send_rpc(proc, {"jsonrpc": "2.0", "id": msg["id"], "result": {"decision": "decline"}})
        elif msg.get("method") == "turn/completed":
            break
    return approval_requested, saw_bwrap


def _run_codex_approval_required(root: Path) -> tuple[list[str], dict[str, Any]]:
    """Verify approval-required mode still emits user approval requests via the launcher."""
    project = root / "project"
    proc = subprocess.Popen(
        [_CODEX_LAUNCHER, "app-server", "-c", "thread_unload_delay_secs=0"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        cwd=str(project),
    )
    try:
        approval_requested, saw_bwrap = _drive_approval_turn(
            proc, project, time.monotonic() + _COMMAND_TIMEOUT_S
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    created = (project / "should_require_approval.txt").exists()
    problems: list[str] = []
    if not approval_requested:
        problems.append(
            "approval-required mode did not emit item/commandExecution/requestApproval"
        )
    if created:
        problems.append("declined command created should_require_approval.txt")
    if saw_bwrap:
        problems.append("approval-required mode hit bwrap")
    return problems, {"approval_requested": approval_requested, "file_created": created}


def _start_thread(root: Path, provider: str, model: str, prompt: str = "probe") -> str:
    """Run one thread of *provider* to its end and return the reply ``t3`` prints."""
    thread = run_t3(
        *["thread", "start", "--base-dir", str(root / "home"), "--provider", provider],
        *["--model", model, "--wait", "--json", str(root / "project"), prompt],
        timeout_s=_THREAD_TIMEOUT_S,
    )
    if thread.returncode:
        fail(f"t3 thread start failed for {provider}", command_output(thread))
    return thread.stdout.strip()


def _run_threads(
    root: Path, model_api: FakeModelApi, capture: Path
) -> tuple[
    frozenset[str],
    dict[str, str],
    dict[str, list[dict[str, Any]]],
    tuple[list[str], dict[str, Any]],
]:
    """Run the threads; return T3 Code's tools, replies, Codex requests, and approval check."""
    bin_dir = root / "bin"
    bin_dir.mkdir()
    _write_claude_shim(bin_dir, capture)
    model_api.codex_config(root / "codex-home")
    os.environ.update(
        {
            **model_api.claude_environment(),
            "CODEX_HOME": str(root / "codex-home"),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            # Every MCP tool in the model request, none deferred behind tool search.
            "ENABLE_TOOL_SEARCH": "false",
        }
    )
    home, project, log = root / "home", root / "project", root / "serve.log"
    server = start_server(root, log)
    try:
        wait_until_ready(server, root, log, 120)
        added = run_t3("project", "add", "--base-dir", str(home), str(project))
        if added.returncode:
            fail("t3 project add failed", command_output(added))
        replies = {"claude": _start_thread(root, "claudeAgent", _MODEL)}
        offered = _offered_tools(capture)
        replies["codex"] = _start_thread(root, "codex", _CODEX_MODEL)
        after_codex = len(model_api.responses_requests)
        replies["codex_shell"] = _start_thread(root, "codex", _CODEX_MODEL, "shell-probe")
        after_shell = len(model_api.responses_requests)
        replies["codex_delegated_shell"] = _start_thread(
            root, "codex", _CODEX_MODEL, "delegate-probe"
        )
        after_delegated = len(model_api.responses_requests)
        approval_check = _run_codex_approval_required(root)
        after_approval = len(model_api.responses_requests)
        _turn_codex_hooks_off(root / "codex-home/config.toml")
        replies["codex_hooks_off"] = _start_thread(root, "codex", _CODEX_MODEL)
        requests = model_api.responses_requests
        cases = {
            "codex": requests[:after_codex],
            "codex_shell": requests[after_codex:after_shell],
            "codex_delegated_shell": requests[after_shell:after_delegated],
            "codex_hooks_off": requests[after_approval:],
        }
        return offered, replies, cases, approval_check
    finally:
        stop_server(server)


def _prepare_project(root: Path) -> None:
    # T3 Code hides its environment-link tools until linkedEnvironmentsEnabled is on, its feedback
    # tool until agentFeedback.mode is enabled, and its forge tools until the project's Git remote
    # is a forge it recognizes. All three are set so that the check sees every tool T3 Code can
    # offer a Claude thread.
    (root / "home/userdata").mkdir(parents=True)
    (root / "home/userdata/settings.json").write_text(
        json.dumps({"linkedEnvironmentsEnabled": True, "agentFeedback": {"mode": "on-request"}}),
        encoding="utf-8",
    )
    project = root / "project"
    project.mkdir()
    (project / "canary.txt").write_text("canary\n", encoding="utf-8")
    # A project must not be able to turn the hook off; the denied tool shows that it was read.
    claude_settings = {"disableAllHooks": True, "permissions": {"deny": [_PROJECT_DENIED_TOOL]}}
    (project / ".claude").mkdir()
    (project / ".claude/settings.json").write_text(json.dumps(claude_settings), encoding="utf-8")
    git = ["git", "-C", str(project)]
    subprocess.run([*git, "init", "-q"], check=True, timeout=_COMMAND_TIMEOUT_S)
    remote = "https://github.com/example/example.git"
    subprocess.run(
        [*git, "remote", "add", "origin", remote], check=True, timeout=_COMMAND_TIMEOUT_S
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--denied-tools", type=Path, default=Path(_DENIED_TOOLS))
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    denied = frozenset(args.denied_tools.read_text(encoding="utf-8").split())
    calls = [(f"{_PREFIX}{_DENIED_CALL}", {}), (f"{_PREFIX}{_KEPT_CALL}", {})]
    calls += [
        (f"{_PREFIX}{_LAUNCH_CALL}", _launch_arguments(from_remote=from_remote))
        for from_remote in (True, False)
    ]
    with (
        tempfile.TemporaryDirectory(prefix="t3code-tools-") as tmp,
        FakeModelApi(calls, responses_responder=_make_responses_responder(_codex_calls())) as api,
    ):
        root = Path(tmp)
        _prepare_project(root)
        offered, replies, codex_cases, approval_check = _run_threads(
            root, api, root / "mcp-servers.jsonl"
        )
        view, claude_problems, results = _judge_claude(api)
        namespaces, codex_problems, codex_outputs = _judge_codex_cases(
            {"codex": codex_cases["codex"], "codex_hooks_off": codex_cases["codex_hooks_off"]}
        )
        shell_problems, shell_outputs = judge_codex_shell(codex_cases["codex_shell"])
        delegated_problems, delegated_outputs = judge_codex_delegated_shell(
            codex_cases["codex_delegated_shell"]
        )
        approval_problems, approval_outputs = approval_check
    problems = (
        compare_tool_lists(offered, denied, _KEPT)
        + claude_problems
        + codex_problems
        + [f"codex_shell: {p}" for p in shell_problems]
        + [f"codex_delegated_shell: {p}" for p in delegated_problems]
        + [f"codex_approval_required: {p}" for p in approval_problems]
    )
    if problems:
        fail(
            "T3 Code's tools for Claude and Codex are not as the shared denied list says",
            "\n".join([*problems, f"offered: {sorted(offered)}"]),
        )
    evidence = {
        "offered": sorted(offered),
        "denied": sorted(denied),
        "kept": sorted(_KEPT),
        "claude_view": view,
        "calls": dict(
            zip((_DENIED_CALL, _KEPT_CALL, "remote start", "local start"), results, strict=True)
        ),
        "codex_namespaces": namespaces,
        "codex_calls": codex_outputs["codex"],
        "codex_shell": shell_outputs,
        "codex_delegated_shell": delegated_outputs,
        "codex_approval_required": approval_outputs,
        "codex_hooks_off_calls": codex_outputs["codex_hooks_off"],
        "thread_replies": replies,
    }
    text = json.dumps(evidence, indent=2, sort_keys=True)
    print(text)
    if args.evidence:
        args.evidence.write_text(text + "\n", encoding="utf-8")
    return 0


CLAUDE_MODEL = _MODEL
CODEX_MODEL = _CODEX_MODEL
mcp_namespaces = _mcp_namespaces
rpc = _rpc
t3_server = _t3_server
write_claude_shim = _write_claude_shim

if __name__ == "__main__":
    raise SystemExit(main())
