"""Canonical grading and schema for implementation-oriented Flows.

Flow adapters normalize their native metrics into :class:`ImplementationRun`.
This module owns the policy-resolved verdict, comparison, durable envelope, and
aggregate MCP projection. Filesystem publication lives at the publication seam
in :mod:`booley.flows.implementation_publication`.
"""

from __future__ import annotations

import copy
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from booley.core.boundary import (
    BoundaryError,
    require_bool_value,
    require_dict,
    require_finite_number,
    require_int,
    require_list,
    require_opt_str,
    require_str_value,
)
from booley.core.timefmt import utc_now_rfc3339
from booley.evidence.timing import CLOCK_TIMING_FIELDS

if TYPE_CHECKING:
    from booley.flows.implementation_comparison import TargetPairPlan

Grade = Literal["pass", "warn", "fail", "error"]

SCHEMA_VERSION = 1
ENVELOPE_KEY = "implementation"
IMPLEMENTATION_FLOWS: frozenset[str] = frozenset({"synth", "fpga"})
_DIAGNOSTIC_LIMIT = 4_000
_GRADE_SEVERITY: dict[Grade, int] = {"pass": 0, "warn": 1, "fail": 2, "error": 3}
_COMPLETED_GRADES: frozenset[str] = frozenset({"pass", "warn", "fail"})
_WARNING_DISPOSITIONS: frozenset[str] = frozenset(
    {"benign", "advisory", "structural", "informational"}
)
#: The ``conditions`` key a payload carries when Synth Waivers judged its run.
SYNTH_WAIVERS_JUDGED = "synth_waivers_judged"


#: Warning categories whose structures Synth Waivers decide from the structure check.
_WAIVER_WARNING_CATEGORIES = frozenset({"combinational_loop", "multi_driver"})


def counts_reproduce_verdict(payload: Mapping[str, Any]) -> bool:
    """Whether a validated baseline *payload*'s counts give a fresh run's verdict.

    A payload Synth Waivers judged keeps only counts, without the waivers and
    findings. An unmarked one, stored before every run was judged, matches a
    fresh run only when it records no latch, no loop and no loop or
    multi-driven warning: the waivers then have nothing to decide. An FPGA
    payload records no warnings; its validation leaves ``warning_summary``
    unchecked, so only a synth payload's summary is read.
    """
    conditions = payload["conditions"]
    if SYNTH_WAIVERS_JUDGED in conditions or conditions["latches"] or conditions["comb_loops"]:
        return False
    if payload["flow"] != "synth":
        return True
    return not _WAIVER_WARNING_CATEGORIES & conditions["warning_summary"]["by_category"].keys()


def _json_copy(value: Any) -> Any:
    """Defensively copy JSON-compatible adapter input at the public boundary."""
    return copy.deepcopy(value)


def _bounded_diagnostic(value: str | None) -> str | None:
    if not value:
        return None
    if len(value) <= _DIAGNOSTIC_LIMIT:
        return value
    omitted = len(value) - _DIAGNOSTIC_LIMIT
    return f"[... {omitted} character(s) omitted ...]\n{value[-_DIAGNOSTIC_LIMIT:]}"


@dataclass(frozen=True)
class ImplementationContext:
    """Identity and comparison coordinates for one implementation target."""

    flow: str
    target: str
    eda_tool: str | None = None
    invocation_run_id: str = ""
    baseline_target: str | None = None
    baseline_target_identity: str | None = None
    candidate_target_identity: str | None = None
    requested_baseline_ref: str | None = None
    resolved_baseline_ref: str | None = None
    baseline_reused: bool = False
    baseline_measurement_run_id: str | None = None
    timestamp: str = field(default_factory=utc_now_rfc3339)

    def __post_init__(self) -> None:
        if not self.flow or not self.target:
            raise ValueError("implementation flow and target must be non-empty")


