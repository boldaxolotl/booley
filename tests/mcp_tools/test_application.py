"""Tests for Booley's MCP tool registration and validated dispatch."""

from __future__ import annotations

import asyncio
import importlib.util

import pytest
from jsonschema.exceptions import SchemaError
from mcp import MCPError
from mcp.types import INVALID_PARAMS, CallToolResult, TextContent, Tool

from booley.mcp import _bootstrap, _subprocess_runner, server


def _definition(name: str = "echo", **extra):
    return {
        "name": name,
        "description": "Echo text",
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        **extra,
    }


def _registered(definitions, calls=None, errors=None):
    calls = calls if calls is not None else []
    errors = errors if errors is not None else []

    async def dispatch(name, arguments, source, checkout, agent):
        calls.append((name, arguments, source))
        return _subprocess_runner.text_result(arguments["text"])

    tools = _bootstrap.register_tools(definitions, on_discovery_error=errors.append)
    return tools, dispatch


def test_duplicate_wrapper_types_are_removed() -> None:
    assert importlib.util.find_spec("booley.mcp.application") is None, (
        "booley.mcp.application must be removed"
    )
    removed = (
        "McpApplication",
        "McpTextBlock",
        "McpToolPayload",
        "McpToolDefinition",
        "McpInputRequired",
        "McpRequestContext",
        "McpDispatchResult",
        "UnknownMcpToolError",
    )
    for module in (server, _bootstrap):
        for name in removed:
            assert not hasattr(module, name), f"{module.__name__}.{name} still exists"


def test_catalog_is_deterministic_and_dispatches_by_name() -> None:
    calls: list[tuple] = []
    tools, dispatch = _registered([_definition("zeta"), _definition()], calls=calls)

    listed = [entry.tool for entry in tools.values()]
    assert [tool.name for tool in listed] == ["echo", "zeta"]
    assert all(isinstance(tool, Tool) for tool in listed)
    result = asyncio.run(
        _bootstrap.call_registered_tool(tools, "echo", {"text": "hello"}, dispatch=dispatch)
    )

    assert isinstance(result, CallToolResult)
    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text == "hello"
    assert result.is_error is False
    assert calls[0][0:2] == ("echo", {"text": "hello"})


def test_invalid_arguments_return_tool_error_with_json_path() -> None:
    tools, dispatch = _registered([_definition()])

    result = asyncio.run(
        _bootstrap.call_registered_tool(tools, "echo", {"text": 7}, dispatch=dispatch)
    )

    assert isinstance(result, CallToolResult)
    assert result.is_error is True
    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text.startswith("Invalid tool arguments at $.text:")


def test_unknown_tool_is_a_distinct_protocol_error() -> None:
    tools, dispatch = _registered([_definition()])

    with pytest.raises(MCPError, match=r"missing\. Available tools: echo") as exc_info:
        asyncio.run(_bootstrap.call_registered_tool(tools, "missing", {}, dispatch=dispatch))
    assert exc_info.value.error.code == INVALID_PARAMS


def test_duplicate_wire_name_fails_catalog_construction() -> None:
    with pytest.raises(ValueError, match="Duplicate"):
        _registered([_definition("echo"), _definition("echo")])


_BAD_TYPE = {"type": "definitely-not-a-json-schema-type"}


@pytest.mark.parametrize(
    ("override", "error", "message"),
    [
        ({"schema": _BAD_TYPE}, SchemaError, "definitely-not-a-json-schema-type"),
        ({"schema": None}, ValueError, "input schema must be a mapping"),
    ],
)
def test_invalid_builtin_schema_fails_startup(override, error, message) -> None:
    with pytest.raises(error, match=message):
        _registered([_definition(**override)])


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"schema": _BAD_TYPE}, None),
        *(
            ({"schema": bad}, f"input schema must be a mapping, got {type(bad).__name__}")
            for bad in (None, "not-a-schema", 7)
        ),
        ({"output_schema": "not-a-schema"}, "output schema must be a mapping, got str"),
    ],
    ids=["bad-type", "input-none", "input-str", "input-int", "output-str"],
)
def test_invalid_custom_schema_is_excluded_with_actionable_error(override, expected) -> None:
    errors: list[str] = []

    tools, _ = _registered(
        [_definition(is_custom=True, **override), _definition("valid")], errors=errors
    )

    assert list(tools) == ["valid"]
    assert len(errors) == 1 and errors[0].startswith("INVALID CUSTOM MCP SCHEMA: echo:")
    assert expected is None or expected in errors[0]


