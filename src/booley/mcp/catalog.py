"""MCP tool definitions and pure exposure policy, independent of server transport."""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
DEFAULT_JOB_POLL_WAIT_SECONDS = 240.0
STATUS_MCP_TOOL_NAME = "booley_status"
COVERAGE_EVIDENCE_TOOL_NAME = "coverage_evidence"
REPORT_MCP_TOOL_NAME = "booley_report"
POLL_MCP_TOOL_NAME = "booley_poll"

CANCEL_MCP_TOOL_NAME = "booley_cancel"
TARGETS_MCP_TOOL_NAME = "booley_targets"
BWAVE_MCP_TOOL_NAME = "bwave"

# Ends every built-in endpoint's description; AGENTS_TEMPLATE.md repeats it for new Projects.
LINK_LOGS_RULE = (
    "When you point a person at a run's output, link its readable log or Markdown report. "
    "JSON reports and manifests are for your own use. When a run has no readable log, "
    "summarize the result and link nothing."
)


def find_mcp_tool_class_in_module(
    mod: object, source_label: str
) -> tuple[type, object, dict[str, Any]] | None:
    """Extract the first endpoint class, instance and schema, logging extraction failures."""
    from booley.flows.base import BooleyFlow, BuiltinFlow
    from booley.mcp.base import McpTool
    from booley.mcp.flow_adapter import flow_schema

    for attr_name in dir(mod):
        obj = getattr(mod, attr_name)
        if not (
            isinstance(obj, type)
            and issubclass(obj, (McpTool, BooleyFlow, BuiltinFlow))
            and obj is not McpTool
            and hasattr(obj, "name")
            and obj.name
        ):
            continue
        try:
            instance = obj()
            schema = flow_schema(instance)
        except Exception as exc:
            msg = f"SCHEMA EXTRACTION FAILED: {obj.name} in {source_label}: {exc}"
            logger.error(msg, exc_info=True)
            print(f"[mcp] ERROR {msg}", file=sys.stderr, flush=True)
            continue
        return obj, instance, schema
    return None


def mcp_tool_def_from_endpoint(
    endpoint: Any, schema: dict[str, Any], module_name: str, **extra: Any
) -> dict[str, Any]:
    """Build an MCP tool definition dict from an endpoint instance and extracted schema.

    ``memory_admitted`` records whether Job memory admission can queue the
    endpoint, which decides whether its MCP call runs as a background Job.
    """
    from booley.flows.base import BuiltinFlow, FlowMechanics
    from booley.mcp.registry import builtin_input_model

    cls = type(endpoint)
    model = builtin_input_model(cls)
    result = {
        "name": cls.name,
        "module": module_name,
        "description": getattr(cls, "description", "") or "",
        "schema": schema,
        "default_timeout": getattr(cls, "default_timeout", 0),
        "is_specialist": getattr(cls, "endpoint_kind", None) == "specialist",
        "is_flow": issubclass(cls, FlowMechanics),
        "is_builtin_flow": issubclass(cls, BuiltinFlow),
        "non_persisting_dry_run": bool(getattr(cls, "non_persisting_dry_run", False)),
        "memory_admitted": endpoint._memory_admitted(),
        # A built-in's call is validated by its model and reaches it without argv.
        "input_model": model,
    }
    if model is not None and issubclass(cls, BuiltinFlow):
        result["request_type"] = cls.request_type
    result.update(extra)
    if not result.get("is_custom"):
        result["description"] = f"{result['description'].rstrip('.')}. {LINK_LOGS_RULE}"
    return result


def _import_module_safe(fqn: str) -> tuple[object | None, str | None]:
    """Import *fqn* and return (module, None) or (None, error_msg)."""
    import importlib
    import traceback

    try:
        return importlib.import_module(fqn), None
    except Exception as exc:
        msg = f"IMPORT FAILED: {fqn}: {exc}"
        logger.error(msg, exc_info=True)
        print(f"[mcp] ERROR {msg}", file=sys.stderr, flush=True)
        tb = traceback.format_exc()
        print(f"[mcp] TRACEBACK:\n{tb}", file=sys.stderr, flush=True)
        return None, msg


def _import_and_extract(
    module_name: str, *, import_prefix: str = "booley.mcp"
) -> tuple[dict[str, Any] | None, str | None]:
    """Return an endpoint definition or its import/extraction error."""
    from booley.flows.base import BuiltinFlow
    from booley.mcp.flow_adapter import flow_negative_flags

    fqn = f"{import_prefix}.{module_name}"
    mod, err = _import_module_safe(fqn)
    if err is not None:
        return None, err

    found = find_mcp_tool_class_in_module(mod, module_name)
    if found is None:
        msg = f"NO MCP ENDPOINT CLASS FOUND: {fqn} has no recognized MCP endpoint subclass"
        logger.warning(msg)
        return None, msg

    cls, instance, schema = found
    is_custom = not import_prefix.startswith("booley.")
    return (
        mcp_tool_def_from_endpoint(
            instance,
            schema,
            module_name,
            negative_flags=flow_negative_flags(instance),
            is_custom=is_custom,
            module_path=f"{import_prefix}.{module_name}",
            job_time_budget=cls.job_time_budget_s if issubclass(cls, BuiltinFlow) else None,
        ),
        None,
    )