def implementation_context(
    plan: TargetPairPlan,
    *,
    target: str,
    eda_tool: str | None,
    baseline_ran: bool,
    requested_baseline_ref: str | None,
    resolved_baseline_ref: str | None,
    baseline_reused: bool = False,
    baseline_measurement_run_id: str | None = None,
) -> ImplementationContext:
    """Build the report context for *target* from its validated pair *plan*.

    Flow name, baseline selector and both target identities come from *plan*;
    the invocation run id comes from ``BOOLEY_RUN_ID``. The baseline refs are
    recorded only when a baseline actually ran (*baseline_ran*), otherwise both
    are ``None``.
    """
    return ImplementationContext(
        flow=plan.flow,
        target=target,
        eda_tool=eda_tool,
        invocation_run_id=os.environ.get("BOOLEY_RUN_ID", ""),
        baseline_target=plan.baseline.selector,
        baseline_target_identity=plan.baseline.identity,
        candidate_target_identity=plan.candidate.identity,
        requested_baseline_ref=requested_baseline_ref if baseline_ran else None,
        resolved_baseline_ref=resolved_baseline_ref if baseline_ran else None,
        baseline_reused=baseline_reused if baseline_ran else False,
        baseline_measurement_run_id=baseline_measurement_run_id if baseline_ran else None,
    )


@dataclass(frozen=True)
class ImplementationRun:
    """Flow-neutral evidence for one current or baseline tool execution."""

    passed: bool
    tool_returncode: int
    metrics: Mapping[str, Any]
    timed_out: bool = False
    infra_error: str | None = None
    elapsed_s: float = 0.0
    termination: str | None = None
    warning_reasons: tuple[str, ...] = ()
    failure_reasons: tuple[str, ...] = ()
    conditions: Mapping[str, Any] = field(default_factory=dict)
    completion: Mapping[str, Any] = field(default_factory=dict)
    resources: Mapping[str, Any] = field(default_factory=dict)
    diagnostic_excerpt: str | None = None
    recipe_fingerprint: str | None = None
    recipe_snapshot: Mapping[str, Any] = field(default_factory=dict)
    provenance: Mapping[str, Any] = field(default_factory=dict)
    cache: Mapping[str, Any] = field(default_factory=dict)
    artifacts: Mapping[str, Any] = field(default_factory=dict)
    cache_consumer_run_id: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "metrics",
            "conditions",
            "completion",
            "resources",
            "recipe_snapshot",
            "provenance",
            "cache",
            "artifacts",
        ):
            object.__setattr__(self, name, _json_copy(getattr(self, name)))

    def baseline_payload(self, flow: str, *, invocation_run_id: str = "") -> dict[str, Any]:
        """Build and validate a self-contained persisted baseline payload for *flow*."""
        payload = {
            "schema_version": SCHEMA_VERSION,
            "flow": flow,
            "status": _status(self),
            "metrics": _json_copy(self.metrics),
            "conditions": _json_copy(self.conditions),
            "recipe": _recipe(self),
            "provenance": _provenance(self, invocation_run_id),
            "cache": _json_copy(self.cache) or None,
        }
        return validate_implementation_baseline(payload, expected_flow=flow)


@dataclass(frozen=True)
class MetricPolicy:
    """Adapter-owned comparison policy for scalar implementation metrics."""

    delta_metrics: tuple[str, ...]
    required_comparison_metrics: tuple[str, ...] = ()


@dataclass(frozen=True)
class ImplementationReport:
    """One canonical target report with compatibility projections."""

    _canonical: dict[str, Any] = field(repr=False)

    @property
    def canonical(self) -> dict[str, Any]:
        """Return a defensive copy of the canonical envelope."""
        return _json_copy(self._canonical)

    @property
    def grade(self) -> Grade:
        """Return the single policy-resolved target grade."""
        return self._canonical["status"]["grade"]

    @property
    def passed(self) -> bool:
        """Whether the target outcome maps to process exit zero."""
        return bool(self._canonical["status"]["passed"])

    @property
    def target(self) -> str:
        return str(self._canonical["identity"]["target"])

    def envelope(self, legacy: Mapping[str, Any]) -> dict[str, Any]:
        """Nest canonical v1 beside an unchanged legacy projection."""
        payload = _json_copy(dict(legacy))
        payload[ENVELOPE_KEY] = self.canonical
        return payload

    def mcp_entry(self) -> dict[str, Any]:
        """Return the bounded-by-construction target projection for MCP."""
        entry = self.canonical
        entry["recipe"].pop("snapshot", None)
        entry["status"].pop("diagnostic_excerpt", None)
        _remove_baseline_recipe_snapshot(entry)
        return entry


@dataclass(frozen=True)
class ImplementationAggregate:
    """Canonical run-level projection and its process exit code."""

    detail: dict[str, Any]
    exit_code: int


