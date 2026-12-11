"""MCP tool registry for built-in and project-defined endpoints.

Scans endpoint directories for McpTool subclasses via AST parsing (no imports),
applies endpoint enablement, and returns metadata for prompt
construction.
"""

from __future__ import annotations

import ast
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.mcp.endpoint_config import endpoint_is_enabled, parse_specialist_config

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class McpToolInfo:
    """Metadata for a discovered MCP endpoint."""

    name: str
    path: str
    description: str
    code_modifying: bool = False
    # Canonical endpoint family: deterministic Flow, Specialist, or a direct
    # non-Flow MCP endpoint.
    kind: str = "mcp_tool"


# Modules in endpoint packages that must be excluded from discovery even though (or
# because) they parse as endpoint modules. Public: consumed by mcp_server.py and
# discover_mcp_tools() below.
#
# Support modules without an endpoint subclass do not belong here: discovery
# paths gate on extract_mcp_tool_info() (import-free AST check), so a helper
# module is skipped automatically. This set is only for modules that WOULD
# pass that check but must stay unregistered, plus endpoint infrastructure that
# should never be considered a candidate in the first place.
SKIP_MODULES = frozenset({"__init__", "base", "specialist", "registry"})

BUILTIN_FLOW_PACKAGES = ("sim", "lint", "synth", "fpga", "mutation")
_FLOW_BASE_NAMES = frozenset({"BooleyFlow", "BuiltinFlow", "ImplementationFlow"})
_ENDPOINT_BASE_NAMES = _FLOW_BASE_NAMES | {"McpTool", "Specialist"}


def selected_directory() -> Path | None:
    """Preserve built-in-only startup when no Project has been selected."""
    try:
        return BooleyPaths.from_ambient().checkout_dir
    except FileNotFoundError:
        return None


def custom_directory(directory: Path | None) -> Path | None:
    """Validate the retired directory boundary, including later installations."""
    if directory is None:
        return None
    current, retired = (
        booley_dir_parts.MCP_TOOLS.under(directory),
        booley_dir_parts.RETIRED_TOOLS.under(directory),
    )
    if retired.is_dir() and not current.is_dir():
        raise RuntimeError(
            f"{retired} is retired; rename it to {current} and migrate legacy `Tool` classes "
            "to McpTool, Specialist, or BooleyFlow"
        )
    return current if current.is_dir() else None


def ensure_unique_names(candidates: list[McpToolInfo]) -> None:
    """Reject ambiguous metadata before a path index could discard a duplicate."""
    if len({item.name for item in candidates}) != len(candidates):
        raise ValueError("Duplicate MCP endpoint name in discovery")


def flow_blurb(description: str) -> str:
    """Return the first sentence of a Flow description, on one line.

    Endpoint descriptions can run to paragraphs; the listing shows the lead
    sentence whole. Width fitting belongs to the table (TTY only), so piped
    output is never cut mid-sentence.
    """
    return " ".join(description.split()).split(". ", maxsplit=1)[0].strip()


def discover_mcp_tools(
    *,
    booley_src: Path | None = None,
    project_mcp_tools_dir: Path | None = None,
    specialist_config: dict[str, Any] | None = None,
    flow_config: dict[str, Any] | None = None,
    inventory: list[McpToolInfo] | None = None,
) -> list[McpToolInfo]:
    """Discover and filter available MCP endpoints.

    Args:
        booley_src: Path to the installed ``booley`` package directory.
            Defaults to the parent of this file's package.
        project_mcp_tools_dir: Project custom MCP tool directory.
        specialist_config: ``booley.toml [specialists]`` Specialist config.
        flow_config: ``booley.toml [flows]`` deterministic Flow config.
        inventory: Optional complete unfiltered metadata; an empty inventory is valid.

    Returns:
        Enabled MCP endpoints, built-ins first and then project-defined ones.
    """
    if inventory is None:
        inventory = discover_mcp_inventory(
            booley_src=booley_src, project_mcp_tools_dir=project_mcp_tools_dir
        )
    return filter_mcp_tools(
        inventory, specialist_config=specialist_config, flow_config=flow_config
    )


def discover_mcp_inventory(
    *, booley_src: Path | None = None, project_mcp_tools_dir: Path | None = None
) -> list[McpToolInfo]:
    """Read unfiltered endpoint metadata without executing Project Python."""
    if booley_src is None:
        booley_src = Path(__file__).resolve().parent.parent
    discovered = _scan_builtin_flows(booley_src / "flows")
    for package in ("mcp", "specialists"):
        discovered.extend(_scan_directory(booley_src / package, builtin=True, package=package))
    if project_mcp_tools_dir and project_mcp_tools_dir.is_dir():
        discovered.extend(_scan_directory(project_mcp_tools_dir, builtin=False))
    return discovered


def filter_mcp_tools(
    inventory: list[McpToolInfo],
    *,
    specialist_config: dict[str, Any] | None = None,
    flow_config: dict[str, Any] | None = None,
) -> list[McpToolInfo]:
    """Validate complete Specialist names and apply the shared enablement policy."""
    specialists, flows = specialist_config or {}, flow_config or {}
    parse_specialist_config(
        specialists, {info.name for info in inventory if info.kind == "specialist"}
    )
    return [
        info for info in inventory if endpoint_is_enabled(info.name, info.kind, specialists, flows)
    ]


