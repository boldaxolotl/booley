"""MCP tool registry for built-in and project-defined endpoints.

Built-in endpoints come from the static ``BUILTIN_ENDPOINTS`` table. Project
endpoint metadata is read from source via AST parsing (no imports). Applies
endpoint enablement and returns metadata for prompt construction.

Built-ins come from the table without reading or importing their classes; a
test compares each entry with its class. Project endpoints are
``config/mcp_tools/*.py`` in the selected Booley Directory, listed after the
built-ins. They are read with ``ast`` and never imported. Files whose name
starts with ``_`` and the ``SKIP_MODULES`` names are skipped. A file registers
the first class with a direct base named ``BooleyFlow``, ``Specialist``, or
``McpTool`` (or a built-in Flow base) and literal ``name`` and ``description``
strings; a class that reaches those bases only through a base of your own is
not found. The protocol utilities (``booley_status`` and the like) are not
endpoints: ``UTILITY_TOOLS`` names them with their Pydantic input models, and
``booley.mcp.catalog`` decides which are visible. The MCP server evaluates
discovery and visibility once at startup, and ``ensure_unique_names`` refuses two enabled
endpoints of one name, so a custom endpoint that reuses a built-in name blocks
server startup until it is renamed and the server restarts. A
``[specialists.<name>]`` table that names no discovered Specialist is rejected.
"""

from __future__ import annotations

import ast
import importlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.mcp.endpoint_config import endpoint_is_enabled, parse_specialist_config

if TYPE_CHECKING:
    from pydantic import BaseModel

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
    # "module:Class" of the Pydantic input model behind the MCP schema. A string,
    # so listing endpoints imports neither pydantic nor the endpoint.
    input_model: str = ""

    @property
    def module_name(self) -> str:
        """The module of a built-in entry, whose ``path`` is relative to ``booley``."""
        return "booley." + self.path.removesuffix(".py").replace("/", ".")


# Modules in the Project MCP tools folder that must be excluded from discovery even
# though (or because) they parse as endpoint modules.
#
# Support modules without an endpoint subclass do not belong here: discovery
# gates on extract_mcp_tool_info() (import-free AST check), so a helper module
# is skipped automatically. This set is only for modules that WOULD pass that
# check but must stay unregistered, plus endpoint infrastructure names that
# should never be considered a candidate in the first place.
SKIP_MODULES = frozenset({"__init__", "base", "specialist", "registry"})

_FLOW_BASE_NAMES = frozenset({"BooleyFlow", "BuiltinFlow", "ImplementationFlow"})
_ENDPOINT_BASE_NAMES = _FLOW_BASE_NAMES | {"McpTool", "Specialist"}

