"""Synthesis adapter for the shared implementation-report module."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from booley.core.boundary import BoundaryError
from booley.evidence.timing import CLOCK_TIMING_FIELDS, ClockTiming
from booley.flows import synth_waivers
from booley.flows.implementation_report import (
    ImplementationContext,
    ImplementationReport,
    ImplementationRun,
    MetricPolicy,
    build_implementation_report,
    validate_implementation_baseline,
)
from booley.flows.synth.mode import SynthMode
from booley.flows.synth.warnings import WarningSummary

if TYPE_CHECKING:
    from .flow import SynthMetrics

_EDA_WARNING_RE = re.compile(
    r"^\d+ actionable EDA warning occurrence\(s\) across (\d+) unique diagnostic\(s\)$"
)

_SYNTH_DELTA_METRICS = (
    "area_um2",
    "area_kge",
    "cell_count",
    "wire_count",
    "wns_ns",
    "whs_ns",
    "reg2reg_slack_ns",
    "reg2reg_fmax_mhz",
)


def _timing_reasons(
    metrics: SynthMetrics, *, fatal: bool
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    reasons: list[str] = []
    detail = metrics.qor_detail()
    for label, key in (("setup", "wns_ns"), ("hold", "whs_ns")):
        value = detail.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value < 0:
            reasons.append(f"{label} slack {value:.3f} ns")
    resolved = tuple(reasons)
    return ((), resolved) if fatal else (resolved, ())


def _io_bound(metrics: SynthMetrics) -> bool:
    worst = metrics.wns_ns
    register = metrics.reg2reg_slack_ns
    return worst is not None and register is not None and worst < register - 1e-3


def _eda_warning_reasons(metrics: SynthMetrics) -> tuple[str, ...]:
    summary = metrics.warning_summary
    if not summary.actionable_warnings:
        return ()
    return (
        f"{summary.actionable_warnings} actionable EDA warning occurrence(s) "
        f"across {summary.actionable_unique_warnings} unique diagnostic(s)",
    )


def _failure_reasons(metrics: SynthMetrics, timing: tuple[str, ...]) -> tuple[str, ...]:
    if metrics.passed:
        return timing
    if metrics.termination == "infrastructure_error":
        return ()
    return (metrics.failure_reason(), *timing)


def _run(metrics: SynthMetrics, *, fatal_timing: bool) -> ImplementationRun:
    warnings, failures = _timing_reasons(metrics, fatal=fatal_timing)
    warnings = (*warnings, *_eda_warning_reasons(metrics))
    conditions = {
        **metrics.structural_detail(),
        "process_count": metrics.process_count,
        "io_bound_critical": _io_bound(metrics),
        **synth_waivers.stored_judgement(metrics.synth_waivers, metrics.structural_findings),
    }
    if metrics.unconstrained is not None:
        conditions["unconstrained"] = metrics.unconstrained.to_detail()
    return ImplementationRun(
        passed=metrics.passed,
        tool_returncode=metrics.returncode,
        timed_out=metrics.timed_out,
        infra_error=metrics.infra_error or None,
        elapsed_s=metrics.elapsed_s,
        termination=metrics.termination,
        warning_reasons=warnings if metrics.passed else (),
        failure_reasons=_failure_reasons(metrics, failures),
        metrics=metrics.qor_detail(),
        conditions=conditions,
        completion={
            "yosys": metrics.yosys_complete,
            "timing": metrics.timing_complete,
            "structural_checks": metrics.structural_checks_complete,
            "ppa": metrics.ppa_complete,
        },
        resources={"peak_rss_mb": metrics.peak_rss_mb},
        diagnostic_excerpt=metrics.failure_output or None,
        recipe_fingerprint=metrics.recipe_fingerprint or None,
        recipe_snapshot=metrics.recipe_snapshot,
        provenance=metrics.run_evidence,
        cache={
            name: producer
            for name, producer in (
                ("yosys_reuse", metrics.yosys_reuse),
                ("openroad_reuse", metrics.openroad_reuse),
            )
            if producer
        },
        artifacts={
            **({"log": metrics.log_path} if metrics.log_path else {}),
            **({"dirs": dict(metrics.dirs)} if metrics.dirs else {}),
        },
    )


def build_synth_implementation_report(
    context: ImplementationContext,
    current: SynthMetrics,
    baseline: SynthMetrics | None,
    *,
    fatal_timing: bool,
) -> ImplementationReport:
    """Normalize synthesis evidence and build its canonical v1 report."""
    policy = MetricPolicy(
        delta_metrics=_SYNTH_DELTA_METRICS, required_comparison_metrics=("area_kge",)
    )
    run = _run(current, fatal_timing=fatal_timing)
    if current.worst_paths:
        # Not in _run: a baseline's paths are neither reported nor stored.
        paths = {
            path.kind: {
                "start": path.start,
                "end": path.end,
                "slack_ns": path.slack_ns,
                "levels": path.levels,
                **({} if path.report in current.missing_reports else {"report": path.report}),
            }
            for path in current.worst_paths
        }
        run = replace(run, conditions={**run.conditions, "worst_paths": paths})
    return build_implementation_report(
        context,
        run,
        _run(baseline, fatal_timing=fatal_timing) if baseline is not None else None,
        policy,
    )


def _opt_float(mapping: Mapping[str, Any], key: str) -> float | None:
    value = mapping.get(key)
    return None if value is None else float(value)


def _actionable_unique_from_reasons(reasons: Any) -> int | None:
    for reason in reasons if isinstance(reasons, list) else ():
        if isinstance(reason, str) and (match := _EDA_WARNING_RE.match(reason)):
            return int(match.group(1))
    return None


def _per_clock_from_baseline(raw: Mapping[str, Any]) -> dict[str, ClockTiming]:
    return {
        name: ClockTiming(clock=name, **{f: _opt_float(row, f) for f in CLOCK_TIMING_FIELDS})
        for name, row in raw.items()
    }


def synth_baseline_payload(
    metrics: SynthMetrics, *, fatal_timing: bool = False, invocation_run_id: str = ""
) -> dict[str, Any]:
    """Serialize *metrics* into a validated persisted implementation baseline payload."""
    return _run(metrics, fatal_timing=fatal_timing).baseline_payload(
        "synth", invocation_run_id=invocation_run_id
    )


def synth_metrics_from_baseline_payload(payload: Mapping[str, Any]) -> SynthMetrics:
    """Reconstruct :class:`SynthMetrics` from a validated persisted baseline payload.

    Raises :class:`ValueError` for a payload that cannot be judged again.
    """
    from .flow import SynthMetrics

    data = validate_implementation_baseline(payload, expected_flow="synth")
    st, m, c = data["status"], data["metrics"], data["conditions"]
    comp, recipe, prov = st["completion"], data["recipe"], data["provenance"]
    warnings = WarningSummary.from_detail(
        c["warning_summary"],
        actionable_unique_warnings=_actionable_unique_from_reasons(st["warning_reasons"]),
    )
    waivers, findings = synth_waivers.read_stored_judgement(c)
    metrics = SynthMetrics(
        area_um2=_opt_float(m, "area_um2"),
        area_source=m.get("area_source", ""),
        area_kge=float(m["area_kge"]),
        cells=m.get("cell_count"),
        cell_count_source=m.get("cell_count_source", ""),
        wire_count=int(m["wire_count"]),
        process_count=int(c["process_count"]),
        wns_ns=_opt_float(m, "wns_ns"),
        per_clock=_per_clock_from_baseline(m["per_clock"]),
        synth_mode=SynthMode(m["synth_mode"]) if m["synth_mode"] else None,
        estimated_fmax_mhz=_opt_float(m, "estimated_fmax_mhz"),
        reg2reg_slack_ns=_opt_float(m, "reg2reg_slack_ns"),
        reg2reg_fmax_mhz=_opt_float(m, "reg2reg_fmax_mhz"),
        elapsed_s=float(st["elapsed_s"]),
        latches=int(c["latches"]),
        comb_loops=int(c["comb_loops"]),
        multi_driven=int(c["multi_driven"]),
        warning_summary=warnings,
        returncode=int(st["tool_returncode"]),
        timed_out=bool(st["timed_out"]),
        termination=str(st["termination"]),
        yosys_complete=bool(comp["yosys"]),
        timing_complete=bool(comp["timing"]),
        structural_checks_complete=bool(comp["structural_checks"]),
        ppa_complete=bool(comp["ppa"]),
        peak_rss_mb=_opt_float(st["resources"], "peak_rss_mb"),
        recipe_fingerprint=str(recipe["fingerprint"]),
        recipe_snapshot=dict(recipe["snapshot"]),
        run_evidence=dict(prov["producer"]) if prov.get("producer") else {},
        failure_output=st.get("diagnostic_excerpt") or "",
        structural_findings=findings,
        synth_waivers=waivers,
    )
    # The payload does not keep everything a failure reason can name, such as latch cell types.
    if not metrics.passed and metrics.failure_reason() not in st["failure_reasons"]:
        raise BoundaryError("the stored evidence does not give the run's failure reason")
    return metrics
