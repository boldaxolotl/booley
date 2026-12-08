"""The managed hook that blocks the T3 Code calls the Sandbox does not allow (#5511, #5927)."""

from __future__ import annotations

import importlib.util
import io
import json
import re
import shutil
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

DATA = Path(__file__).parents[2] / "src/booley/data/docker"
SCRIPT = DATA / "t3code_tool_deny_hook.py"
# Codex's names for ``t3-code`` and ``t3-code-direct``, and the forms they take when a second
# server sanitizes to the same name.
PREFIXES = [
    "mcp__t3_code__",
    "mcp__t3_code_direct__",
    "mcp__t3_code_0123456789ab__",
    "mcp__t3_code_direct_0123456789ab__",
]


def _denied() -> list[str]:
    return (DATA / "t3code-denied-tools.txt").read_text(encoding="utf-8").split()


def _event(tool_name: str, tool_input: object = None) -> bytes:
    event: dict[str, object] = {"tool_name": tool_name}
    if tool_input is not None:
        event["tool_input"] = tool_input
    return json.dumps(event).encode()


def _load_hook(script: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("t3code_tool_deny_hook", script)
    assert spec is not None and spec.loader is not None
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    return hook


def _run_hook(script: Path, payload: bytes, monkeypatch: pytest.MonkeyPatch) -> int:
    hook = _load_hook(script)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))
    return hook.main()


@pytest.mark.parametrize("prefix", PREFIXES)
def test_hook_blocks_listed_t3code_tools(
    prefix: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in _denied():
        # Also the name Codex gives a tool whose joined name another server's tool takes.
        for tool_name in (prefix + name, f"{prefix}{name}_0123456789ab"):
            assert _run_hook(SCRIPT, _event(tool_name), monkeypatch) == 2
            assert name in capsys.readouterr().err

    for name in (
        "t3_thread_handoff",
        "t3_mcp_servers_read",
        "t3_mcp_server_update",
        "t3_feedback",
    ):
        assert _run_hook(SCRIPT, _event(prefix + name), monkeypatch) == 2
        assert name in capsys.readouterr().err

    kept = [prefix + "html_render", prefix + "t3_thread_wait", prefix + "t3_submit_output"]
    for tool_name in [*kept, "mcp__booley__list_scheduled_tasks"]:
        assert _run_hook(SCRIPT, _event(tool_name), monkeypatch) == 0
        assert capsys.readouterr().err == ""


# Claude's name for ``t3-code`` too: it runs the hook on the two worktree tools.
@pytest.mark.parametrize("prefix", [*PREFIXES, "mcp__t3-code__"])
def test_hook_refuses_a_worktree_start_from_the_remote(
    prefix: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    suffixes = ["", "_0123456789ab"] if prefix in PREFIXES else [""]
    launch: dict[str, object] = {"type": "worktree"}
    cases = [
        ("t3_thread_launch", {"workspaceStrategy": {**launch, "startFromOrigin": True}}, 2),
        ("t3_thread_launch", {"workspaceStrategy": {**launch, "startFromOrigin": None}}, 2),
        ("t3_thread_launch", {"workspaceStrategy": {**launch, "startFromOrigin": False}}, 0),
        ("t3_thread_launch", {"workspaceStrategy": launch}, 0),
        ("t3_thread_launch", {"title": "t"}, 0),
        ("t3_worktree_handoff", {"branch": "b", "startFromOrigin": True}, 2),
        ("t3_worktree_handoff", {"branch": "b", "startFromOrigin": False}, 0),
        ("t3_worktree_handoff", {"branch": "b"}, 0),
    ]
    for suffix in suffixes:
        for tool, tool_input, expected in cases:
            payload = _event(prefix + tool + suffix, tool_input)
            assert _run_hook(SCRIPT, payload, monkeypatch) == expected
            err = capsys.readouterr().err
            assert "without startFromOrigin" in err if expected else err == ""


def test_claude_policy_runs_the_hook_on_the_worktree_tools() -> None:
    policy = json.loads((DATA / "claude-managed-settings.json").read_text(encoding="utf-8"))
    (group,) = [
        group
        for group in policy["hooks"]["PreToolUse"]
        if any(SCRIPT.name in handler["command"] for handler in group["hooks"])
    ]
    (handler,) = group["hooks"]
    matcher = re.compile(group["matcher"])

    assert handler["command"].startswith("/usr/bin/python3 -I -S ")
    for tool in _load_hook(SCRIPT).REMOTE_START_TOOLS:
        assert matcher.search("mcp__t3-code__" + tool)


def test_codex_policy_runs_the_hook_on_both_t3code_servers() -> None:
    policy = tomllib.loads((DATA / "codex-requirements.toml").read_text(encoding="utf-8"))
    (group,) = [
        group
        for group in policy["hooks"]["PreToolUse"]
        if any(SCRIPT.name in handler["command"] for handler in group["hooks"])
    ]
    matcher = re.compile(group["matcher"])

    # Without the pin, a user's Codex config could turn hooks off (#5788).
    assert policy["features"] == {"hooks": True}

    for prefix in PREFIXES:
        names = [*_denied(), *_load_hook(SCRIPT).REMOTE_START_TOOLS]
        assert all(matcher.search(prefix + name) for name in names)
    assert not matcher.search("mcp__booley__sim")


def test_hook_blocks_when_it_cannot_read_the_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Codex lets a call through when its hook fails any other way than exit 2 with a reason.
    alone = Path(shutil.copy(SCRIPT, tmp_path))

    assert _run_hook(alone, _event("mcp__t3_code__html_render"), monkeypatch) == 2
    assert "t3code-denied-tools.txt" in capsys.readouterr().err


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b"{}",
        b"[]",
        _event("mcp__t3_code__t3_worktree_handoff"),
        _event("mcp__t3-code__t3_thread_launch", {"workspaceStrategy": "worktree"}),
        _event("mcp__t3-code__t3_worktree_handoff", []),
    ],
)
def test_hook_blocks_an_event_it_cannot_read(
    payload: bytes, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run_hook(SCRIPT, payload, monkeypatch) == 2
    assert "could not check" in capsys.readouterr().err
