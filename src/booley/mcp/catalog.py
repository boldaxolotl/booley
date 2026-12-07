"""Static MCP schemas and pure exposure policy, independent of server transport."""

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

_POLL_MCP_TOOL_DESCRIPTION = (
    "Wait for long-running endpoints (sim / fpga / synth / lint / reviewer / mutation / "
    "coverage_analyst / measure / Custom Flows) that were started in the background. When such an endpoint takes "
    "longer than the inline wait, its call returns a 'run_id' instead of the result. With "
    "several Jobs running, call with no run_id: it returns the full result of the first of "
    "your Jobs to finish (or one that finished but whose result you have not read), lists "
    "your other still-running Jobs, and answers at once when there is nothing to wait for. Pass a run_id "
    "only to wait for one specific Job. Pass 'wait_seconds' (0-270) to long-poll: the call "
    "blocks up to that long, turning a poll-loop into one blocking call; if nothing has "
    "finished afterwards it returns 'RUNNING' — call again to keep waiting. Claude and "
    "Codex: omit 'wait_seconds' to use the Sandbox's configured poll window. Codex: if its "
    "programmatic exec yields while this MCP call is still running, keep waiting on the same "
    "running cell in short slices; do not start another booley_poll call. A finished Job "
    "returns the full result (EXIT_CODE + report), exactly as the original call would have. "
    "Safe to call across a server restart: Jobs are tracked on disk, so a poll always "
    "returns a definite answer."
)
CANCEL_MCP_TOOL_NAME = "booley_cancel"
TARGETS_MCP_TOOL_NAME = "booley_targets"
SLEEP_MCP_TOOL_NAME = "booley_sleep"


BWAVE_MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "bwave",
        "description": (
            "RTL debug helper for simulation traces: investigate with it, not just confirm "
            "fixes. If the sim report does not localize a failure, or a reproducer "
            "unexpectedly passes, query a current trace (or rerun `sim` with `trace: true`) "
            "before acting on an RTL hypothesis. Walk the wrong value backwards cycle by "
            "cycle through its data, valid, select, and handshake drivers to the first "
            "divergent signal; for a passing reproducer, verify the suspected trigger "
            "actually occurred. Confirm the mechanism in the trace before editing RTL. "
            "Prefer B-Wave over $display prints; use prints only if B-Wave cannot capture "
            "the evidence, and say why. Diagnose compile errors from compiler output. "
            "Queries need no GUI; for humans, compose a scoped, grouped view and relay "
            "omitted-signal warnings. `bwave gui` prints a Waveform Viewer URL served by "
            "the Sandbox's Dashboard. Open that URL with T3 Code's `preview_open` when "
            "that MCP tool is offered. Otherwise, give the engineer the link and say it "
            "opens only in T3 Code's preview panel, because the server listens on the "
            "Sandbox's loopback and the host's browser cannot reach it. To change a view, "
            'repeat the full selection. First call extra_args=["skill"], then '
            'extra_args=["--help"] for syntax.'
        ),
        "schema": {
            "type": "object",
            "properties": {
                "extra_args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Arguments after `bwave`, as documented by CLI help.",
                }
            },
            "required": ["extra_args"],
        },
    }
]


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

    cls = type(endpoint)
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
    }
    result.update(extra)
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


def _status_mcp_tool_def() -> dict[str, Any]:
    """Return the synthetic Sandbox status MCP tool definition."""
    return {
        "name": STATUS_MCP_TOOL_NAME,
        "description": (
            "Show whether Booley is ready, and the branch and checkout (main checkout or "
            "worktree) this caller's calls run in."
        ),
        "schema": {"type": "object", "properties": {}, "additionalProperties": False},
    }


def _report_mcp_tool_def() -> dict[str, Any]:
    """Return the synthetic report-fetch MCP tool definition."""
    return {
        "name": REPORT_MCP_TOOL_NAME,
        "description": (
            "Fetch the most recent completed run report for a Booley endpoint (e.g. sim) from disk —"
            " including after a client-side timeout, when the inline MCP result was lost but the run"
            " finished server-side. Pass the optional 'endpoint' argument to target a specific "
            "endpoint's latest report; omit it for the most recent report across all endpoints."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "work_dir": {
                    "type": "string",
                    "description": "Worktree whose reports to fetch. Omit to use the session workspace.",
                },
                "endpoint": {
                    "type": "string",
                    "description": (
                        "Endpoint name to fetch the latest report for (e.g. 'sim'). Omit for"
                        " the most recent report across all endpoints."
                    ),
                },
            },
            "additionalProperties": False,
        },
    }


