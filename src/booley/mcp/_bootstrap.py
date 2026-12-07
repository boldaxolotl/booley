"""Startup MCP tool discovery and application catalog wiring."""

from __future__ import annotations

import collections
import contextlib
import logging
import os
import sys
import tomllib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from booley.config.feature_flags import enabled_features, readable_features
from booley.core.booley_layout import BooleyLayoutError
from booley.mcp import _job_dispatch, _protocol_handlers, catalog, job_ownership
from booley.mcp._job_dispatch import JobManager
from booley.mcp._subprocess_runner import McpToolContent
from booley.mcp.application import (
    McpApplication,
    McpInputRequired,
    McpRequestContext,
    McpToolPayload,
)
from booley.mcp.job_lifecycle import JobActivity
from booley.mcp.job_notice import UnreadNotice
from booley.mcp.registry import custom_directory, ensure_unique_names, selected_directory

logger = logging.getLogger(__name__)


def exposure() -> catalog.Exposure:
    # Startup exposure: unreadable configuration keeps every gate closed,
    # while validate_features() reports an invalid [features] table at startup.
    return replace(catalog.Exposure.from_mapping(os.environ), features=readable_features())


def validate_features() -> None:
    """Refuse to start on an invalid ``[features]`` table, like an invalid ``[specialists]``."""
    with contextlib.suppress(BooleyLayoutError, OSError, tomllib.TOMLDecodeError):
        enabled_features()


def discover_booley_mcp_tools() -> tuple[list[dict[str, Any]], list[str]]:
    """Import endpoint classes and extract MCP tool definitions.

    Uses ``discover_mcp_tools()`` for filtering (respects booley.toml allowlists),
    then imports + extracts schemas only for surviving endpoints.
    Handles built-ins and custom endpoints from ``.booley/mcp_tools/``.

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

        info = extract_mcp_tool_info(py_file, builtin=False)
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
    for t in [
        tool for tool in catalog.BWAVE_MCP_TOOLS if catalog.tool_visible(tool["name"], exposure())
    ]:
        index[t["name"]] = t
    return index


def _create_job_manager(
    lifetime: JobActivity, mcp_tool_index: Mapping[str, Mapping[str, Any]]
) -> JobManager:
    jobs = _job_dispatch.JobManager(lifetime)
    jobs.seed_endpoint_kinds(mcp_tool_index)
    return jobs


def _application_dispatchers(
    *,
    jobs: JobManager,
    status_mcp_tool_names: list[str],
    mcp_tool_call_counts: dict[str, int],
    server_identity: str,
) -> tuple[
    Callable[
        [str, dict[str, Any], Mapping[str, Any]], Awaitable[McpToolContent | McpInputRequired]
    ],
    Callable[
        [str, dict[str, Any], Mapping[str, Any], McpRequestContext],
        Awaitable[McpToolContent | McpInputRequired],
    ],
]:
    """Build the context-free and request-context dispatch callbacks for McpApplication."""

    async def dispatch(
        name: str, arguments: dict[str, Any], mcp_tool_def: Mapping[str, Any]
    ) -> McpToolContent | McpInputRequired:
        return await _protocol_handlers.dispatch_application_tool(
            name,
            arguments,
            mcp_tool_def,
            jobs=jobs,
            status_mcp_tool_names=status_mcp_tool_names,
            mcp_tool_call_counts=mcp_tool_call_counts,
            server_identity=server_identity,
        )

    async def request_dispatch(
        name: str,
        arguments: dict[str, Any],
        mcp_tool_def: Mapping[str, Any],
        context: McpRequestContext,
    ) -> McpToolContent | McpInputRequired:
        return await _protocol_handlers.dispatch_application_tool(
            name,
            arguments,
            mcp_tool_def,
            jobs=jobs,
            status_mcp_tool_names=status_mcp_tool_names,
            mcp_tool_call_counts=mcp_tool_call_counts,
            server_identity=server_identity,
            request_context=context,
        )

    return dispatch, request_dispatch


def build_mcp_application(
    mcp_tools: list[dict[str, Any]],
    discovery_errors: list[str],
    lifetime: JobActivity,
    *,
    server_identity: str | None = None,
) -> McpApplication:
    """Build the SDK-independent catalog and endpoint dispatcher.

    *server_identity* names the owner of Jobs this server starts (see
    :mod:`booley.mcp.job_ownership`); a client-spawned server derives its own.
    """
    server_identity = server_identity or job_ownership.server_identity()
    from booley.targets.flow_names import canonical

    mcp_tool_index = build_mcp_tool_index(mcp_tools)
    status_mcp_tool_names: list[str] = []
    jobs = _create_job_manager(lifetime, mcp_tool_index)
    mcp_tool_call_counts: dict[str, int] = collections.defaultdict(int)
    dispatch, request_dispatch = _application_dispatchers(
        jobs=jobs,
        status_mcp_tool_names=status_mcp_tool_names,
        mcp_tool_call_counts=mcp_tool_call_counts,
        server_identity=server_identity,
    )
    notice = UnreadNotice(jobs)

    def append_unread_notice(
        payload: McpToolPayload, context: McpRequestContext
    ) -> McpToolPayload:
        """End every tool response with the caller's finished-but-unread Jobs."""
        return notice.append(payload, job_ownership.caller_for(server_identity, context))

    application = McpApplication(
        catalog.visible_definitions(exposure(), mcp_tools),
        dispatch=dispatch,
        canonicalize=canonical,
        on_discovery_error=discovery_errors.append,
        request_dispatch=request_dispatch,
        finalize=append_unread_notice,
    )
    status_mcp_tool_names.extend(
        tool.name for tool in application.list_tools() if tool.name in mcp_tool_index
    )
    return application


def build_mcp_catalog(
    lifetime: JobActivity, server_identity: str | None = None
) -> tuple[McpApplication, list[dict[str, Any]], list[str]]:
    """Discover and validate the startup catalog shared by the server and probes."""
    mcp_tools, discovery_errors = discover_booley_mcp_tools()
    logger.info("Discovered %d Booley MCP tools", len(mcp_tools))
    application = build_mcp_application(
        mcp_tools, discovery_errors, lifetime, server_identity=server_identity
    )
    return application, mcp_tools, discovery_errors