def _scan_builtin_flows(flows_dir: Path) -> list[McpToolInfo]:
    """Discover only the explicitly registered built-in Flow packages."""
    results: list[McpToolInfo] = []
    for package_name in BUILTIN_FLOW_PACKAGES:
        flow_file = flows_dir / package_name / "flow.py"
        if not flow_file.is_file():
            logger.warning("Built-in Flow implementation missing: %s", flow_file)
            continue
        info = extract_mcp_tool_info(flow_file, builtin=True, package=f"flows/{package_name}")
        if info is None:
            logger.warning("Built-in Flow metadata missing: %s", flow_file)
            continue
        results.append(info)
    return results


def _scan_directory(endpoint_dir: Path, *, builtin: bool, package: str = "") -> list[McpToolInfo]:
    """Scan a directory for MCP endpoint subclasses via AST."""
    results: list[McpToolInfo] = []
    if not endpoint_dir.is_dir():
        return results

    for py_file in sorted(endpoint_dir.glob("*.py")):
        module_name = py_file.stem
        if module_name.startswith("_") or module_name in SKIP_MODULES:
            continue

        info = extract_mcp_tool_info(py_file, builtin=builtin, package=package)
        if info is None:
            continue

        results.append(info)

    return results


def extract_mcp_tool_info(
    py_file: Path, *, builtin: bool, package: str = ""
) -> McpToolInfo | None:
    """Extract endpoint metadata from a Python file via AST (no import).

    Public API: peer modules (mcp_server, endpoint_validation) depend on this name rather
    than reaching for a private helper (principle 9 — depend on abstractions).
    """
    try:
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
    except (SyntaxError, OSError) as e:
        logger.warning("Failed to parse %s: %s", py_file, e)
        return None

    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue

        base_names = _get_base_names(node)
        if not base_names & _ENDPOINT_BASE_NAMES:
            continue

        attrs = _extract_endpoint_metadata_attrs(node)
        if attrs["name"] and attrs["description"]:
            return _build_mcp_tool_info(
                py_file, builtin=builtin, package=package, base_names=base_names, attrs=attrs
            )

    return None


def _extract_endpoint_metadata_attrs(node: ast.ClassDef) -> dict[str, Any]:
    """Pull endpoint metadata class attributes (name/description/etc.) from a ClassDef."""
    name = ""
    description = ""
    code_modifying = False

    for item in node.body:
        # Handle both `name = "x"` (Assign) and `name: str = "x"` (AnnAssign)
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            attr_name = item.target.id
            val = _get_constant_value(item.value) if item.value else None
        elif isinstance(item, ast.Assign):
            if len(item.targets) != 1 or not isinstance(item.targets[0], ast.Name):
                continue
            attr_name = item.targets[0].id
            val = _get_constant_value(item.value)
        else:
            continue

        if attr_name == "name" and isinstance(val, str):
            name = val
        elif attr_name == "description" and isinstance(val, str):
            description = val
        elif attr_name == "code_modifying" and isinstance(val, bool):
            code_modifying = val

    return {"name": name, "description": description, "code_modifying": code_modifying}


def _build_mcp_tool_info(
    py_file: Path, *, builtin: bool, package: str, base_names: set[str], attrs: dict[str, Any]
) -> McpToolInfo:
    """Assemble MCP endpoint metadata from extracted class attributes."""
    rel_path = f"{package}/{py_file.name}" if builtin and package else str(py_file)
    if base_names & _FLOW_BASE_NAMES:
        kind = "flow"
    elif "Specialist" in base_names:
        kind = "specialist"
    else:
        kind = "mcp_tool"
    return McpToolInfo(
        name=attrs["name"],
        path=rel_path,
        description=attrs["description"],
        code_modifying=attrs["code_modifying"],
        kind=kind,
    )


def _get_base_names(classdef: ast.ClassDef) -> set[str]:
    """Extract base class names from a ClassDef AST node."""
    names: set[str] = set()
    for declared_base in classdef.bases:
        # Typed built-ins retain the same literal base name and metadata.
        base = declared_base.value if isinstance(declared_base, ast.Subscript) else declared_base
        if isinstance(base, ast.Name):
            names.add(base.id)
        elif isinstance(base, ast.Attribute):
            names.add(base.attr)
    return names


def _get_constant_value(node: ast.expr) -> Any:  # noqa: PLR0911 — one early return per AST literal kind (Constant/List/Dict/...)
    """Extract constant value from an AST node.

    Handles Constant, List/Tuple (of Constants), and Dict (of Constant
    keys/values.
    Returns None for non-literal or computed expressions.
    """
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.List):
        items = []
        for elt in node.elts:
            v = _get_constant_value(elt)
            if v is None:
                return None
            items.append(v)
        return items
    if isinstance(node, ast.Tuple):
        items = []
        for elt in node.elts:
            v = _get_constant_value(elt)
            if v is None:
                return None
            items.append(v)
        return tuple(items)
    if isinstance(node, ast.Dict):
        result = {}
        for k, v in zip(node.keys, node.values, strict=False):
            if k is None:
                return None
            kv = _get_constant_value(k)
            vv = _get_constant_value(v)
            if kv is None or vv is None:
                return None
            result[kv] = vv
        return result
    return None
