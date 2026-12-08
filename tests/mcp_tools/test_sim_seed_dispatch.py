"""The sim MCP tool refuses contradictory seed requests at dispatch (ADR 0072).

The MCP server hands a tool call to a Flow child process. These tests call the real
MCP application (argument transport, command construction, the Job) and run the real
child through the endpoint-child fake: the refusal must come from the tool call itself,
not only from constructing a ``SimRequest`` in-process.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from booley.flows.sim.flow import SimulateFlow
from booley.mcp import server
from booley.mcp.flow_adapter import flow_schema
from tests import mcp_runner_fake
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s

_SRC = Path(server.__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            {"target": "sim", "seed": 5, "test": ["stress@3"]},
            "--seed cannot be combined with a --test that names a seed",
        ),
        (
            {"target": "sim", "seed": "random", "test": ["stress+soak@x2"]},
            "--seed cannot be combined with a --test that names a seed",
        ),
        (
            {"target": "sim", "seed": 5, "test": ["reset", "stress@x3"]},
            "--seed cannot be combined with a --test that names a seed",
        ),
        ({"target": "sim", "test": ["stress@3@x2"]}, "has more than one '@'"),
        ({"target": "sim", "test": ["stress@x2@3"]}, "has more than one '@'"),
    ],
)
def test_sim_tool_dispatch_refuses_contradictory_seed_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: dict, message: str
):
    async def run_the_real_child(cmd: list[str], *, env: dict[str, str], **_kwargs):
        assert cmd[0] == "python"
        child = run_bounded_child(
            [sys.executable, *cmd[1:]], cwd=tmp_path, env={**env, "PYTHONPATH": str(_SRC)}
        )
        return child.returncode, child.stdout, child.stderr, False

    app = mcp_runner_fake.application(monkeypatch, tmp_path)
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    calls = mcp_runner_fake.install(monkeypatch, run_the_real_child)
    result = mcp_runner_fake.call(app, "sim", {"work_dir": str(tmp_path), **arguments})

    assert result.is_error is True
    assert message in "\n".join(block.text for block in result.content)
    # The refused request reached the child as the tool call wrote it.
    (call,) = calls
    assert all(f"--test={name}" in call.cmd or name in call.cmd for name in arguments["test"])
    # Nothing ran: the request was refused before any report directory existed.
    assert not (tmp_path / "reports").exists()


def test_sim_tool_schema_offers_the_seed_the_dispatch_accepts():
    seed = flow_schema(SimulateFlow())["properties"]["seed"]
    assert seed["oneOf"] == [
        {"type": "integer", "minimum": 1, "maximum": 2**31 - 1},
        {"type": "string", "enum": ["random"]},
    ]
