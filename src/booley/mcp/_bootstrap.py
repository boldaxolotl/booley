"""Startup MCP tool discovery and application catalog wiring."""

from __future__ import annotations

import collections
import contextlib
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from jsonschema.protocols import Validator
from jsonschema.validators import validator_for
from mcp import MCPError
from mcp.types import INVALID_PARAMS, CallToolResult, Tool

from booley.config.feature_flags import enabled_features, readable_features
from booley.core.booley_layout import BooleyLayoutError
from booley.core.boundary import BoundaryError, require_dict
from booley.core.config_paths import BooleyTomlError
from booley.mcp import (
    _job_dispatch,
    _protocol_handlers,
    _subprocess_runner,
    catalog,
    job_ownership,
)
from booley.mcp._job_dispatch import JobManager
from booley.mcp.agent_thread import AgentThread
from booley.mcp.job_lifecycle import JobActivity
from booley.mcp.job_notice import UnreadNotice
from booley.mcp.registry import custom_directory, ensure_unique_names, selected_directory

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RegisteredTool:
    """One validated MCP tool definition paired with its source metadata and validator."""

    tool: Tool
    source: Mapping[str, Any]
    validator: Validator


ToolDispatch = Callable[
    [str, dict[str, Any], Mapping[str, Any], Path | None, AgentThread | None],
    Awaitable[CallToolResult],
]
ToolFinalize = Callable[[CallToolResult, AgentThread | None], CallToolResult]
ToolInvoker = Callable[
    [str, dict[str, Any], Path | None, AgentThread | None], Awaitable[CallToolResult]
]


def exposure() -> catalog.Exposure:
    # Startup exposure: unreadable configuration keeps every gate closed,
    # while validate_features() reports an invalid [features] table at startup.
    return replace(catalog.Exposure.from_mapping(os.environ), features=readable_features())


def validate_features() -> None:
    """Refuse to start on an invalid ``[features]`` table, like an invalid ``[specialists]``."""
    with contextlib.suppress(BooleyLayoutError, OSError, BooleyTomlError):
        enabled_features()


def discover_booley_mcp_tools() -> tuple[list[dict[str, Any]], list[str]]:
    """Import endpoint classes and extract MCP tool definitions.

    Uses ``discover_mcp_tools()`` for filtering (respects booley.toml allowlists),
    then imports + extracts schemas only for surviving endpoints.
    Handles built-ins and custom endpoints from ``.booley/config/mcp_tools/``.

    Returns (MCP tools, errors) where:
      - MCP tools: list of dicts {name, module, description, schema}
      - errors: list of human-readable failure messages (empty on success)
    """
    from booley.mcp.registry import discover_mcp_tools

    project_mcp_tools_dir = get_project_mcp_tools_dir()
    specialist_config, flow_config = get_endpoint_config()
    filtered_endpoints = discover_mcp_tools(
        project_mcp_tools_dir=project_mcp_tools_dir,
        specialist_config=specialist_config,
        flow_config=flow_config,
    )
    ensure_unique_names(filtered_endpoints)
    allowed_names = {t.name for t in filtered_endpoints}

    custom_mcp_tool_paths = index_custom_mcp_tools(project_mcp_tools_dir, allowed_names)
    builtin_results, builtin_errors = catalog.discover_builtin_definitions(
        filtered_endpoints, exposure()
    )
    custom_results, custom_errors = discover_custom_mcp_tools(custom_mcp_tool_paths)
    results = builtin_results + custom_results
    errors = builtin_errors + custom_errors
    return results, errors


def index_custom_mcp_tools(
    project_mcp_tools_dir: Path | None, allowed_names: set[str]
) -> dict[str, Path]:
    """Build path index for custom MCP tools that passed the allowlist filter."""
    custom_mcp_tool_paths: dict[str, Path] = {}
    if not project_mcp_tools_dir or not project_mcp_tools_dir.is_dir():
        return custom_mcp_tool_paths
    for py_file in project_mcp_tools_dir.glob("*.py"):
        if py_file.stem.startswith("_"):
            continue
        from booley.mcp.registry import extract_mcp_tool_info

        info = extract_mcp_tool_info(py_file)
        if info and info.name in allowed_names:
            custom_mcp_tool_paths[info.name] = py_file
    return custom_mcp_tool_paths