def _remove_baseline_recipe_snapshot(entry: dict[str, Any]) -> None:
    comparison = entry.get("comparison")
    if not isinstance(comparison, dict):
        return
    baseline = comparison.get("baseline")
    if not isinstance(baseline, dict):
        return
    recipe = baseline.get("recipe")
    if isinstance(recipe, dict):
        recipe.pop("snapshot", None)


def _run_grade(run: ImplementationRun) -> Grade:
    if run.infra_error:
        return "error"
    if not run.passed or run.failure_reasons:
        return "fail"
    if run.warning_reasons:
        return "warn"
    return "pass"


def _status(run: ImplementationRun, grade: Grade | None = None) -> dict[str, Any]:
    resolved = grade or _run_grade(run)
    return {
        "grade": resolved,
        "passed": resolved in ("pass", "warn"),
        "tool_returncode": run.tool_returncode,
        "timed_out": run.timed_out,
        "infra_error": run.infra_error,
        "elapsed_s": round(run.elapsed_s, 3),
        "termination": run.termination,
        "warning_reasons": list(run.warning_reasons),
        "failure_reasons": list(run.failure_reasons),
        "completion": _json_copy(run.completion),
        "resources": _json_copy(run.resources),
        "diagnostic_excerpt": _bounded_diagnostic(run.diagnostic_excerpt),
    }


def _recipe(run: ImplementationRun) -> dict[str, Any]:
    return {
        "fingerprint": run.recipe_fingerprint,
        "snapshot": _json_copy(run.recipe_snapshot) or None,
    }


def _provenance(run: ImplementationRun, invocation_run_id: str) -> dict[str, Any]:
    return {
        "producer": _json_copy(run.provenance) or None,
        "invocation_run_id": invocation_run_id or None,
        "consumer_run_id": run.cache_consumer_run_id or None,
    }


def _metric_delta(current: Any, baseline: Any) -> dict[str, Any]:
    result = {"current": current, "baseline": baseline, "delta_pct": None}
    if isinstance(current, bool) or not isinstance(current, (int, float)):
        result["unavailable_reason"] = "current metric is unavailable"
    elif isinstance(baseline, bool) or not isinstance(baseline, (int, float)):
        result["unavailable_reason"] = "baseline metric is unavailable"
    elif baseline == 0:
        result["unavailable_reason"] = "baseline metric is zero"
    else:
        result["delta_pct"] = ((current - baseline) / baseline) * 100.0
        result["unavailable_reason"] = None
    return result


def _comparison_errors(
    current: ImplementationRun, baseline: ImplementationRun, policy: MetricPolicy
) -> list[str]:
    errors = (
        [f"baseline infrastructure error: {baseline.infra_error}"] if baseline.infra_error else []
    )
    for metric in policy.required_comparison_metrics:
        if current.passed and current.metrics.get(metric) is None:
            errors.append(f"current required metric '{metric}' is unavailable")
        if baseline.metrics.get(metric) is None:
            errors.append(f"baseline required metric '{metric}' is unavailable")
    return errors


def _baseline_payload(run: ImplementationRun, invocation_run_id: str) -> dict[str, Any]:
    artifacts = run.artifacts if isinstance(run.artifacts, dict) else {}
    return {
        "status": _status(run),
        "metrics": _json_copy(run.metrics),
        "conditions": _json_copy(run.conditions),
        "recipe": _recipe(run),
        "provenance": _provenance(run, invocation_run_id),
        "cache": _json_copy(run.cache) or None,
        "artifacts": {"log": artifacts["log"]} if artifacts.get("log") else {},
    }


def _comparison(
    context: ImplementationContext,
    current: ImplementationRun,
    baseline: ImplementationRun,
    policy: MetricPolicy,
) -> tuple[dict[str, Any], list[str]]:
    errors = _comparison_errors(current, baseline, policy)
    deltas = {
        metric: _metric_delta(current.metrics.get(metric), baseline.metrics.get(metric))
        for metric in policy.delta_metrics
    }
    comparison = {
        "requested_ref": context.requested_baseline_ref,
        "resolved_ref": context.resolved_baseline_ref,
        "baseline_reused": context.baseline_reused,
        "baseline_measurement_run_id": context.baseline_measurement_run_id,
        "baseline_target": context.baseline_target or context.target,
        "candidate_target": context.target,
        "baseline_target_identity": context.baseline_target_identity,
        "candidate_target_identity": context.candidate_target_identity,
        "basis_valid": not errors,
        "basis_errors": errors,
        "baseline": _baseline_payload(baseline, context.invocation_run_id),
        "deltas": deltas,
    }
    return comparison, errors


