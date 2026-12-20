"""MCP schemas of the built-in Pydantic input models.

A model that mirrors CLI options declares what both surfaces share. The contract
tests keep the two in step: tests/mcp_tools/test_builtin_input_contract.py for
built-in Flows, tests/mcp_tools/test_specialist_cli_contract.py for Specialists,
tests/mcp_tools/test_utility_tool_contract.py for utility tools.
"""

from __future__ import annotations

from typing import Any, cast

from pydantic import BaseModel
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaValue
from pydantic_core import core_schema

from booley.mcp.schema_extractor import JOB_WAIT_SECONDS_PROPERTY, WORK_DIR_PROPERTY


class _McpJsonSchema(GenerateJsonSchema):
    """The MCP schema shape: fields only, and an optional field is absent, never null."""

    def field_title_should_be_set(self, schema: Any) -> bool:
        del schema
        return False

    def nullable_schema(self, schema: core_schema.NullableSchema) -> JsonSchemaValue:
        return self.generate_inner(schema["schema"])

    def default_schema(self, schema: core_schema.WithDefaultSchema) -> JsonSchemaValue:
        if schema.get("default") is None:
            return self.generate_inner(schema["schema"])
        return super().default_schema(schema)

    def model_schema(self, schema: core_schema.ModelSchema) -> JsonSchemaValue:
        generated = super().model_schema(schema)
        # A model's own title and docstring are not part of the tool's inputs.
        generated.pop("title", None)
        generated.pop("description", None)
        return generated


def _inline_refs(node: Any, definitions: dict[str, Any]) -> Any:
    """Replace each ``$ref`` in *node* with the definition it names."""
    if isinstance(node, list):
        return [_inline_refs(item, definitions) for item in cast("list[Any]", node)]
    if not isinstance(node, dict):
        return node
    mapping = cast("dict[str, Any]", node)
    if "$ref" in mapping:
        name = str(mapping["$ref"]).rsplit("/", 1)[-1]
        return _inline_refs(definitions[name], definitions)
    return {key: _inline_refs(value, definitions) for key, value in mapping.items()}


def tool_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Return the self-contained MCP input schema of *model*."""
    schema = model.model_json_schema(schema_generator=_McpJsonSchema)
    definitions = schema.pop("$defs", {})
    return _inline_refs(schema, definitions)


def input_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Return the MCP input schema of *model*, with the MCP-only fields added."""
    schema = tool_schema(model)
    schema["properties"]["work_dir"] = dict(WORK_DIR_PROPERTY)
    schema["properties"]["wait_seconds"] = dict(JOB_WAIT_SECONDS_PROPERTY)
    schema["additionalProperties"] = False
    return schema


def model_negative_flags(model: type[BaseModel]) -> dict[str, str]:
    """Return the ``--no-x`` option of each tri-state boolean field of *model*.

    MCP sends ``false`` for these as the negative flag, so a per-call value can override
    a Target default instead of being dropped.
    """
    return {
        name: "--no-" + name.replace("_", "-")
        for name, field in model.model_fields.items()
        if field.annotation == (bool | None) and field.default is None
    }
