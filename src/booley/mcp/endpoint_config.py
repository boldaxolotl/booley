"""Shared endpoint visibility configuration without MCP server imports."""

import tomllib
from collections.abc import Collection, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from booley.audit.project_schema import audit_specialist_table
from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.boundary import BoundaryError, as_dict, require_dict


class EndpointConfigError(ValueError):
    """Project capability settings cannot safely be used for execution."""


def parse_specialist_config(
    config: Any, specialist_names: Collection[str] | None = None
) -> dict[str, Any]:
    """Apply the same Specialist schema at audit and execution boundaries."""
    audit = audit_specialist_table({"specialists": config}, specialist_names)
    if audit.health.fail_count:
        raise EndpointConfigError(
            "; ".join(f"{item.message}; {item.fix}" for item in audit.findings)
        )
    return as_dict(config) or {}


def parse_endpoint_config(data: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Select capability configuration and reject retired visibility tables."""
    for retired in ("tools", "mcp_tools"):
        if retired in data:
            raise EndpointConfigError(
                f"booley.toml [{retired}] is retired; move deterministic settings "
                "to [flows.*] and Specialist settings to [specialists.*]; "
                "remove direct MCP endpoint settings (these have no Project enable switch); "
                "prefix a custom direct endpoint's filename with '_' to disable its discovery"
            )
    specialists = parse_specialist_config(data.get("specialists", {}))
    try:
        flows = require_dict(data.get("flows", {}), field="booley.toml [flows]")
    except BoundaryError as exc:
        raise EndpointConfigError(str(exc)) from exc
    return specialists, flows


_BOOLEY_TOML_DEPTH = len(PurePosixPath(booley_dir_parts.BOOLEY_TOML.pattern).parts)


def read_endpoint_config(
    path: Path, *, specialist_names: Collection[str] | None = None, booley_dir: Path | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read optional configuration, failing closed on unreadable or invalid content."""
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        return {}, {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise EndpointConfigError(f"Cannot read {path}: {exc}") from exc
    specialists, flows = parse_endpoint_config(data)
    if specialist_names is not None:
        parse_specialist_config(specialists, specialist_names)
    elif specialists:
        from booley.mcp.registry import discover_mcp_tools

        resolved_booley_dir = (
            booley_dir if booley_dir is not None else path.parents[_BOOLEY_TOML_DEPTH - 1]
        )
        discover_mcp_tools(
            project_mcp_tools_dir=booley_dir_parts.MCP_TOOLS.under(resolved_booley_dir),
            specialist_config=specialists,
            flow_config=flows,
        )
    return specialists, flows


def get_endpoint_config(project_root: Path | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load ``[specialists]`` and ``[flows]`` from booley.toml."""
    try:
        paths = (
            BooleyPaths.for_checkout(project_root)
            if project_root is not None
            else BooleyPaths.from_ambient()
        )
    except FileNotFoundError:
        return {}, {}
    return read_endpoint_config(
        paths.path(booley_dir_parts.BOOLEY_TOML), booley_dir=paths.checkout_dir
    )


def endpoint_is_enabled(
    name: str, kind: str, specialist_config: Mapping[str, Any], flow_config: Mapping[str, Any]
) -> bool:
    """Apply capability opt-outs while keeping direct MCP endpoints available."""
    namespace = {"flow": flow_config, "specialist": specialist_config}.get(kind, {})
    entry = as_dict(namespace.get(name)) or {}
    return entry.get("enabled") is not False