# The built-in Flows and Specialists, in discovery order. Each entry repeats its
# endpoint class's metadata so discovery imports nothing;
# tests/mcp_tools/test_registry.py ties every entry to its class.
BUILTIN_ENDPOINTS: tuple[McpToolInfo, ...] = (
    McpToolInfo(
        name="sim",
        path="flows/sim/flow.py",
        description=(
            "Run RTL simulation for one or more Targets. Set mode=elab_only to "
            "compile, elaborate, and link the ordinary untraced simulator image "
            "without running tests, or mode=elab_only_standalone to add the "
            "reusable-module sweep. "
            "Do NOT use --trace for initial pass/fail checks — tracing adds "
            "overhead and is only useful after a failure, when you need waveforms "
            "for debugging via the B-Wave (`bwave`) MCP tool."
        ),
        kind="flow",
        input_model="booley.flows.flow_inputs:SimInput",
    ),
    McpToolInfo(
        name="lint",
        path="flows/lint/flow.py",
        description=(
            "Run lint for one or more Targets. The linter comes from the "
            "resolved Target's flow_options.tool (Verilator or Verible)."
        ),
        kind="flow",
        input_model="booley.flows.flow_inputs:LintInput",
    ),
    McpToolInfo(
        name="synth",
        path="flows/synth/flow.py",
        description=(
            "Run ASIC synthesis for one or more Targets with optional baseline comparison. "
            "This is a QUICK PPA (power/performance/area) ESTIMATE to optimize RTL "
            "against — not tape-out sign-off (which is out of scope for Booley), "
            "whatever engine backs it. "
            "Design timing constraints (clock period, I/O delays, false/multicycle "
            "paths) come from the Target's `file_type: SDC` fileset in the .core, "
            "NOT booley.toml: add an SDC file with your create_clock / "
            "set_input_delay / set_output_delay / set_false_path to the Target. A "
            "physical Target with NO SDC is a hard configuration error; logical "
            "synthesis remains valid without timing constraints. "
            "Persistent ppa_profile (compact|balanced|max_frequency), flatten, "
            "frontend, synth_mode, and advanced_settings_yosys/advanced_settings_openroad "
            "recipe knobs belong in the selected .core Target's flow_options. "
            "Per-call flags can override ppa_profile, flatten, frontend, and expert "
            'backend settings. synth_mode: "logical" lowers a physical Target to Yosys-only '
            "synthesis for one call (mapped area and estimated Fmax): use it for area-only "
            "exploration, and run physical for timing, Fmax, changes on the critical path, "
            'and anything measured; "physical" on a logical Target is refused. '
            "[flows.synth] in "
            "booley.toml is only for enablement, verdict, and report "
            "policy such as enabled, timeout_ms, fail_on_timing_violation, and "
            "timing_report_paths."
        ),
        kind="flow",
        input_model="booley.flows.flow_inputs:SynthInput",
    ),
    McpToolInfo(
        name="fpga",
        path="flows/fpga/flow.py",
        description=(
            "Run FPGA implementation for one or more Targets with optional baseline comparison"
        ),
        kind="flow",
        input_model="booley.flows.flow_inputs:FpgaInput",
    ),
    McpToolInfo(
        name="mutation",
        path="flows/mutation/flow.py",
        description=(
            "Deterministic mutation testing: seeded Mutants from fixed Mutation "
            "Operators, each built and tested in isolation"
        ),
        kind="flow",
        input_model="booley.flows.flow_inputs:MutationInput",
    ),
    McpToolInfo(
        name="coverage_analyst",
        path="specialists/coverage_analyst.py",
        description=(
            "Explain one exact coverage.json Coverage Record and propose advisory next steps"
        ),
        kind="specialist",
        input_model="booley.specialists.coverage_analyst:CoverageAnalystInput",
    ),
    McpToolInfo(
        name="reviewer",
        path="specialists/reviewer.py",
        description=(
            "Single-focus code review: reports issues by severity. Run one full review, then pass "
            "its evidence file as recheck until its findings are fixed; run another full review "
            "only on purpose, not as the check that ends the loop. A recheck may propose waivers "
            "with waive, [finding ID, reason] pairs; the Reviewer accepts or refuses each."
        ),
        kind="specialist",
        input_model="booley.specialists.reviewer:ReviewerInput",
    ),
)


@dataclass(frozen=True)
class UtilityTool:
    """A built-in MCP tool that is not an endpoint."""

    name: str
    # "module:Class", as McpToolInfo.input_model: reading the table imports no model.
    input_model: str


_UTILITY_INPUTS = "booley.mcp.utility_inputs"

UTILITY_TOOLS: tuple[UtilityTool, ...] = (
    UtilityTool("bwave", f"{_UTILITY_INPUTS}:BwaveInput"),
    UtilityTool("booley_status", f"{_UTILITY_INPUTS}:StatusInput"),
    UtilityTool("booley_report", f"{_UTILITY_INPUTS}:ReportInput"),
    UtilityTool("booley_poll", f"{_UTILITY_INPUTS}:PollInput"),
    UtilityTool("booley_cancel", f"{_UTILITY_INPUTS}:CancelInput"),
    UtilityTool("booley_targets", f"{_UTILITY_INPUTS}:TargetsInput"),
    UtilityTool("booley_measure", "booley.mcp.measure_tool:MeasureInput"),
    UtilityTool("booley_review", "booley.mcp.review_tool:ReviewInput"),
    UtilityTool("coverage_evidence", f"{_UTILITY_INPUTS}:CoverageEvidenceInput"),
)


