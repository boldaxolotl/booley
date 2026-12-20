"""MCP schemas of the built-in Specialists' Pydantic input models.

Each model sits beside the CLI options it mirrors and declares what both surfaces
share; tests/mcp_tools/test_specialist_cli_contract.py keeps the two in step.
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
