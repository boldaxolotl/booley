"""Simulation report details in the producer's shape, with the blocks the Flow stores."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from booley.flows.sim.report_blocks import simulation_report_blocks


def simulation_record(
    grade: str = "pass", *, failed: bool = False, warnings: tuple[str, ...] = ()
) -> dict[str, Any]:
    """One Target's Simulation Record with a single ``smoke`` Test Run."""
    run = {
        "test": "smoke",
        "execution": "completed",
        "functional": "fail" if failed else "pass",
        "assertions": "clean",
        "failure_class": None,
        "cycle_count": 7,
        "detail": {},
    }
    return {
        "grade": grade,
        "complete": True,
        "warnings": list(warnings),
        "observations": [run],
        "observation_total": 1,
        "observations_truncated": False,
    }


def coverage_target(
    evaluation: str,
    metrics: Mapping[str, tuple[float | None, float | None]] | None = None,
    **extra: str,
) -> dict[str, Any]:
    """One Target's coverage results; *metrics* maps a name to its percent and minimum."""
    return {
        "simulation": "pass",
        "collection": "complete",
        "evaluation": evaluation,
        "coverage_metrics": {
            name: {
                "percent": percent,
                "threshold": minimum,
                "met": None if minimum is None else percent is not None and percent >= minimum,
            }
            for name, (percent, minimum) in (metrics or {}).items()
        },
        **extra,
    }


def coverage_report(
    targets: Mapping[str, Any], records: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The ``detail`` and ``report_blocks`` of a coverage run's ``report.json``."""
    detail = {"coverage": True, "targets": targets, "records": records or {}}
    blocks = simulation_report_blocks(detail)
    assert blocks is not None
    return {"detail": detail, "report_blocks": blocks.as_json()}