def build_implementation_report(
    context: ImplementationContext,
    current_run: ImplementationRun,
    baseline_run: ImplementationRun | None,
    metric_policy: MetricPolicy,
) -> ImplementationReport:
    """Build one canonical report after applying all target policy exactly once."""
    comparison = None
    comparison_errors: list[str] = []
    if baseline_run is not None:
        comparison, comparison_errors = _comparison(
            context, current_run, baseline_run, metric_policy
        )
    grade = "error" if comparison_errors else _run_grade(current_run)
    canonical = {
        "schema_version": SCHEMA_VERSION,
        "identity": {
            "flow": context.flow,
            "target": context.target,
            "target_identity": context.candidate_target_identity,
            "eda_tool": context.eda_tool,
            "invocation_run_id": context.invocation_run_id or None,
            "timestamp": context.timestamp,
        },
        "status": _status(current_run, grade),
        "metrics": _json_copy(current_run.metrics),
        "conditions": _json_copy(current_run.conditions),
        "recipe": _recipe(current_run),
        "provenance": _provenance(current_run, context.invocation_run_id),
        "comparison": comparison,
        "cache": _json_copy(current_run.cache) or None,
        "artifacts": _json_copy(current_run.artifacts),
    }
    return ImplementationReport(canonical)


def build_implementation_aggregate(
    reports: Mapping[str, ImplementationReport],
    *,
    baseline_ref: str | None = None,
    baseline_reused: bool | None = None,
    baseline_measurement_run_id: str | None = None,
) -> ImplementationAggregate:
    """Build a cross-Flow run summary from policy-resolved target reports."""
    ordered = {target: reports[target].mcp_entry() for target in reports}
    grades: list[Grade] = [report.grade for report in reports.values()]
    grade = max(grades, key=_GRADE_SEVERITY.__getitem__) if grades else "error"
    exit_code = 2 if grade == "error" else 1 if grade == "fail" else 0
    detail: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "targets": list(reports),
        "grade": grade,
        "passed": exit_code == 0,
        "baseline_ref": baseline_ref,
        "results": ordered,
    }
    if baseline_ref is not None:
        detail["baseline_reused"] = bool(baseline_reused)
        detail["baseline_measurement_run_id"] = baseline_measurement_run_id
    return ImplementationAggregate(detail=detail, exit_code=exit_code)


def _non_negative_int(value: Any, field: str) -> int:
    parsed = require_int(value, field=field)
    if parsed < 0:
        raise BoundaryError(f"{field} must be non-negative, got {value!r}")
    return parsed


def _optional_finite(value: Any, field: str) -> float | None:
    return None if value is None else require_finite_number(value, field=field)


def _require_eq(actual: Any, expected: Any, field: str) -> None:
    if actual != expected:
        raise BoundaryError(f"{field} must be {expected!r}, got {actual!r}")


def _require_true_keys(mapping: Mapping[str, Any], keys: tuple[str, ...], prefix: str) -> None:
    for key in keys:
        val = require_bool_value(mapping.get(key), field=f"{prefix}.{key}")
        _require_eq(val, True, f"{prefix}.{key}")


def _require_non_neg_ints(mapping: Mapping[str, Any], keys: tuple[str, ...], prefix: str) -> None:
    for key in keys:
        _non_negative_int(mapping.get(key), f"{prefix}.{key}")


def _validate_baseline_status(raw: Any) -> dict[str, Any]:
    st = require_dict(raw, field="status")
    if require_str_value(st.get("grade"), field="status.grade") not in _COMPLETED_GRADES:
        raise BoundaryError(f"invalid status.grade: {st.get('grade')!r}")
    require_bool_value(st.get("passed"), field="status.passed")
    _require_eq(
        require_int(st.get("tool_returncode"), field="tool_returncode"), 0, "tool_returncode"
    )
    _require_eq(require_bool_value(st.get("timed_out"), field="timed_out"), False, "timed_out")
    _require_eq(st.get("infra_error"), None, "infra_error")
    require_finite_number(st.get("elapsed_s"), field="status.elapsed_s")
    for key in ("termination", "diagnostic_excerpt"):
        require_opt_str(st, key, field=f"status.{key}")
    for key in ("warning_reasons", "failure_reasons"):
        for item in require_list(st.get(key), field=f"status.{key}"):
            require_str_value(item, field=f"status.{key}[]", allow_empty=True)
    require_dict(st.get("completion"), field="status.completion")
    resources = require_dict(st.get("resources"), field="status.resources")
    if "peak_rss_mb" in resources:
        _optional_finite(resources["peak_rss_mb"], "status.resources.peak_rss_mb")
    return st


