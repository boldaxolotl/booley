"""FPGA adapter for the shared implementation-report module."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from booley.evidence.timing import CLOCK_TIMING_FIELDS, ClockTiming, per_clock_to_json
from booley.flows import synth_waivers
from booley.flows.implementation_report import (
    ImplementationContext,
    ImplementationReport,
    ImplementationRun,
    MetricPolicy,
    build_implementation_report,
    validate_implementation_baseline,
)

from .metrics import FpgaMetrics

_FPGA_DELTA_METRICS = ("lut_count", "ff_count", "bram_count", "dsp_count", "wns_ns", "whs_ns")


def _failure_reasons(metrics: FpgaMetrics) -> tuple[str, ...]:
    if metrics.infra_error:
        return ()
    reasons: list[str] = []
    if not metrics.has_primary_metrics:
        reasons.append("primary LUT/FF metrics are unavailable")
    if not metrics.timing_met:
        reasons.append("timing constraints are not met")
    if metrics.has_critical:
        reasons.append(
            f"critical structural conditions were detected: {metrics.critical_summary()}"
        )
    if not metrics.structural_trace_complete:
        reasons.append("the Synth Waiver netlist trace did not complete")
    return tuple(reasons)


def _run(metrics: FpgaMetrics) -> ImplementationRun:
    metric_values = {
        "lut_count": metrics.lut_count,
        "ff_count": metrics.ff_count,
        "bram_count": metrics.bram_count,
        "dsp_count": metrics.dsp_count,
        "wns_ns": metrics.wns_ns,
        "whs_ns": metrics.whs_ns,
        "per_clock": per_clock_to_json(metrics.per_clock),
        **({"hold_slack": metrics.hold_slack} if metrics.hold_slack else {}),
    }
    return ImplementationRun(
        passed=metrics.passed,
        tool_returncode=metrics.returncode,
        timed_out=metrics.timed_out,
        infra_error=metrics.infra_error or None,
        elapsed_s=metrics.elapsed_s,
        failure_reasons=_failure_reasons(metrics),
        metrics=metric_values,
        conditions={
            "has_critical": metrics.has_critical,
            "latches": metrics.latches,
            "unexpected_latches": metrics.unexpected_latches,
            "comb_loops": metrics.comb_loops,
            "unexpected_comb_loops": metrics.unexpected_comb_loops,
            "multi_driven": metrics.multi_driven,
            **synth_waivers.stored_judgement(metrics.synth_waivers, metrics.structural_findings),
        },
        completion={
            "primary_metrics": metrics.has_primary_metrics,
            "timing": metrics.timing_known,
            "route": metrics.route_completed,
        },
        diagnostic_excerpt=metrics.failure_output or None,
        recipe_fingerprint=metrics.recipe_fingerprint or None,
        recipe_snapshot=metrics.recipe_snapshot,
        provenance=metrics.run_evidence,
        cache={"cached": metrics.cached, "fingerprint": metrics.cache_fingerprint or None},
        cache_consumer_run_id=metrics.cache_consumer_run_id or None,
        artifacts={
            **({"log": metrics.log_path} if metrics.log_path else {}),
            **({"dirs": dict(metrics.dirs)} if metrics.dirs else {}),
        },
    )


def build_fpga_implementation_report(
    context: ImplementationContext, current: FpgaMetrics, baseline: FpgaMetrics | None
) -> ImplementationReport:
    """Normalize FPGA evidence and build its canonical v1 report."""
    policy = MetricPolicy(
        delta_metrics=_FPGA_DELTA_METRICS, required_comparison_metrics=("lut_count", "ff_count")
    )
    return build_implementation_report(
        context, _run(current), _run(baseline) if baseline is not None else None, policy
    )


def fpga_baseline_payload(metrics: FpgaMetrics, *, invocation_run_id: str = "") -> dict[str, Any]:
    """Serialize *metrics* into a validated persisted implementation baseline payload."""
    return _run(metrics).baseline_payload("fpga", invocation_run_id=invocation_run_id)


def fpga_metrics_from_baseline_payload(payload: Mapping[str, Any]) -> FpgaMetrics:
    """Reconstruct :class:`FpgaMetrics` from a validated persisted baseline payload."""
    data = validate_implementation_baseline(payload, expected_flow="fpga")
    status, metrics, conditions = data["status"], data["metrics"], data["conditions"]
    recipe, provenance, cache = data["recipe"], data["provenance"], data["cache"]
    waivers, findings = synth_waivers.read_stored_judgement(conditions)
    per_clock = {
        name: ClockTiming(
            clock=name,
            **{
                field: None if row.get(field) is None else float(row[field])
                for field in CLOCK_TIMING_FIELDS
            },
        )
        for name, row in metrics["per_clock"].items()
    }
    return FpgaMetrics(
        lut_count=int(metrics["lut_count"]),
        ff_count=int(metrics["ff_count"]),
        bram_count=None if metrics.get("bram_count") is None else float(metrics["bram_count"]),
        dsp_count=metrics.get("dsp_count"),
        wns_ns=None if metrics.get("wns_ns") is None else float(metrics["wns_ns"]),
        whs_ns=None if metrics.get("whs_ns") is None else float(metrics["whs_ns"]),
        hold_slack=metrics.get("hold_slack") or "",
        per_clock=per_clock,
        elapsed_s=float(status["elapsed_s"]),
        cached=bool(cache["cached"]),
        cache_fingerprint=str(cache["fingerprint"]) if cache.get("fingerprint") else "",
        latches=int(conditions["latches"]),
        comb_loops=int(conditions["comb_loops"]),
        multi_driven=int(conditions["multi_driven"]),
        returncode=int(status["tool_returncode"]),
        route_completed=bool(status["completion"]["route"]),
        timed_out=bool(status["timed_out"]),
        recipe_fingerprint=str(recipe["fingerprint"]),
        recipe_snapshot=dict(recipe["snapshot"]),
        run_evidence=dict(provenance["producer"]) if provenance.get("producer") else {},
        cache_consumer_run_id=(
            str(provenance["consumer_run_id"]) if provenance.get("consumer_run_id") else ""
        ),
        structural_findings=findings,
        synth_waivers=waivers,
    )
