"""Mutation report details in the producer's shape, with the blocks the Flow stores."""

from __future__ import annotations

from typing import Any

from booley.flows.mutation.flow import MutationFlow
from booley.runtime.endpoint_execution import EXIT_FAILURE, EndpointOutcome


def mutant(index: int, status: str, **extra: Any) -> dict[str, Any]:
    """One ``classified`` row of a campaign, as ``MutationSummary.classify`` writes it."""
    return {
        "index": index,
        "id": f"M{index:03d}",
        "category": "arith",
        "file": "rtl/alu.sv",
        "line": 10 + index,
        "status": status,
        "timed_out": False,
        "sim_output_snippet": "",
        "log": None,
        "first_killing_test": None,
        **extra,
    }


def mutation_report(detail: dict[str, Any]) -> dict[str, Any]:
    """The ``detail`` and ``report_blocks`` of a Mutation run's ``report.json``.

    The blocks come from the Flow's public report hook, so a test reads what a real run stores.
    """
    outcome = EndpointOutcome(exit_code=EXIT_FAILURE, detail=detail)
    MutationFlow().refresh_report_detail(outcome)
    return {"detail": detail, "report_blocks": outcome.report_blocks}
