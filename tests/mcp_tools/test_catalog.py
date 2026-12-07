"""Catalog ownership and exposure."""

import ast
import asyncio
import os
from copy import deepcopy
from pathlib import Path

import pytest

from booley.flows.sim.coverage_point_query import COVERAGE_POINT_QUERY_CONTRACT
from booley.mcp import catalog, server
from booley.mcp.application import McpApplication
from booley.mcp.registry import discover_mcp_tools

MODES = (
    {},
    {"BOOLEY_MCP_DEVELOPER_AGENT": "1"},
    {"BOOLEY_MCP_DEVELOPER_AGENT": "1", "BOOLEY_MCP_DEBUG_TOOLS": "1"},
    {"BOOLEY_NESTED_AGENT": "1", "BOOLEY_NESTED_MCP_TOOLS": "sim"},
    {"BOOLEY_MCP_TOOLS": "lint"},
    {"BOOLEY_MCP_TOOLS": ""},
    {"BOOLEY_NESTED_AGENT": "1", "BOOLEY_NESTED_MCP_TOOLS": "sim", "BOOLEY_MCP_TOOLS": "lint"},
    {"BOOLEY_MCP_DEVELOPER_AGENT": "1", "BOOLEY_MCP_TOOLS": "lint"},
    {
        "BOOLEY_NESTED_AGENT": "1",
        "BOOLEY_NESTED_MCP_TOOLS": "coverage_evidence",
        "BOOLEY_COVERAGE_RECORD": "record",
        "BOOLEY_COVERAGE_PROJECT": "/project",
    },
)
EXPOSURE_KEYS = set().union(*MODES)


@pytest.fixture(autouse=True)
def isolated_catalog(monkeypatch):
    for key in EXPOSURE_KEYS:
        monkeypatch.delenv(key, raising=False)
    yield


def test_single_catalog_assembly_preserves_modes(monkeypatch):
    owner = getattr(catalog, "visible_definitions", None)
    assert callable(owner), "catalog assembly owner missing"
    custom = {"name": "z", "module": "custom", "schema": {}, "custom_path": "/custom.py"}
    for values in MODES:
        for key in EXPOSURE_KEYS:
            monkeypatch.delenv(key, raising=False)
        for key, value in values.items():
            monkeypatch.setenv(key, value)
        exposure = catalog.Exposure.from_mapping(os.environ)
        endpoints, errors = catalog.discover_builtin_definitions(discover_mcp_tools(), exposure)
        assert not errors
        original = deepcopy(custom)
        definitions = owner(exposure, [*endpoints, custom])
        assert custom == original
        assert definitions[-1] is custom
        assert definitions == sorted(definitions, key=lambda tool: tool["name"])
        # server.py exposes no public builder; main() runs the stdio transport.
        lifetime = server._McpLifetime(None, None)
        # Same builder as above: the application the stdio transport serves.
        tools = server._build_mcp_application([*endpoints, custom], [], lifetime).list_tools()
        assert [(t.name, t.input_schema) for t in tools] == [
            (d["name"], d["schema"]) for d in definitions
        ]


def test_server_uses_catalog_owner():
    assert not hasattr(server, "_all_mcp_tool_defs"), "server retains catalog forwarders"


@pytest.mark.parametrize(
    ("tool", "arguments", "accepted"),
    [
        ("booley_status", {"verbose": True}, False),
        ("booley_targets", {"glob": "*", "flow": "sim"}, False),
        ("booley_sleep", {"seconds": 1, "extra": 1}, False),
        ("booley_sleep", {}, False),
        ("booley_sleep", {"seconds": -1}, False),
        ("booley_sleep", {"seconds": 86401}, False),
        ("booley_sleep", {"seconds": "5"}, False),
        ("booley_status", {}, True),
        ("booley_targets", {}, True),
        ("booley_targets", {"for_flow": "sim", "glob": "soc*"}, True),
        ("booley_sleep", {"seconds": 0}, True),
        ("booley_sleep", {"seconds": 2.5}, True),
    ],
)
def test_utility_tool_schemas_validate_arguments_before_dispatch(tool, arguments, accepted):
    """Malformed utility-tool input gets a schema error and no dispatched call."""
    exposure = catalog.Exposure.from_mapping(
        {"BOOLEY_MCP_DEVELOPER_AGENT": "1", "BOOLEY_MCP_DEBUG_TOOLS": "1"}
    )
    definition = next(d for d in catalog.visible_definitions(exposure, []) if d["name"] == tool)
    calls: list[tuple[str, dict]] = []

    async def dispatch(name, received, _source):
        calls.append((name, received))
        return []

    application = McpApplication(
        [definition],
        dispatch=dispatch,
        canonicalize=lambda name: name,
        on_discovery_error=pytest.fail,
    )
    payload = asyncio.run(application.call_tool(tool, arguments))

    assert payload.is_error is not accepted
    if accepted:
        assert calls == [(tool, arguments)]
    else:
        assert payload.content[0].text.startswith("Invalid tool arguments at $")
        assert calls == []


def test_coverage_evidence_tool_def_uses_shared_query_contract() -> None:
    assert catalog.__file__ is not None
    tree = ast.parse(Path(catalog.__file__).read_text(encoding="utf-8"))
    fn = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_coverage_evidence_tool_def"
    )
    imp = {
        (n.module, a.name)
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom)
        for a in n.names
    }
    assert ("booley.flows.sim.coverage_point_query", "COVERAGE_POINT_QUERY_CONTRACT") in imp
    attrs = {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
    expected_attrs = {
        "views",
        "dispositions",
        "max_source_points",
        "max_point_limit",
        "max_context_lines",
    }
    assert expected_attrs <= attrs
    c = COVERAGE_POINT_QUERY_CONTRACT
    lists = [
        {e.value for e in n.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
        for n in ast.walk(fn)
        if isinstance(n, ast.List)
    ]
    assert not any(items in (set(c.views), set(c.dispositions)) for items in lists)

    exposure = catalog.Exposure.from_mapping(MODES[-1])
    tool_def = next(
        d for d in catalog.visible_definitions(exposure, []) if d["name"] == "coverage_evidence"
    )
    p = tool_def["schema"]["properties"]
    assert p["view"]["enum"] == list(c.views)
    assert p["disposition"]["enum"] == list(c.dispositions)
    assert (p["point_refs"]["maxItems"], p["limit"]["maximum"], p["context_lines"]["maximum"]) == (
        c.max_source_points,
        c.max_point_limit,
        c.max_context_lines,
    )

    async def dispatch(_n: str, _r: dict[str, object], _s: object) -> list[object]:
        return []

    app = McpApplication(
        [tool_def], dispatch=dispatch, canonicalize=lambda n: n, on_discovery_error=pytest.fail
    )
    ref = ["point:1"]
    cases: tuple[tuple[dict[str, object], bool], ...] = (
        ({"view": "points", "disposition": "eligible", "limit": c.max_point_limit}, True),
        (
            {
                "view": "source",
                "point_refs": ref * c.max_source_points,
                "context_lines": c.max_context_lines,
            },
            True,
        ),
        ({"view": "bogus"}, False),
        ({"view": "points", "disposition": "bogus"}, False),
        ({"view": "source", "point_refs": ref * (c.max_source_points + 1)}, False),
        ({"view": "points", "limit": c.max_point_limit + 1}, False),
        ({"view": "source", "point_refs": ref, "context_lines": c.max_context_lines + 1}, False),
    )
    for args, ok in cases:
        assert asyncio.run(app.call_tool("coverage_evidence", args)).is_error is not ok, args