def utility_tool_def(name: str) -> dict[str, Any]:
    """Return the definition of the utility tool *name*, generated from its input model."""
    from booley.mcp.input_models import tool_schema
    from booley.mcp.registry import utility_tool_model

    model: Any = utility_tool_model(name)
    return {"name": name, "description": model.tool_description, "schema": tool_schema(model)}


# Canonical tool name -> the Feature Flag that hides it (ADR 0095).
GATED_MCP_TOOLS: dict[str, str] = {"booley_review": "reviewed-commits"}


def gated_off(name: str, features: frozenset[str]) -> bool:
    """Whether *name* is gated by a Feature Flag that *features* leaves off."""
    from booley.config.feature_flags import feature_enabled

    flag = GATED_MCP_TOOLS.get(name)
    return flag is not None and not feature_enabled(flag, features)


@dataclass(frozen=True)
class Exposure:
    """One immutable exposure value; only server wiring reads the environment."""

    developer_agent: bool = True
    nested: frozenset[str] | None = None
    explicit: frozenset[str] | None = None
    coverage_record: bool = False
    project: bool = False
    features: frozenset[str] = frozenset()

    @classmethod
    def from_mapping(cls, values: Mapping[str, str]) -> Exposure:
        from booley.runtime.mcp_config import DEVELOPER_AGENT_ENV

        def names(key: str) -> frozenset[str]:
            return frozenset(t.strip() for t in values.get(key, "").split(",") if t.strip())

        return cls(
            developer_agent=values.get(DEVELOPER_AGENT_ENV) == "1",
            nested=names("BOOLEY_NESTED_MCP_TOOLS")
            if values.get("BOOLEY_NESTED_AGENT") == "1"
            else None,
            explicit=names("BOOLEY_MCP_TOOLS") if "BOOLEY_MCP_TOOLS" in values else None,
            coverage_record=bool(values.get("BOOLEY_COVERAGE_RECORD")),
            project=bool(values.get("BOOLEY_COVERAGE_PROJECT")),
        )


def tool_visible(name: str, exposure: Exposure) -> bool:
    if exposure.nested is not None:
        return name in exposure.nested
    if exposure.explicit is not None:
        return name in exposure.explicit
    return True


def status_visible(exposure: Exposure) -> bool:
    return _interactive_utility_visible(STATUS_MCP_TOOL_NAME, exposure)


def measure_visible(exposure: Exposure) -> bool:
    """The Developer Agent's interactive server, or one naming ``booley_measure``."""
    from booley.mcp.measure_tool import MEASURE_TOOL_NAME

    return _interactive_utility_visible(MEASURE_TOOL_NAME, exposure)


def review_visible(exposure: Exposure) -> bool:
    """The Developer Agent's interactive server, or one naming ``booley_review``."""
    from booley.mcp.review_tool import REVIEW_TOOL_NAME

    return _interactive_utility_visible(REVIEW_TOOL_NAME, exposure)


def report_visible(exposure: Exposure) -> bool:
    return _interactive_utility_visible(REPORT_MCP_TOOL_NAME, exposure)


def _interactive_utility_visible(name: str, exposure: Exposure) -> bool:
    if exposure.nested is not None:
        return name in exposure.nested
    return exposure.developer_agent or (
        exposure.explicit is not None and name in exposure.explicit
    )


def utilities_visible(exposure: Exposure) -> bool:
    return not exposure.coverage_record


def coverage_visible(exposure: Exposure) -> bool:
    return (
        exposure.nested is not None
        and COVERAGE_EVIDENCE_TOOL_NAME in exposure.nested
        and exposure.coverage_record
        and exposure.project
    )


def discover_builtin_definitions(
    discovered: Sequence[Any], exposure: Exposure
) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract visible builtins, retaining discovery failures for the caller."""
    definitions, errors = [], []
    for info in discovered:
        path = Path(info.path)
        if path.is_absolute():
            continue
        prefix = "booley." + path.parent.as_posix().replace("/", ".")
        definition, error = _import_and_extract(path.stem, import_prefix=prefix)
        if error:
            errors.append(error)
        if definition is not None and tool_visible(definition["name"], exposure):
            definitions.append(definition)
    return definitions, errors


def visible_definitions(
    exposure: Exposure, endpoint_definitions: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Assemble supplemental tools with already-filtered endpoints, preserving objects."""
    from booley.mcp.measure_tool import MEASURE_TOOL_NAME
    from booley.mcp.review_tool import REVIEW_TOOL_NAME

    definitions = list(endpoint_definitions)
    for visible, name in (
        (tool_visible(BWAVE_MCP_TOOL_NAME, exposure), BWAVE_MCP_TOOL_NAME),
        (status_visible(exposure), STATUS_MCP_TOOL_NAME),
        (report_visible(exposure), REPORT_MCP_TOOL_NAME),
        (measure_visible(exposure), MEASURE_TOOL_NAME),
        (review_visible(exposure), REVIEW_TOOL_NAME),
        (utilities_visible(exposure), POLL_MCP_TOOL_NAME),
        (utilities_visible(exposure), CANCEL_MCP_TOOL_NAME),
        (utilities_visible(exposure), TARGETS_MCP_TOOL_NAME),
        (coverage_visible(exposure), COVERAGE_EVIDENCE_TOOL_NAME),
    ):
        if visible:
            definitions.append(utility_tool_def(name))
    return sorted(
        (item for item in definitions if not gated_off(item["name"], exposure.features)),
        key=lambda item: item["name"],
    )
