"""Paired ``--x``/``--no-x`` boolean options over MCP (issue #2803).

The MCP schema must describe the positive option with no default, and
``false`` must translate to the negative flag so it can override a Target
default instead of being dropped.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.flows.synth.flow import AsicSynthesizeFlow
from booley.flows.synth.recipe import synthesis_recipe_snapshot
from booley.mcp import catalog, catalog_worker
from booley.mcp.flow_adapter import flow_schema
from booley.mcp.registry import discover_mcp_tools
from tests import mcp_runner_fake

SYNTH_PAIR_DESTS = {
    "flatten",
    "generic_abc_before_mapping",
    "repair_setup",
    "repair_hold",
    "gate_cloning",
}
FLATTEN_HELP = "Flatten the hierarchy before tech-mapping (overrides the selected Target's flow_options.flatten)."


@pytest.fixture
def synth_args(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Call the ``synth`` MCP tool; return the request its Flow child builds."""
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path)
    calls = mcp_runner_fake.install(monkeypatch)

    def call(**arguments: Any) -> Any:
        mcp_runner_fake.call(app, "synth", {"target": "t", **arguments})
        command = calls.pop().cmd  # python -m <the built-in entry> <its arguments>
        assert not [word for word in command if word.startswith("--no-")]
        from booley.mcp import builtin_call

        return builtin_call.prepare_call(command[3:])[1]

    return call


def test_synth_flatten_schema_describes_flattening_without_default() -> None:
    """AC1: ``flatten`` reads as flattening and carries no default."""
    prop = flow_schema(AsicSynthesizeFlow())["properties"]["flatten"]

    assert prop == {"type": "boolean", "description": FLATTEN_HELP}


@pytest.mark.parametrize("target_flatten", [True, False])
@pytest.mark.parametrize("mcp_value", [True, False, None], ids=["true", "false", "omitted"])
def test_mcp_flatten_reaches_synth_recipe(
    synth_args, tmp_path: Path, mcp_value: bool | None, target_flatten: bool
) -> None:
    """AC2: false disables, true enables, omitted follows the Target."""
    args = synth_args(**({} if mcp_value is None else {"flatten": mcp_value}))
    resolved = SimpleNamespace(
        flow_options={"synth_mode": "logical", "flatten": target_flatten},
        sdc_files=(),
        build_root=tmp_path,
        vlnv="proof:lib:top:1",
        toplevel="top",
        parameters={},
    )
    recipe = synthesis_recipe_snapshot(resolved, args, target="t")["recipe_args"][0]

    expected = target_flatten if mcp_value is None else mcp_value
    assert recipe == ("--flatten" if expected else "--no-flatten")


def test_every_paired_option_on_every_mcp_tool() -> None:
    """AC3: each paired option has one described, default-free boolean property."""
    exposure = catalog.Exposure.from_mapping({"BOOLEY_MCP_DEVELOPER_AGENT": "1"})
    definitions, errors = catalog.discover_builtin_definitions(discover_mcp_tools(), exposure)
    assert errors == []
    seen: dict[str, set[str]] = {}
    for definition in definitions:
        for dest in definition["negative_flags"]:
            prop = definition["schema"]["properties"][dest]
            assert set(prop) == {"type", "description"} and prop["type"] == "boolean"
            assert prop["description"], (definition["name"], dest)
            seen.setdefault(definition["name"], set()).add(dest)

    assert seen == {"synth": SYNTH_PAIR_DESTS}


@pytest.mark.parametrize("dest", sorted(SYNTH_PAIR_DESTS))
def test_each_paired_option_sends_its_own_flag_both_ways(synth_args, dest: str) -> None:
    """AC3: true and false reach the Flow as this option only; the others stay omitted."""
    others = SYNTH_PAIR_DESTS - {dest}
    for value in (True, False):
        parsed = vars(synth_args(**{dest: value}))

        assert parsed[dest] is value
        assert {parsed[other] for other in others} == {None}


def test_project_tool_pair_survives_catalog_worker_extraction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Project tool's paired option keeps its negative flag through the worker (#2828 review);
    an unpaired boolean still sends its flag for true and nothing for false (AC4)."""
    tool = tmp_path / ".booley" / "config" / "mcp_tools" / "pair_tool.py"
    tool.parent.mkdir(parents=True)
    tool.write_text(
        "from booley.mcp.base import McpTool\n"
        "class Pair(McpTool):\n"
        "    name = 'pair_tool'\n"
        "    description = 'Pair tool'\n"
        "    def _add_args(self, parser):\n"
        "        parser.add_argument('--fast', action='store_true', help='Go fast.')\n"
        "        parser.add_argument('--no-fast', dest='fast', action='store_false')\n"
        "        parser.add_argument('--trace', action='store_true')\n"
        "        parser.add_argument('--no-cache', action='store_true')\n"
        "    def _run(self, args): pass\n"
        "    def _build_prompt(self, args): return ''\n"
        "    def _interpret_output(self, output, args): pass\n"
    )

    (definition,), errors = catalog_worker.run_schema_worker({"pair_tool": tool})
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path, definitions=[definition])
    calls = mcp_runner_fake.install(monkeypatch)
    for arguments in ({"fast": False, "trace": False, "no_cache": True}, {"fast": True}, {}):
        mcp_runner_fake.call(app, "pair_tool", arguments)

    assert errors == []
    assert definition["negative_flags"] == {"fast": "--no-fast"}
    flags = [[word for word in call.cmd if word.startswith("--")] for call in calls]
    assert flags == [["--no-fast", "--no-cache"], ["--fast"], []]