def _poll_mcp_tool_def() -> dict[str, Any]:
    """Return the synthetic poll MCP tool definition."""
    return {
        "name": POLL_MCP_TOOL_NAME,
        "description": _POLL_MCP_TOOL_DESCRIPTION,
        "schema": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": (
                        "Optional. The run_id returned by an endpoint that reported RUNNING, "
                        "to wait for that one Job. Omit to wait for the first of your Jobs "
                        "to finish."
                    ),
                },
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 270,
                    "description": (
                        "Long-poll: block up to this many seconds for the run to finish "
                        "before answering (clamped to 0-270; longer would die at the HTTP "
                        "layer's ~300s cap). 0 answers with the current status immediately. "
                        "Omit to use the server default wait "
                        f"(BOOLEY_MCP_JOB_POLL_WAIT_SECONDS, "
                        f"{DEFAULT_JOB_POLL_WAIT_SECONDS:g}s)."
                    ),
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    }


def _cancel_mcp_tool_def() -> dict[str, Any]:
    """Return the job cancellation tool, exposed wherever polling is available."""
    return {
        "name": CANCEL_MCP_TOOL_NAME,
        "description": (
            "Cancel a QUEUED or RUNNING background job (pass the run_id a submit or poll reported). "
            "Running process groups receive SIGTERM, then SIGKILL after a bounded grace period. "
            "Polling the run_id afterwards reports the distinct CANCELLED terminal outcome."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "The run_id of the queued or running job to cancel.",
                }
            },
            "required": ["run_id"],
            "additionalProperties": False,
        },
    }


def _targets_mcp_tool_def() -> dict[str, Any]:
    """Return the synthetic targets-listing MCP tool definition."""
    from booley.targets.target_surface import TARGET_AWARE_FLOWS

    return {
        "name": TARGETS_MCP_TOOL_NAME,
        "description": (
            "List the project's FuseSoC .core Targets — the values a Booley Flow's 'target' argument"
            " accepts. Cheap .core-YAML enumeration, no fusesoc run: per Target it "
            "reports the copy-pasteable selector (vlnv#name when the bare name is ambiguous), flow "
            "(sim/lint/generic), declared EDA tool, the EDA tools it runs in order (eda_tools), for synth "
            "Targets the effective synth_mode and RTL frontend, cocotb module, declared toplevel, which Doctor "
            "Flows the Target selects via flow_options.booley.doctor, and which Booley Flows could "
            "drive it. Optional filters: 'for_flow' (one of synth, fpga, sim, lint) keeps only "
            "Targets that Flow could drive; 'glob' matches the bare name or "
            "vendor:library:name#target (e.g. 'soc*', '*#lint'). Returns JSON."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "for_flow": {
                    "type": "string",
                    "enum": list(TARGET_AWARE_FLOWS),
                    "description": (
                        "Only Targets this Booley Flow could drive (compatibility, not wiring)."
                    ),
                },
                "glob": {
                    "type": "string",
                    "description": (
                        "Case-sensitive glob over the bare Target name or "
                        "vendor:library:name#target, e.g. 'soc*' or '*#lint'."
                    ),
                },
                "work_dir": {
                    "type": "string",
                    "description": (
                        "Optional worktree root to enumerate instead of the session "
                        "workspace (same validation as the Booley Flows' work_dir)."
                    ),
                },
            },
            "additionalProperties": False,
        },
    }


