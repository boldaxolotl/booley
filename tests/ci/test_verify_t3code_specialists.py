"""Unit and contract tests for the T3 Code specialist capability probe (#6878)."""

from __future__ import annotations

import importlib
import json
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from tests.time_budget import scaled

_ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(_ROOT / ".github/scripts"))

from fake_model_api import FakeModelApi

_SKIP_WIN = pytest.mark.skipif(sys.platform == "win32", reason="verify_t3code_runtime imports pwd")


def _probe_module() -> Any:
    return importlib.import_module("verify_t3code_specialists")


def _post_json(url: str, body: dict[str, Any], headers: dict[str, str] | None = None) -> bytes:
    request = urllib.request.Request(
        url,
        json.dumps(body).encode("utf-8"),
        {"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=scaled(10)) as reply:
        return reply.read()


@_SKIP_WIN
@pytest.mark.parametrize(
    ("case", "expected_failures", "expected_gap_ids"),
    [
        pytest.param(
            "t3-0.1.11-gaps",
            [],
            {
                "local_thread_link",
                "standalone_idempotency",
                "standalone_mcp_auth",
                "structured_output_schema",
            },
            id="t3-0.1.11-gaps",
        ),
        pytest.param("all-supported", [], set(), id="all-supported"),
        pytest.param(
            "missing-run-id-fails",
            ["claudeAgent: missing runId"],
            {
                "local_thread_link",
                "standalone_idempotency",
                "standalone_mcp_auth",
                "structured_output_schema",
            },
            id="missing-run-id-fails",
        ),
    ],
)
def test_evaluate_standalone_launch(
    case: str, expected_failures: list[str], expected_gap_ids: set[str]
) -> None:
    mod = _probe_module()
    claude_reply: dict[str, Any] = {
        "threadId": "mcp:c1",
        "runId": "" if case == "missing-run-id-fails" else "run:c1",
        "status": "completed",
        "error": None,
    }
    codex_reply: dict[str, Any] = {
        "threadId": "mcp:x1",
        "runId": "run:x1",
        "status": "completed",
        "error": None,
    }
    all_ok = case == "all-supported"
    link_prefix = "http://127.0.0.1:3773/threads/" if all_ok else "https://app.t3.codes/threads/"
    cli_helps = {
        "thread_start": "--output-schema --client-request-id" if all_ok else "--provider --model",
        "thread_show": "--base-url" if all_ok else "--messages --json",
        "serve": "--base-url" if all_ok else "--host --port",
    }
    mcp_auth = {
        "status": 200 if all_ok else 401,
        "body": "ok" if all_ok else "invalid_mcp_credential",
    }
    schemas: dict[str, Any] = (
        {
            "t3_thread_launch": {
                "inputSchema": {"properties": {"outputSchema": {}, "clientRequestId": {}}}
            },
            "t3_thread_wait": {"inputSchema": {"properties": {"untilOutput": {}}}},
            "t3_submit_output": {"inputSchema": {"properties": {"json": {}}}},
        }
        if all_ok
        else {"t3_thread_launch": {"inputSchema": {"properties": {"clientRequestId": {}}}}}
    )
    result = mod.evaluate_standalone_launch(
        claude_reply,
        codex_reply,
        {"link": f"{link_prefix}c1"},
        {"link": f"{link_prefix}x1"},
        cli_helps,
        {"returncode": 1, "output": "unknown option"},
        mcp_auth,
        schemas,
    )
    assert result["baseline_failures"] == expected_failures
    assert {gap["id"] for gap in result["gaps"]} == expected_gap_ids


@_SKIP_WIN
@pytest.mark.parametrize(
    ("case", "expected_gap_ids"),
    [
        pytest.param(
            "dirty-write-and-export-gaps",
            {"prepared_export_binding", "read_only_workspace_mode"},
            id="dirty-write-and-export-gaps",
        ),
        pytest.param("read-only-and-export-supported", set(), id="read-only-and-export-supported"),
    ],
)
def test_evaluate_workspace_binding(case: str, expected_gap_ids: set[str]) -> None:
    mod = _probe_module()
    supported = case == "read-only-and-export-supported"
    result = mod.evaluate_workspace_binding(
        dirty_claude_wrote=not supported,
        dirty_codex_write={
            "wrote": not supported,
            "dirty_intact": True,
            "sandbox_mode": "read-only" if supported else "workspace-write",
            "output": "denied" if supported else "wrote dirty_write_codex.txt",
        },
        export_unregistered={
            "returncode": 0 if supported else 1,
            "output": "" if supported else "No T3 Code project matches '/tmp/export'",
        },
        export_registered_start={"returncode": 0, "thread_id": "mcp:e1", "output": ""},
        export_remove_without_force={
            "returncode": 0 if supported else 1,
            "output": "" if supported else "Pass --force to delete project and threads",
        },
        option_probe={"returncode": 0 if supported else 1, "output": "unsupported option"},
        mcp_launch_schema={"inputSchema": {"properties": {"workspaceStrategy": {}}}},
    )
    assert result["baseline_failures"] == []
    assert {gap["id"] for gap in result["gaps"]} == expected_gap_ids


@_SKIP_WIN
@pytest.mark.parametrize(
    ("case", "expected_gap_ids"),
    [
        pytest.param(
            "builtin-offered-and-claude-auto-denial",
            {"claude_auto_mode_mcp_gate", "per_invocation_tool_restriction"},
            id="builtin-offered-and-claude-auto-denial",
        ),
        pytest.param("evidence-only-supported", set(), id="evidence-only-supported"),
    ],
)
def test_evaluate_tool_restriction(case: str, expected_gap_ids: set[str]) -> None:
    mod = _probe_module()
    supported = case == "evidence-only-supported"
    result = mod.evaluate_tool_restriction(
        claude_tools=["mcp__booley__coverage_evidence"]
        if supported
        else ["Bash", "Read", "Write", "mcp__booley__coverage_evidence"],
        claude_mcp_unallowlisted={
            "called": supported,
            "is_error": not supported,
            "text": "ok" if supported else "Auto mode is unavailable",
        },
        claude_mcp_allowlisted={"called": True, "is_error": False, "text": "ok"},
        codex_tools=["mcp__booley"] if supported else ["exec", "mcp__booley"],
        codex_mcp_calls=[{"name": "coverage_evidence", "arguments": {"target": "top"}}],
        cli_helps={"thread_start": "--allowed-tools" if supported else "--provider --model"},
        option_probe={"returncode": 0 if supported else 1, "output": "unsupported"},
        mcp_launch_schema={
            "inputSchema": {"properties": {"allowedTools": {}} if supported else {}}
        },
    )
    assert result["baseline_failures"] == []
    assert {gap["id"] for gap in result["gaps"]} == expected_gap_ids


@_SKIP_WIN
@pytest.mark.parametrize(
    ("case", "expected_gap_ids"),
    [
        pytest.param(
            "missing-workflow-run-and-sigterm-survives",
            {"standalone_run_interrupt", "workflow_run_metadata"},
            id="missing-workflow-run-and-sigterm-survives",
        ),
        pytest.param("grouped-and-interrupted", set(), id="grouped-and-interrupted"),
    ],
)
def test_evaluate_workflow_and_interrupt(case: str, expected_gap_ids: set[str]) -> None:
    mod = _probe_module()
    supported = case == "grouped-and-interrupted"
    sigterm_entry = (
        {
            "cli_exit": 130,
            "status_while_gated": "running",
            "terminal_status": "interrupted",
            "followup_requests": 0,
        }
        if supported
        else {
            "cli_exit": 130,
            "status_while_gated": "running",
            "terminal_status": "completed",
            "followup_requests": 1,
        }
    )
    result = mod.evaluate_workflow_and_interrupt(
        cli_helps={
            "thread": "list start send show interrupt" if supported else "list start send show",
            "thread_start": "--workflow-run" if supported else "--provider --model",
        },
        show_payload={"workflowRun": {"runId": "wf-1"}} if supported else {"threadId": "mcp:c1"},
        mcp_launch_schema={
            "inputSchema": {"properties": {"workflowRun": {}} if supported else {}}
        },
        mcp_interrupt_schema={"name": "t3_thread_interrupt"},
        sigterm_results={"claude": sigterm_entry, "codex": dict(sigterm_entry)},
        mcp_auth={
            "status": 200 if supported else 401,
            "body": "ok" if supported else "invalid_mcp_credential",
        },
    )
    assert result["baseline_failures"] == []
    assert {gap["id"] for gap in result["gaps"]} == expected_gap_ids


def _assert_gate_teardown_unblocks() -> None:
    blocked_entered = threading.Event()
    never_released = threading.Event()

    def blocking_gate(
        endpoint: str, _index: int, _body: dict[str, Any], closing: threading.Event
    ) -> None:
        if endpoint == "messages":
            blocked_entered.set()
            while not never_released.is_set() and not closing.is_set():
                closing.wait(timeout=0.05)

    with FakeModelApi([], request_gate=blocking_gate) as api:
        base = api.claude_environment()["ANTHROPIC_BASE_URL"]

        def send_blocked() -> None:
            try:
                _post_json(f"{base}/v1/messages", {"messages": []})
            except OSError:
                return

        blocked = threading.Thread(target=send_blocked)
        blocked.start()
        assert blocked_entered.wait(timeout=scaled(10))
    blocked.join(timeout=scaled(10))
    assert not blocked.is_alive()


def test_fake_model_api_request_gate() -> None:
    entered = threading.Event()
    release = threading.Event()

    def gate(endpoint: str, index: int, body: dict[str, Any], closing: threading.Event) -> None:
        if endpoint == "messages" and index == 0 and body.get("tools"):
            entered.set()
            while not release.is_set() and not closing.is_set():
                release.wait(timeout=0.05)

    with FakeModelApi([("Read", {"file_path": "top.sv"})], request_gate=gate) as api:
        base = api.claude_environment()["ANTHROPIC_BASE_URL"]
        replies: list[bytes] = []

        def send_first() -> None:
            replies.append(
                _post_json(f"{base}/v1/messages", {"tools": [{"name": "Read"}], "messages": []})
            )

        worker = threading.Thread(target=send_first)
        worker.start()
        assert entered.wait(timeout=scaled(10))
        release.set()
        worker.join(timeout=scaled(10))
        assert not worker.is_alive()
        assert b"Read" in replies[0]

        api.set_script(calls=[("Write", {"file_path": "x.txt"})])
        second = _post_json(f"{base}/v1/messages", {"tools": [{"name": "Write"}], "messages": []})
        assert b"Write" in second

    _assert_gate_teardown_unblocks()


@_SKIP_WIN
def test_mock_booley_mcp_round_trip() -> None:
    mod = _probe_module()
    with mod._MockBooleyMcp() as server:
        url = f"http://127.0.0.1:{server.server_port}/mcp"
        init_reply = json.loads(
            _post_json(url, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        )
        assert init_reply["result"]["serverInfo"]["name"] == "booley-mock"
        tools_reply = json.loads(
            _post_json(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        )
        tools = tools_reply["result"]["tools"]
        assert len(tools) == 1
        assert tools[0]["name"] == "coverage_evidence"
        assert tools[0]["annotations"]["readOnlyHint"] is True
        call_reply = json.loads(
            _post_json(
                url,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "coverage_evidence",
                        "arguments": {"target": "top"},
                        "_meta": {"sandbox_mode": "workspace-write"},
                    },
                },
            )
        )
        assert call_reply["result"]["isError"] is False
        assert server.calls == [
            {
                "name": "coverage_evidence",
                "arguments": {"target": "top"},
                "meta": {"sandbox_mode": "workspace-write"},
            }
        ]


@_SKIP_WIN
def test_render_markdown_summary() -> None:
    mod = _probe_module()
    gap = {
        "id": "structured_output_schema",
        "capability": "Structured output schema enforcement",
        "observed": "t3_submit_output absent from tools/list",
        "upstream_requirement": "Add --output-schema / outputSchema support",
    }
    ac1 = {"criterion": "AC1", "baseline_failures": [], "gaps": [gap]}
    ac2 = {"criterion": "AC2", "baseline_failures": [], "gaps": []}
    ac3 = {"criterion": "AC3", "baseline_failures": [], "gaps": []}
    ac4 = {"criterion": "AC4", "baseline_failures": [], "gaps": []}
    report = mod.build_report("0.1.11", ac1, ac2, ac3, ac4)
    assert mod.exit_code_for_report(report, strict=False) == 0
    assert mod.exit_code_for_report(report, strict=True) == 1
    markdown = mod.render_markdown_summary(report)
    assert "0.1.11" in markdown
    assert "#6877" in markdown
    assert "AC1" in markdown and "AC4" in markdown
    assert "t3_submit_output absent from tools/list" in markdown
    assert "Add --output-schema / outputSchema support" in markdown
