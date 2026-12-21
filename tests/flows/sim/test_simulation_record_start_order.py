"""The order multi-lane Simulation Record items start in, from recorded run times (#7703)."""

from __future__ import annotations

from typing import Any

import pytest

from booley.flows.job_estimates import JobRequest


def _run_time(test_run: str, wall_s: float | None) -> dict[str, Any]:
    key = {"target": "sim", "phase": "sim_run", "flags": [], "test_run": test_run}
    return {"key": key, "wall_s": wall_s}


@pytest.mark.parametrize(
    ("items", "test_runs", "records", "expected"),
    [
        # 10 + 15 outlasts 20; neither the first key nor the largest one would.
        pytest.param(
            ["b", "a"],
            [("b",), ("a1", "a2")],
            [_run_time("b", 20.0), _run_time("a1", 10.0), _run_time("a2", 15.0)],
            ["a", "b"],
            id="several-keys",
        ),
        pytest.param(
            ["b", "a"],
            [("b",), ("a",)],
            [_run_time("b", None), _run_time("a", None)],
            ["b", "a"],
            id="no-run-time",
        ),
    ],
)
def test_longest_first_orders_by_summed_median_run_time(
    items: list[str],
    test_runs: list[tuple[str, ...]],
    records: list[dict[str, Any]],
    expected: list[str],
) -> None:
    from booley.flows.sim.record.start_order import longest_first

    requests = [JobRequest("sim", "sim", test_runs=runs) for runs in test_runs]

    assert longest_first(items, requests, records) == expected