def _validate_non_neg_count_map(raw: Any, field: str) -> None:
    for key, value in require_dict(raw, field=field).items():
        require_str_value(key, field=f"{field} key")
        _non_negative_int(value, f"{field}[{key!r}]")


def _validate_warning_group(raw: Any) -> None:
    group = require_dict(raw, field="warning_group")
    disp = require_str_value(group.get("disposition"), field="warning_group.disposition")
    if disp not in _WARNING_DISPOSITIONS:
        raise BoundaryError(f"unsupported warning disposition: {disp!r}")
    for key in ("tool", "category", "message_sha256"):
        require_str_value(group.get(key), field=f"warning_group.{key}")
    require_str_value(group.get("message"), field="warning_group.message", allow_empty=True)
    for key in ("code", "rationale"):
        require_opt_str(group, key, field=f"warning_group.{key}")
    _require_non_neg_ints(group, ("original_bytes", "count"), "warning_group")
    require_bool_value(group.get("truncated"), field="warning_group.truncated")


def _validate_warning_summary(raw: Any) -> None:
    summary = require_dict(raw, field="conditions.warning_summary")
    _require_non_neg_ints(summary, ("total_warnings", "unique_warnings"), "warning_summary")
    for key in ("by_tool", "by_category", "by_disposition"):
        _validate_non_neg_count_map(summary.get(key), f"warning_summary.{key}")
    reps = require_list(
        summary.get("representatives", []), field="warning_summary.representatives"
    )
    for item in reps:
        _validate_warning_group(item)


def _validate_baseline_per_clock(raw: Any) -> dict[str, dict[str, float | None]]:
    return {
        require_str_value(name, field="per_clock key"): {
            k: _optional_finite(row.get(k), f"per_clock[{name!r}].{k}")
            for k in CLOCK_TIMING_FIELDS
        }
        for name, row_raw in require_dict(raw, field="metrics.per_clock").items()
        for row in (require_dict(row_raw, field=f"per_clock[{name!r}]"),)
    }


_STRUCTURAL_KEYS = (
    "latches",
    "unexpected_latches",
    "comb_loops",
    "unexpected_comb_loops",
    "multi_driven",
)


def _validate_synth_baseline(
    status: Mapping[str, Any], metrics: Mapping[str, Any], conditions: Mapping[str, Any]
) -> None:
    _require_eq(status.get("termination"), "completed", "status.termination")
    _require_true_keys(status["completion"], ("yosys", "structural_checks", "ppa"), "completion")
    timing = require_bool_value(status["completion"].get("timing"), field="completion.timing")
    mode = require_str_value(metrics.get("synth_mode"), field="synth_mode", allow_empty=True)
    if mode not in {"", "physical", "logical"} or (mode == "physical" and not timing):
        raise BoundaryError(f"invalid synth_mode/timing: {mode!r}, {timing!r}")
    require_finite_number(metrics.get("area_kge"), field="metrics.area_kge")
    if metrics.get("cell_count") is not None:
        _non_negative_int(metrics["cell_count"], "metrics.cell_count")
    _non_negative_int(metrics.get("wire_count"), "metrics.wire_count")
    per_clock = _validate_baseline_per_clock(metrics.get("per_clock"))
    whs_ns = _optional_finite(metrics.get("whs_ns"), "metrics.whs_ns")
    clock_whs = [row["whs_ns"] for row in per_clock.values() if row["whs_ns"] is not None]
    _require_eq(whs_ns, min(clock_whs) if clock_whs else None, "metrics.whs_ns")
    for k in ("area_um2", "wns_ns", "reg2reg_slack_ns", "reg2reg_fmax_mhz", "estimated_fmax_mhz"):
        _optional_finite(metrics.get(k), f"metrics.{k}")
    for key in ("area_source", "cell_count_source"):
        if key in metrics:
            require_str_value(metrics[key], field=f"metrics.{key}", allow_empty=True)
    require_bool_value(conditions.get("has_critical"), field="conditions.has_critical")
    _require_non_neg_ints(conditions, (*_STRUCTURAL_KEYS, "process_count"), "conditions")
    _validate_warning_summary(conditions.get("warning_summary"))


