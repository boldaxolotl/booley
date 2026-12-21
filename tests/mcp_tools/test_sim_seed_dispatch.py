"""The sim MCP tool refuses contradictory seed requests at dispatch (ADR 0072).

These tests call the real MCP application: the refusal must come from the tool call
itself, before any process starts, not only from constructing a ``SimRequest``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.flows.sim.flow import SimulateFlow
from booley.mcp.flow_adapter import flow_schema
from tests import mcp_runner_fake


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
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path)
    calls = mcp_runner_fake.install(monkeypatch)
    result = mcp_runner_fake.call(app, "sim", {"work_dir": str(tmp_path), **arguments})

    assert result.is_error is True
    assert message in "\n".join(block.text for block in result.content)
    assert calls == []
    # Nothing ran: the request was refused before any report directory existed.
    assert not (tmp_path / "reports").exists()


def test_sim_tool_schema_offers_the_seed_the_dispatch_accepts():
    seed = flow_schema(SimulateFlow())["properties"]["seed"]
    assert seed["oneOf"] == [
        {"type": "integer", "minimum": 1, "maximum": 2**31 - 1},
        {"type": "string", "enum": ["random"]},
    ]