def discover_custom_mcp_tools(
    custom_mcp_tool_paths: dict[str, Path],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Import custom MCP tool files and extract schemas.

    Returns (results, errors).
    """
    from booley.mcp.catalog_worker import run_schema_worker

    definitions, errors = run_schema_worker(custom_mcp_tool_paths)
    return [item for item in definitions if catalog.tool_visible(item["name"], exposure())], errors


def get_project_mcp_tools_dir() -> Path | None:
    """Resolve custom endpoints through the runtime-selected Booley Directory."""
    return custom_directory(selected_directory())


def get_endpoint_config() -> tuple[dict[str, Any], dict[str, Any]]:
    from booley.mcp.endpoint_config import get_endpoint_config as _get_endpoint_config

    return _get_endpoint_config()


def log_discovery_errors(mcp_tools: list[dict[str, Any]], discovery_errors: list[str]) -> None:
    """Log and print MCP tool discovery failures to stderr."""
    logger.error(
        "MCP TOOL DISCOVERY FAILURES (%d endpoints failed to load):\n  %s",
        len(discovery_errors),
        "\n  ".join(discovery_errors),
    )
    print(
        f"[mcp] ERROR: {len(discovery_errors)} endpoint(s) failed to load. "
        f"Only {len(mcp_tools)} MCP tools available. Failures:",
        file=sys.stderr,
        flush=True,
    )
    for err in discovery_errors:
        print(f"[mcp]   - {err}", file=sys.stderr, flush=True)


def build_mcp_tool_index(mcp_tools: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Build name -> mcp_tool_def lookup for Booley + B-Wave MCP tools."""
    index: dict[str, dict[str, Any]] = {}
    for t in mcp_tools:
        index[t["name"]] = t
    if catalog.tool_visible(catalog.BWAVE_MCP_TOOL_NAME, exposure()):
        index[catalog.BWAVE_MCP_TOOL_NAME] = catalog.utility_tool_def(catalog.BWAVE_MCP_TOOL_NAME)
    return index


def _create_job_manager(
    lifetime: JobActivity, mcp_tool_index: Mapping[str, Mapping[str, Any]]
) -> JobManager:
    jobs = _job_dispatch.JobManager(lifetime)
    jobs.seed_endpoint_kinds(mcp_tool_index)
    return jobs


def _register_tool(entries: dict[str, RegisteredTool], source: Mapping[str, Any]) -> None:
    name = str(source["name"])
    if name in entries:
        raise ValueError(f"Duplicate MCP wire name: {name!r}")
    schema = require_dict(source.get("schema"), field=f"MCP tool {name!r} input schema")
    validator_type = validator_for(schema, default=Draft202012Validator)
    validator_type.check_schema(schema)
    output_schema = source.get("output_schema")
    if output_schema is not None:
        output_schema = require_dict(output_schema, field=f"MCP tool {name!r} output schema")
        output_validator = validator_for(output_schema, default=Draft202012Validator)
        output_validator.check_schema(output_schema)
    tool = Tool(
        name=name,
        description=str(source.get("description") or ""),
        input_schema=schema,
        output_schema=output_schema,
    )
    entries[name] = RegisteredTool(tool=tool, source=source, validator=validator_type(schema))


def register_tools(
    definitions: Iterable[Mapping[str, Any]], *, on_discovery_error: Callable[[str], None]
) -> dict[str, RegisteredTool]:
    """Validate MCP tool schemas and return registered tools in sorted wire-name order."""
    entries: dict[str, RegisteredTool] = {}
    for source in definitions:
        try:
            _register_tool(entries, source)
        except (BoundaryError, SchemaError) as exc:
            if not source.get("is_custom"):
                raise
            name = str(source.get("name") or "<unnamed>")
            detail = exc.message if isinstance(exc, SchemaError) else str(exc)
            on_discovery_error(f"INVALID CUSTOM MCP SCHEMA: {name}: {detail}")
    return {name: entries[name] for name in sorted(entries)}


def _with_routed_work_dir(
    arguments: dict[str, Any], schema: Mapping[str, Any], checkout: Path
) -> dict[str, Any]:
    """Fill an absent or empty ``work_dir`` with the caller's checkout after validation."""
    if arguments.get("work_dir") or "work_dir" not in schema.get("properties", {}):
        return arguments
    return {**arguments, "work_dir": str(checkout)}


def _format_validation_error(error: ValidationError) -> str:
    """Render one rejected argument without echoing its possibly-sensitive value."""
    path = "$"
    for part in error.absolute_path:
        path += f"[{part}]" if isinstance(part, int) else f".{part}"
    return f"Invalid tool arguments at {path}: {error.message}"


async def call_registered_tool(
    tools: Mapping[str, RegisteredTool],
    name: str,
    arguments: dict[str, Any],
    *,
    dispatch: ToolDispatch,
    checkout: Path | None = None,
    agent: AgentThread | None = None,
    finalize: ToolFinalize | None = None,
) -> CallToolResult:
    """Validate and dispatch one tool call, then mirror the final text into structured content."""
    entry = tools.get(name)
    if entry is None:
        raise MCPError(
            INVALID_PARAMS, f"Unknown MCP tool: {name}. Available tools: {', '.join(tools)}"
        )
    error = next(entry.validator.iter_errors(arguments), None)
    if error is not None:
        result = _subprocess_runner.error_result(_format_validation_error(error))
    else:
        if checkout is not None:
            arguments = _with_routed_work_dir(arguments, entry.tool.input_schema, checkout)
        result = await dispatch(name, arguments, entry.source, checkout, agent)
    if finalize is not None:
        result = finalize(result, agent)
    return _subprocess_runner.mirror_text(result)


def _make_tool_dispatch(
    *, jobs: JobManager, status_names: list[str], call_counts: dict[str, int], identity: str
) -> ToolDispatch:
    async def dispatch(
        name: str,
        arguments: dict[str, Any],
        tool_def: Mapping[str, Any],
        checkout: Path | None,
        agent: AgentThread | None,
    ) -> CallToolResult:
        unprepared = await _protocol_handlers.unprepared_target(name, arguments, checkout)
        result = await _protocol_handlers.dispatch_tool(
            name,
            arguments,
            tool_def,
            jobs=jobs,
            status_mcp_tool_names=status_names,
            mcp_tool_call_counts=call_counts,
            checkout=checkout,
            agent=agent,
            server_identity=identity,
        )
        return _protocol_handlers.prepend_unprepared_warning(result, unprepared)

    return dispatch


def build_mcp_dispatch(
    mcp_tools: list[dict[str, Any]],
    discovery_errors: list[str],
    lifetime: JobActivity,
    *,
    server_identity: str | None = None,
) -> tuple[list[Tool], ToolInvoker]:
    """Build the validated MCP tool list and bound dispatcher.

    *server_identity* names the owner of Jobs this server starts (see
    :mod:`booley.mcp.job_ownership`); a client-spawned server derives its own.
    """
    identity = server_identity or job_ownership.server_identity()
    mcp_tool_index = build_mcp_tool_index(mcp_tools)
    jobs = _create_job_manager(lifetime, mcp_tool_index)
    notice = UnreadNotice(jobs)
    tools = register_tools(
        catalog.visible_definitions(exposure(), mcp_tools),
        on_discovery_error=discovery_errors.append,
    )
    dispatch = _make_tool_dispatch(
        jobs=jobs,
        status_names=[name for name in tools if name in mcp_tool_index],
        call_counts=collections.defaultdict(int),
        identity=identity,
    )

    def append_unread_notice(result: CallToolResult, agent: AgentThread | None) -> CallToolResult:
        return notice.append(result, job_ownership.caller_for(identity, agent))

    async def call_tool(
        name: str,
        arguments: dict[str, Any],
        checkout: Path | None = None,
        agent: AgentThread | None = None,
    ) -> CallToolResult:
        return await call_registered_tool(
            tools,
            name,
            arguments,
            dispatch=dispatch,
            checkout=checkout,
            agent=agent,
            finalize=append_unread_notice,
        )

    return [entry.tool for entry in tools.values()], call_tool


def build_mcp_catalog(
    lifetime: JobActivity, server_identity: str | None = None
) -> tuple[list[Tool], ToolInvoker, list[dict[str, Any]], list[str]]:
    """Discover and validate the startup catalog shared by the server and probes."""
    mcp_tools, discovery_errors = discover_booley_mcp_tools()
    logger.info("Discovered %d Booley MCP tools", len(mcp_tools))
    tools, call_tool = build_mcp_dispatch(
        mcp_tools, discovery_errors, lifetime, server_identity=server_identity
    )
    return tools, call_tool, mcp_tools, discovery_errors