def _validate_fpga_baseline(
    status: Mapping[str, Any],
    metrics: Mapping[str, Any],
    conditions: Mapping[str, Any],
    cache_raw: Any,
) -> None:
    _require_true_keys(status["completion"], ("route", "primary_metrics", "timing"), "completion")
    _require_non_neg_ints(metrics, ("lut_count", "ff_count"), "metrics")
    _optional_finite(metrics.get("bram_count"), "metrics.bram_count")
    if metrics.get("dsp_count") is not None:
        _non_negative_int(metrics["dsp_count"], "metrics.dsp_count")
    for k in ("wns_ns", "whs_ns"):
        require_finite_number(metrics.get(k), field=f"metrics.{k}")
    _validate_baseline_per_clock(metrics.get("per_clock"))
    require_bool_value(conditions.get("has_critical"), field="conditions.has_critical")
    _require_non_neg_ints(conditions, _STRUCTURAL_KEYS, "conditions")
    cache = require_dict(cache_raw, field="cache")
    require_bool_value(cache.get("cached"), field="cache.cached")
    require_opt_str(cache, "fingerprint", field="cache.fingerprint")


def validate_implementation_baseline(
    payload: Mapping[str, Any], *, expected_flow: str | None = None
) -> dict[str, Any]:
    """Validate one persisted implementation baseline payload and return a defensive copy."""
    data = require_dict(payload, field="implementation_baseline")
    _require_eq(
        require_int(data.get("schema_version"), field="schema_version"),
        SCHEMA_VERSION,
        "schema_version",
    )
    flow = require_str_value(data.get("flow"), field="flow")
    if flow not in IMPLEMENTATION_FLOWS:
        raise BoundaryError(f"unsupported implementation flow: {flow!r}")
    if expected_flow is not None:
        _require_eq(flow, expected_flow, "flow")
    status = _validate_baseline_status(data.get("status"))
    metrics = require_dict(data.get("metrics"), field="metrics")
    conditions = require_dict(data.get("conditions"), field="conditions")
    recipe = require_dict(data.get("recipe"), field="recipe")
    require_str_value(recipe.get("fingerprint"), field="recipe.fingerprint")
    if not require_dict(recipe.get("snapshot"), field="recipe.snapshot"):
        raise BoundaryError("recipe.snapshot must be non-empty")
    prov = require_dict(data.get("provenance"), field="provenance")
    if prov.get("producer") is not None:
        require_dict(prov["producer"], field="provenance.producer")
    for key in ("invocation_run_id", "consumer_run_id"):
        require_opt_str(prov, key, field=f"provenance.{key}")
    if SYNTH_WAIVERS_JUDGED in conditions:
        field = f"conditions.{SYNTH_WAIVERS_JUDGED}"
        _require_eq(require_bool_value(conditions[SYNTH_WAIVERS_JUDGED], field=field), True, field)
    if flow == "synth":
        _validate_synth_baseline(status, metrics, conditions)
    else:
        _validate_fpga_baseline(status, metrics, conditions, data.get("cache"))
    return _json_copy(data)


def extract_implementation_baseline(
    canonical: Mapping[str, Any],
    *,
    expected_flow: str | None = None,
    expected_target: str | None = None,
    expected_run_id: str | None = None,
) -> dict[str, Any]:
    """Project and validate a self-contained baseline payload from a canonical report."""
    doc = require_dict(canonical, field="canonical")
    _require_eq(
        require_int(doc.get("schema_version"), field="schema_version"),
        SCHEMA_VERSION,
        "schema_version",
    )
    identity = require_dict(doc.get("identity"), field="identity")
    flow = require_str_value(identity.get("flow"), field="identity.flow")
    if expected_target is not None:
        _require_eq(identity.get("target"), expected_target, "identity.target")
    if expected_run_id is not None:
        _require_eq(
            identity.get("invocation_run_id"), expected_run_id, "identity.invocation_run_id"
        )
    keys = ("status", "metrics", "conditions", "recipe", "provenance", "cache")
    projected = {"schema_version": SCHEMA_VERSION, "flow": flow, **{k: doc.get(k) for k in keys}}
    return validate_implementation_baseline(projected, expected_flow=expected_flow or flow)