def utility_tool_model(name: str) -> type[BaseModel]:
    """Import and return the input model of the utility tool *name*."""
    models = {tool.name: tool.input_model for tool in UTILITY_TOOLS}
    module, _, class_name = models[name].partition(":")
    return getattr(importlib.import_module(module), class_name)


def builtin_input_model(endpoint_class: type) -> type[BaseModel] | None:
    """Return the input model of a built-in endpoint class, or None for any other class.

    A subclass defined outside the built-in's module keeps its own schema.
    """
    name = getattr(endpoint_class, "name", None)
    for entry in BUILTIN_ENDPOINTS:
        if entry.name == name and entry.module_name == endpoint_class.__module__:
            module, _, class_name = entry.input_model.partition(":")
            return getattr(importlib.import_module(module), class_name)
    return None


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
    project_mcp_tools_dir: Path | None = None,
    specialist_config: dict[str, Any] | None = None,
    flow_config: dict[str, Any] | None = None,
    inventory: list[McpToolInfo] | None = None,
) -> list[McpToolInfo]:
    """Discover and filter available MCP endpoints.

    Args:
        project_mcp_tools_dir: Project custom MCP tool directory.
        specialist_config: ``booley.toml [specialists]`` Specialist config.
        flow_config: ``booley.toml [flows]`` deterministic Flow config.
        inventory: Optional complete unfiltered metadata; an empty inventory is valid.

    Returns:
        Enabled MCP endpoints, built-ins first and then project-defined ones.
    """
    if inventory is None:
        inventory = discover_mcp_inventory(project_mcp_tools_dir=project_mcp_tools_dir)
    return filter_mcp_tools(
        inventory, specialist_config=specialist_config, flow_config=flow_config
    )


def discover_mcp_inventory(*, project_mcp_tools_dir: Path | None = None) -> list[McpToolInfo]:
    """Read unfiltered endpoint metadata without executing Project Python."""
    discovered = list(BUILTIN_ENDPOINTS)
    if project_mcp_tools_dir:
        discovered.extend(_scan_directory(project_mcp_tools_dir))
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


def _scan_directory(endpoint_dir: Path) -> list[McpToolInfo]:
    """Scan a directory for MCP endpoint subclasses via AST."""
    results: list[McpToolInfo] = []
    if not endpoint_dir.is_dir():
        return results

    for py_file in sorted(endpoint_dir.glob("*.py")):
        module_name = py_file.stem
        if module_name.startswith("_") or module_name in SKIP_MODULES:
            continue

        info = extract_mcp_tool_info(py_file)
        if info is None:
            continue

        results.append(info)

    return results


def extract_mcp_tool_info(py_file: Path) -> McpToolInfo | None:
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
            return _build_mcp_tool_info(py_file, base_names=base_names, attrs=attrs)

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
    py_file: Path, *, base_names: set[str], attrs: dict[str, Any]
) -> McpToolInfo:
    """Assemble MCP endpoint metadata from extracted class attributes."""
    if base_names & _FLOW_BASE_NAMES:
        kind = "flow"
    elif "Specialist" in base_names:
        kind = "specialist"
    else:
        kind = "mcp_tool"
    return McpToolInfo(
        name=attrs["name"],
        path=str(py_file),
        description=attrs["description"],
        code_modifying=attrs["code_modifying"],
        kind=kind,
    )


def _get_base_names(classdef: ast.ClassDef) -> set[str]:
    """Extract base class names from a ClassDef AST node."""
    names: set[str] = set()
    for declared_base in classdef.bases:
        # A typed base retains the same literal base name and metadata.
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
