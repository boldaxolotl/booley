"""MCP schemas of the built-in endpoints' Pydantic input models.

Each model declares what the MCP and CLI surfaces share;
tests/mcp_tools/test_builtin_input_contract.py keeps the two in step.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaMode, JsonSchemaValue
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

    def generate(
        self, schema: core_schema.CoreSchema, mode: JsonSchemaMode = "validation"
    ) -> JsonSchemaValue:
        generated = super().generate(schema, mode)
        # The model's own title and docstring are not part of the tool's inputs.
        generated.pop("title", None)
        generated.pop("description", None)
        return generated


def input_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Return the MCP input schema of *model*, with the MCP-only fields added."""
    schema = model.model_json_schema(schema_generator=_McpJsonSchema)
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