def _coverage_evidence_tool_def() -> dict[str, Any]:
    """Return the bound Coverage Analyst evidence-tool definition."""
    from booley.flows.sim.coverage_evidence import COVERAGE_POINT_REFERENCE_PATTERN
    from booley.flows.sim.coverage_point_query import COVERAGE_POINT_QUERY_CONTRACT

    contract = COVERAGE_POINT_QUERY_CONTRACT
    return {
        "name": COVERAGE_EVIDENCE_TOOL_NAME,
        "description": (
            "Query bounded, read-only evidence from the validated Coverage Record bound to this "
            "Coverage Analyst. Start with view='overview'; use view='zero_point_sources' to page "
            "through RTL sources with no native records, and view='points' for filtered exact "
            "Coverage Points and view='source' for verified excerpts associated with previously "
            "returned point_refs."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "view": {"type": "string", "enum": list(contract.views)},
                "metric": {"type": "string"},
                "source": {"type": "string"},
                "covered": {"type": "boolean"},
                "disposition": {"type": "string", "enum": list(contract.dispositions)},
                "point_refs": {
                    "type": "array",
                    "items": {"type": "string", "pattern": COVERAGE_POINT_REFERENCE_PATTERN},
                    "minItems": 1,
                    "maxItems": contract.max_source_points,
                },
                "cursor": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": contract.max_point_limit},
                "context_lines": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": contract.max_context_lines,
                },
            },
            "required": ["view"],
            "additionalProperties": False,
        },
    }


def _sleep_mcp_tool_def() -> dict[str, Any]:
    """Return the diagnostic sleep MCP tool definition."""
    return {
        "name": SLEEP_MCP_TOOL_NAME,
        "description": (
            "Diagnostic MCP tool (exposed only when BOOLEY_MCP_DEBUG_TOOLS is set): hold this MCP "
            "tool call open for 'seconds' server-side, then return timing details. Exists to measure"
            " the MCP client's MCP-tool-call kill ceiling — it does no RTL work and is "
            "intended for timing diagnostics."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "seconds": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 86400,
                    "description": ("How long to hold the call open server-side."),
                }
            },
            "required": ["seconds"],
            "additionalProperties": False,
        },
    }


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
    debug: bool = False
    coverage_record: bool = False
    project: bool = False
    features: frozenset[str] = frozenset()

    @classmethod
    def from_mapping(cls, values: Mapping[str, str]) -> Exposure:
        from booley.runtime.mcp_config import DEVELOPER_AGENT_ENV
        from booley.targets.flow_names import canonical_set

        def names(key: str) -> frozenset[str]:
            return frozenset(
                canonical_set(t.strip() for t in values.get(key, "").split(",") if t.strip())
            )

        return cls(
            developer_agent=values.get(DEVELOPER_AGENT_ENV) == "1",
            nested=names("BOOLEY_NESTED_MCP_TOOLS")
            if values.get("BOOLEY_NESTED_AGENT") == "1"
            else None,
            explicit=names("BOOLEY_MCP_TOOLS") if "BOOLEY_MCP_TOOLS" in values else None,
            debug=values.get("BOOLEY_MCP_DEBUG_TOOLS", "").strip().lower()
            not in {"", "0", "false", "no"},
            coverage_record=bool(values.get("BOOLEY_COVERAGE_RECORD")),
            project=bool(values.get("BOOLEY_COVERAGE_PROJECT")),
        )


def tool_visible(name: str, exposure: Exposure) -> bool:
    from booley.targets.flow_names import canonical

    name = canonical(name)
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


def _measure_mcp_tool_def() -> dict[str, Any]:
    from booley.mcp.measure_tool import measure_tool_def

    return measure_tool_def()


def review_visible(exposure: Exposure) -> bool:
    """The Developer Agent's interactive server, or one naming ``booley_review``."""
    from booley.mcp.review_tool import REVIEW_TOOL_NAME

    return _interactive_utility_visible(REVIEW_TOOL_NAME, exposure)


def _review_mcp_tool_def() -> dict[str, Any]:
    from booley.mcp.review_tool import review_tool_def

    return review_tool_def()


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
    definitions = [
        *endpoint_definitions,
        *(tool for tool in BWAVE_MCP_TOOLS if tool_visible(tool["name"], exposure)),
    ]
    for visible, builder in (
        (status_visible(exposure), _status_mcp_tool_def),
        (report_visible(exposure), _report_mcp_tool_def),
        (measure_visible(exposure), _measure_mcp_tool_def),
        (review_visible(exposure), _review_mcp_tool_def),
        (utilities_visible(exposure), _poll_mcp_tool_def),
        (utilities_visible(exposure), _cancel_mcp_tool_def),
        (utilities_visible(exposure), _targets_mcp_tool_def),
        (coverage_visible(exposure), _coverage_evidence_tool_def),
        (exposure.debug, _sleep_mcp_tool_def),
    ):
        if visible:
            definitions.append(builder())
    return sorted(
        (item for item in definitions if not gated_off(item["name"], exposure.features)),
        key=lambda item: item["name"],
    )
