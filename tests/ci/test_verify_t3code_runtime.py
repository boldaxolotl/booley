"""The ``bwave-smoke`` T3 Code binary probe judges what ``t3`` prints (#4781)."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from tests.subprocess_budget import run_bounded_child
from tests.t3_cli_fake import T3_NO_SERVER, write_t3_server_cli
from tests.time_budget import scaled

_ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(_ROOT / ".github/scripts"))
_SCRIPT = _ROOT / ".github/scripts/verify_t3code_runtime.py"
_LIMITS = json.loads(
    (_ROOT / "src/booley/data/docker/t3code-policy.json").read_text(encoding="utf-8")
)["limits"]
_SETTINGS = 'Settings:\n  worktreesDirectory = "/tmp/wt" (locked)'
_LOADED = "The running server (pid 31, started 2026-11-24T14:01:41.163Z) loaded this policy."
_PAIRING = {
    "id": "1",
    "credential": "c",
    "scopes": ["owner"],
    "expiresAt": "2999-01-01T00:00:00.000Z",
    "pairUrl": "{base}/pair#token=c",
}


def _show(
    *,
    source: str = "Booley (/etc/t3code/policy.json",
    settings: str = _SETTINGS,
    limits: dict[str, object] = _LIMITS,
    loaded: str = _LOADED,
) -> str:
    return (
        f"Managed by {source}, fingerprint 47f1ab130165).\n\n"
        f"{settings}\n\nLimits:\n{json.dumps(limits, indent=2)}\n\n{loaded}\n"
    )


_WITHOUT_CONNECT = {k: v for k, v in _LIMITS.items() if k != "connect"}


@pytest.mark.parametrize(
    ("fake", "failure"),
    [
        pytest.param({}, "", id="ok"),
        pytest.param({"unregistered": 2}, "", id="registers-late"),
        pytest.param({"unregistered": 10**6}, T3_NO_SERVER, id="never-registers"),
        pytest.param(
            {"unregistered": 1, "show": _show(limits={**_LIMITS, "connect": 0})},
            "limits.connect",
            id="wrong-limit-before-registering",
        ),
        pytest.param(
            {"unregistered": 1, "serve": "dies"},
            "exited during the checks (exit status 1)\nManaged policy applies.",
            id="dies-before-registering",
        ),
        pytest.param({"check_exit": 77}, "policy check", id="policy-rejected"),
        pytest.param({"serve": "refused"}, "did not become ready", id="not-ready"),
        pytest.param({"serve": "hang"}, "did not become ready", id="hung"),
        pytest.param(
            {"show": _show(limits=_WITHOUT_CONNECT)}, "limits.connect", id="missing-limit"
        ),
        pytest.param(
            {"show": _show(limits={**_LIMITS, "telemetry": True})},
            "limits.telemetry",
            id="different-value",
        ),
        pytest.param(
            {"show": _show(settings="No managed settings.")},
            "worktreesDirectory",
            id="missing-setting",
        ),
        pytest.param(
            {
                "show": _show(
                    loaded=(
                        "The running server (pid 31, started 2026-11-24T14:01:41.163Z) loaded "
                        "Booley's policy from /etc/t3code/policy.json (fingerprint 47f1ab130165)."
                        " Restart T3 Code to apply the installed policy."
                    )
                )
            },
            "Restart T3 Code",
            id="restart-pending",
        ),
        pytest.param({"show": ""}, "not in the form Booley reads", id="empty-show"),
        pytest.param(
            {"show": _show(source="Other (/etc/t3code/policy.json")},
            "policy source: Other",
            id="other-organization",
        ),
        pytest.param(
            {"show": _show(source="Booley (/home/agent/policy.json")},
            "policy source: Booley at /home/agent/policy.json",
            id="other-policy-path",
        ),
        pytest.param(
            {"show": _show(limits={**_LIMITS, "connect": 0})},
            "limits.connect",
            id="number-for-false",
        ),
        pytest.param({"serve": "dies"}, "exited during the checks", id="server-dies"),
        pytest.param(
            {"pairing": {**_PAIRING, "pairUrl": "{base}/pair"}}, "pairUrl", id="pairing-shape"
        ),
        pytest.param(
            {"pairing": {**_PAIRING, "expiresAt": "2000-01-01T00:00:00Z"}},
            "expiresAt",
            id="pairing-expired",
        ),
        pytest.param({"pairing": "not json"}, "did not print a JSON object", id="pairing-text"),
        pytest.param({"pairing": "[1]"}, "did not print a JSON object", id="pairing-list"),
        pytest.param(
            {"pairing": {**_PAIRING, "credential": ""}},
            "credential",
            id="pairing-empty-credential",
        ),
        pytest.param(
            {"search": "missing-gnu"}, "fff native library not found", id="search-missing-gnu"
        ),
        pytest.param({"search": "empty"}, "booley_fff_canary.sv", id="search-empty"),
        pytest.param({"search": "ws-rejected"}, "file search", id="search-ws-rejected"),
        pytest.param(
            {"search": "auth-rejected"}, "file search auth failed", id="search-auth-rejected"
        ),
        pytest.param({"search": "ws-close"}, "close 4001: Unauthorized", id="search-ws-close"),
        pytest.param({"search": "ws-stall"}, "timed out waiting for reply", id="search-ws-stall"),
    ],
)
def test_t3code_runtime_check(tmp_path: Path, fake: dict[str, Any], failure: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_t3_server_cli(bin_dir, **{"show": _show(), "pairing": _PAIRING, **fake})
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "organization": "Booley",
                "limits": _LIMITS,
                "settings": {"worktreesDirectory": {"value": "/tmp/wt", "locked": True}},
            }
        ),
        encoding="utf-8",
    )
    evidence = tmp_path / "evidence.json"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TMPDIR": str(tmp_path),
    }

    extra_args: list[str] = []
    if fake.get("serve") == "hang":
        extra_args += ["--ready-timeout", f"{scaled(2):g}"]
    if fake.get("unregistered") == 10**6:
        extra_args += ["--ready-timeout", f"{scaled(3):g}"]
    if fake.get("search") == "ws-stall":
        extra_args += ["--search-timeout", f"{scaled(0.5):g}"]
    result = run_bounded_child(
        [
            sys.executable,
            str(_SCRIPT),
            "--policy",
            str(policy),
            "--evidence",
            str(evidence),
            *extra_args,
        ],
        env=env,
    )

    if failure:
        assert result.returncode == 1, result.stderr
        assert failure in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        recorded = json.loads(evidence.read_text(encoding="utf-8"))
        assert recorded["policy_show"]["limits"] == _LIMITS
        assert {"pairUrl", "expiresAt"} <= set(recorded["pairing"]["keys"])
        assert recorded["file_search"]["entries"] == ["rtl/booley_fff_canary.sv"]
    if "show" in fake:  # a wrong answer fails at once
        assert (bin_dir / "policy-shows").stat().st_size == 1
    if fake.get("unregistered") == 10**6:
        assert (bin_dir / "policy-shows").stat().st_size > 1
    if fake.get("serve") == "hang":
        with pytest.raises(ProcessLookupError):
            os.kill(int((bin_dir / "serve.pid").read_text(encoding="utf-8")), 0)


@pytest.mark.parametrize("probe", ["agent_tools", "claude_headers", "specialists"])
def test_other_probes_wait_until_the_server_registers(tmp_path: Path, probe: str) -> None:
    write_t3_server_cli(tmp_path, show=_show(), pairing="", unregistered=2)
    (tmp_path / "claude").symlink_to("t3")  # the probes wrap it; the fake server never runs it
    denied = _ROOT / "src/booley/data/docker/t3code-denied-tools.txt"
    options = ["--denied-tools", str(denied)] if probe == "agent_tools" else []
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(_ROOT / "src"),
        "TMPDIR": str(tmp_path),
    }

    result = run_bounded_child(
        [sys.executable, str(_SCRIPT.with_name(f"verify_t3code_{probe}.py")), *options], env=env
    )

    # The fake runs no thread, so each probe fails later on; its first command must not.
    assert (tmp_path / "project-added").exists(), result.stderr


@pytest.mark.parametrize(
    ("offered", "problems"),
    [
        pytest.param({"schedule_task", "html_render"}, [], id="exact"),
        pytest.param(
            {"schedule_task", "html_render", "new_tool"},
            ["new_tool: offered but neither denied nor kept"],
            id="unknown-tool",
        ),
        pytest.param(
            {"html_render"}, ["schedule_task: denied but no longer offered"], id="vanished-denied"
        ),
        pytest.param(
            {"schedule_task"}, ["html_render: kept but no longer offered"], id="vanished-kept"
        ),
    ],
)
def test_claude_tool_list_comparison(offered: set[str], problems: list[str]) -> None:
    compare = importlib.import_module("verify_t3code_agent_tools").compare_tool_lists

    assert compare(offered, denied={"schedule_task"}, kept={"html_render"}) == problems


def test_claude_shim_exits_with_claude_while_its_stdin_stays_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_shim = importlib.import_module("verify_t3code_agent_tools")._write_claude_shim
    real, bin_dir, capture = tmp_path / "real", tmp_path / "bin", tmp_path / "capture.jsonl"
    real.mkdir()
    bin_dir.mkdir()
    (real / "claude").write_bytes(
        f"#!{sys.executable}\nimport sys\nsys.stdin.readline()\nsys.exit(7)\n".encode()
    )
    (real / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", str(real))
    write_shim(bin_dir, capture)

    with subprocess.Popen([str(bin_dir / "claude")], stdin=subprocess.PIPE) as shim:
        assert shim.stdin is not None
        shim.stdin.write(b'{"mcp_set_servers": 1}\nignored\n')
        shim.stdin.flush()
        try:
            status = shim.wait(timeout=scaled(10))
        finally:
            shim.kill()

    assert status == 7
    assert capture.read_bytes() == b'{"mcp_set_servers": 1}\n'


def test_agent_tools_codex_shell_and_delegated_shell_judges() -> None:
    mod = importlib.import_module("verify_t3code_agent_tools")
    assert hasattr(mod, "judge_codex_shell"), "missing judge_codex_shell"
    assert hasattr(mod, "judge_codex_delegated_shell"), "missing judge_codex_delegated_shell"

    good_shell = [
        {
            "input": [
                {
                    "type": "function_call_output",
                    "output": "Process exited with code 0\nOutput:\n?? canary.txt\n",
                },
                {
                    "type": "function_call_output",
                    "output": "Process exited with code 0\nOutput:\nOUTER_BOUNDARY_OK\n",
                },
            ]
        }
    ]
    problems, summary = mod.judge_codex_shell(good_shell)
    assert problems == []
    assert "?? canary.txt" in summary["git_status"]
    assert "OUTER_BOUNDARY_OK" in summary["outer_boundary"]

    guardian_req = {
        "text": {"format": {"type": "json_schema", "schema": {"properties": {"risk_level": {}}}}},
        "input": [{"role": "user", "content": "Review delegate_task call"}],
    }
    esc_problems, _ = mod.judge_codex_shell([*good_shell, guardian_req])
    assert any("guardian" in p for p in esc_problems)

    bad_bwrap = [
        {
            "input": [
                {
                    "type": "function_call_output",
                    "output": "bwrap: No permissions to create a new namespace",
                },
                {"type": "function_call_output", "output": "Process exited with code 1"},
            ]
        }
    ]
    bwrap_problems, _ = mod.judge_codex_shell(bad_bwrap)
    assert any("git status" in p for p in bwrap_problems)
    assert any("outer Docker boundary" in p for p in bwrap_problems)

    good_delegated = [
        guardian_req,
        {
            "input": [
                {
                    "type": "function_call_output",
                    "output": "Process exited with code 0\nOutput:\n?? canary.txt\n",
                }
            ]
        },
        {"input": [{"type": "function_call_output", "output": '{"childThreadId":"thr_child"}'}]},
    ]
    del_problems, del_summary = mod.judge_codex_delegated_shell(good_delegated)
    assert del_problems == []
    assert del_summary["guardian_count"] == 1

    shell_guardian = {
        "text": {"format": {"type": "json_schema", "schema": {"properties": {"risk_level": {}}}}},
        "input": [{"role": "user", "content": "Review exec_command git status --short"}],
    }
    wrong_guard_problems, _ = mod.judge_codex_delegated_shell(
        [shell_guardian, *good_delegated[1:]]
    )
    assert any("delegate_task" in p for p in wrong_guard_problems)