def test_valid_output_schema_is_advertised() -> None:
    output_schema = {"type": "object", "properties": {"answer": {"type": "string"}}}

    tools, _ = _registered([_definition(output_schema=output_schema)])

    assert tools["echo"].tool.output_schema == output_schema


def test_dispatch_error_preserves_text_and_structured_content() -> None:
    async def dispatch(name, arguments, source, checkout, agent):
        return _subprocess_runner.with_structured_report(
            [TextContent(type="text", text="EXIT_CODE: 2")], {"exit_code": 2}, is_error=True
        )

    def finalize(result, agent):
        return _subprocess_runner.prepend_text_block(
            result, TextContent(type="text", text="NOTICE")
        )

    tools = _bootstrap.register_tools([_definition()], on_discovery_error=pytest.fail)
    result = asyncio.run(
        _bootstrap.call_registered_tool(
            tools, "echo", {"text": "x"}, dispatch=dispatch, finalize=finalize
        )
    )

    assert isinstance(result, CallToolResult)
    assert [block.text for block in result.content] == ["NOTICE", "EXIT_CODE: 2"]
    assert result.structured_content == {
        "text": ["NOTICE", "EXIT_CODE: 2"],
        "reports": [{"exit_code": 2}],
    }
    assert next(iter(result.structured_content)) == "text"
    assert result.is_error is True


def test_explicit_older_schema_dialect_is_respected() -> None:
    definition = _definition()
    definition["schema"]["$schema"] = "http://json-schema.org/draft-07/schema#"
    tools, dispatch = _registered([definition])

    result = asyncio.run(
        _bootstrap.call_registered_tool(tools, "echo", {"text": "valid"}, dispatch=dispatch)
    )

    assert isinstance(result, CallToolResult)
    assert result.is_error is False


@pytest.mark.parametrize(
    "alternatives", [[False, False], [{"properties": {"family": False}}, False]]
)
def test_boolean_schema_alternatives_return_argument_errors(alternatives):
    tools, dispatch = _registered([_definition(schema={"oneOf": alternatives}, is_custom=True)])
    result = asyncio.run(
        _bootstrap.call_registered_tool(tools, "echo", {"family": "invalid"}, dispatch=dispatch)
    )
    assert isinstance(result, CallToolResult)
    assert result.is_error is True
    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text.startswith("Invalid tool arguments at $:")


@pytest.mark.parametrize("default", ["Path('build')", "object()"])
def test_schema_worker_preserves_valid_siblings_and_wire_defaults(tmp_path, default):
    from booley.mcp.catalog_worker import run_schema_worker
    from tests.mcp_tools.test_startup_catalog import write_endpoint

    path = write_endpoint(tmp_path, option="artifact")
    path.write_text(
        "from pathlib import Path\n"
        + path.read_text().replace(
            "parser.add_argument('--artifact', help='Current option')",
            f"parser.add_argument('--artifact', type=Path, default={default})",
        )
    )
    sibling = write_endpoint(tmp_path, name="valid_sibling")
    try:
        definitions, errors = run_schema_worker({"local_check": path, "valid_sibling": sibling})
    except RuntimeError:
        definitions, errors = [], []
    by_name = {item["name"]: item for item in definitions}
    assert "valid_sibling" in by_name, "schema worker must preserve valid endpoint definitions"
    if default.startswith("Path"):
        assert by_name["local_check"]["schema"]["properties"]["artifact"]["default"] == "build"
        assert not errors
    else:
        assert "local_check" not in by_name
        assert errors and "local_check" in errors[0]


def test_worker_failure_retains_bounded_importer_diagnostic(tmp_path):
    from booley.mcp.catalog_worker import run_schema_worker
    from tests.mcp_tools.test_startup_catalog import write_endpoint

    path = write_endpoint(tmp_path)
    path.write_text("print('schema importer diagnostic', flush=True)\nraise SystemExit(7)\n")
    with pytest.raises(RuntimeError) as raised:
        run_schema_worker({"local_check": path})
    assert "schema importer diagnostic" in str(raised.value), (
        "worker failure must retain importer diagnostic"
    )
    assert "exited 7" in str(raised.value)
