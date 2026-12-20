"""The built-in utility MCP tools keep their exposed definitions and CLI parity."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

_FIXTURE = Path(__file__).with_name("fixtures") / "utility_tool_schemas.json"
_FEATURES = frozenset({"reviewed-commits"})


def test_utility_tools_match_the_committed_schemas() -> None:
    from booley.mcp import catalog
    from booley.mcp.input_models import tool_schema
    from booley.mcp.registry import UTILITY_TOOLS, utility_tool_model

    expected: dict[str, Any] = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    exposures = (
        catalog.Exposure(features=_FEATURES),
        catalog.Exposure(
            nested=frozenset({catalog.COVERAGE_EVIDENCE_TOOL_NAME}),
            coverage_record=True,
            project=True,
        ),
    )
    exposed = {
        definition["name"]: definition
        for exposure in exposures
        for definition in catalog.visible_definitions(exposure, [])
    }

    assert exposed == expected
    assert sorted(tool.name for tool in UTILITY_TOOLS) == sorted(expected)
    for name, definition in expected.items():
        assert tool_schema(utility_tool_model(name)) == definition["schema"], name


def _sample(prop: dict[str, Any]) -> tuple[Any, Any]:
    """An argument value for *prop* and the value the CLI should parse it into."""
    if prop["type"] == "array":
        item = {key: f"{key}-1" for key in prop["items"]["properties"]}
        return [item], [list(item.values())]
    value = {"boolean": True, "string": "x1"}[prop["type"]]
    return value, value


@pytest.mark.parametrize(
    ("tool", "command", "cli_only"),
    [("booley_measure", "measure", {"json"}), ("booley_review", "review", set())],
    ids=["booley_measure", "booley_review"],
)
def test_cli_command_tools_match_cli_options(tool: str, command: str, cli_only: set[str]) -> None:
    from booley.harness.booley import _build_parser
    from booley.mcp import catalog
    from booley.mcp.measure_tool import measure_argv
    from booley.mcp.review_tool import review_argv

    to_argv = {"measure": measure_argv, "review": review_argv}[command]
    properties = catalog.utility_tool_def(tool)["schema"]["properties"]
    parser = _build_parser(_FEATURES)
    assert parser._subparsers is not None
    choices: Any = parser._subparsers._group_actions[0].choices
    dests = {action.dest for action in choices[command]._actions}
    selectors = {"help", f"_cli_project_{command}"}

    assert set(properties) - {"work_dir"} == dests - selectors - cli_only
    for name, prop in properties.items():
        value, expected = _sample(prop)
        # argv starts with the interpreter, "-m" and the module.
        parsed = parser.parse_args(to_argv({name: value})[3:])
        got = parsed._cli_project_root.value if name == "work_dir" else getattr(parsed, name)
        assert got == expected, name
