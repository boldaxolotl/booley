"""MCP schema and legacy extension adaptation for deterministic Flows."""

from collections.abc import Callable
from typing import Any

from booley.flows.base import BuiltinFlow
from booley.flows.builtin_cli import build_parser
from booley.mcp.input_models import input_schema, model_negative_flags
from booley.mcp.registry import builtin_input_model
from booley.mcp.schema_extractor import (
    JOB_WAIT_SECONDS_PROPERTY,
    SPECIALIST_CLI_ONLY_DESTS,
    extract_schema,
    negative_flags,
)

# Any: a JSON Schema's values are arbitrary JSON.
_SchemaHook = Callable[[], dict[str, Any]]


def _specialist_schema(endpoint: Any) -> dict[str, Any]:
    """Keep Specialist runtime controls private, including custom schema hooks."""
    hook: _SchemaHook | None = getattr(endpoint, "mcp_schema", None)
    extracted = extract_schema(endpoint._parser)
    if not callable(hook):
        return extracted
    schema = hook()
    properties = schema.setdefault("properties", {})
    for dest in SPECIALIST_CLI_ONLY_DESTS:
        properties.pop(dest, None)
    if "required" in schema:
        schema["required"] = [dest for dest in schema["required"] if dest in properties]
    schema["additionalProperties"] = False
    return schema


def flow_negative_flags(endpoint: Any) -> dict[str, str]:
    """Return the negative option string of each paired boolean the endpoint parses.

    A built-in's come from its input model. Any other endpoint's are taken from the
    parser that parses the call, so ``false`` over MCP reaches the endpoint as
    ``--no-x`` even when a custom schema hook shapes the schema.
    """
    model = builtin_input_model(type(endpoint))
    if model is not None:
        return model_negative_flags(model)
    parser = build_parser(endpoint) if isinstance(endpoint, BuiltinFlow) else endpoint._parser
    return negative_flags(parser)


def _with_wait_seconds(schema: dict[str, Any], endpoint: Any) -> dict[str, Any]:
    """Expose optional ``wait_seconds`` on every memory-admitted MCP endpoint schema."""
    if (
        not endpoint._memory_admitted()
        or not isinstance(schema, dict)
        or not isinstance(schema.get("properties", {}), dict)
    ):
        return schema
    updated = dict(schema)
    properties = dict(schema.get("properties", {}))
    properties["wait_seconds"] = dict(JOB_WAIT_SECONDS_PROPERTY)
    updated["properties"] = properties
    if isinstance(updated.get("required"), list):
        updated["required"] = [name for name in updated["required"] if name != "wait_seconds"]
    return updated


def flow_schema(endpoint: Any) -> dict[str, Any]:
    """Keep MCP schema policy out of deterministic Flow implementations."""
    model = builtin_input_model(type(endpoint))
    if model is not None:
        return input_schema(model)
    if getattr(endpoint, "endpoint_kind", None) == "specialist":
        return _with_wait_seconds(_specialist_schema(endpoint), endpoint)
    if not isinstance(endpoint, BuiltinFlow):
        hook: _SchemaHook | None = getattr(endpoint, "mcp_schema", None)
        schema = hook() if callable(hook) else extract_schema(endpoint._parser)
        return _with_wait_seconds(schema, endpoint)
    # A Project's own subclass of a built-in Flow class has no input model.
    schema = extract_schema(build_parser(endpoint))
    schema["additionalProperties"] = False
    return _with_wait_seconds(schema, endpoint)
