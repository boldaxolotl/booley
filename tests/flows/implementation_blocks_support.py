"""Reports for ASIC Synthesis and FPGA Targets, built with the code that writes them."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from booley.flows.implementation_report import (
    ImplementationContext,
    ImplementationRun,
    MetricPolicy,
    build_implementation_aggregate,
    build_implementation_report,
)

_QUIET = {
    "has_critical": False,
    "latches": 0,
    "unexpected_latches": 0,
    "comb_loops": 0,
    "unexpected_comb_loops": 0,
    "multi_driven": 0,
}
_REQUIRED = {"synth": ("area_kge",), "fpga": ("lut_count", "ff_count")}


def target_run(
    metrics: Mapping[str, Any] | None = None,
    conditions: Mapping[str, Any] | None = None,
    *,
    passed: bool = True,
    **fields: Any,
) -> ImplementationRun:
    """One Target's run; *fields* are the other ``ImplementationRun`` fields."""
    return ImplementationRun(
        passed=passed,
        tool_returncode=0 if passed else 1,
        metrics={"per_clock": {}, **(metrics or {})},
        conditions={**_QUIET, **(conditions or {})},
        **fields,
    )


def implementation_report(
    flow: str,
    runs: Mapping[str, ImplementationRun],
    baselines: Mapping[str, ImplementationRun] | None = None,
) -> dict[str, Any]:
    """The ``detail`` and ``report_blocks`` a *flow* run stores for these Targets."""
    # Imported here so the tests that do not call this still import on a base without the builder.
    from booley.flows.implementation_report_blocks import implementation_report_blocks

    policy = MetricPolicy((), required_comparison_metrics=_REQUIRED[flow])
    reports = {
        target: build_implementation_report(
            ImplementationContext(flow=flow, target=target, invocation_run_id="run-1"),
            run,
            (baselines or {}).get(target),
            policy,
        )
        for target, run in runs.items()
    }
    detail = build_implementation_aggregate(reports).detail
    return {
        "detail": {"implementation": detail},
        "report_blocks": implementation_report_blocks(flow, detail).as_json(),
    }
