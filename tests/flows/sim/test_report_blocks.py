"""The Simulation report blocks order Targets and mark a warned Target."""

from __future__ import annotations

from typing import Any

from booley.flows.sim.report_blocks import simulation_report_blocks
from booley.presentation.report_blocks import Rows, Text


def _record(grade: str, *, failed: bool = False, warnings: tuple[str, ...] = ()) -> dict[str, Any]:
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


def test_a_warned_target_sorts_between_failing_and_passing_targets() -> None:
    detail = {
        "records": {
            "clean": _record("pass"),
            "warned": _record("pass", warnings=("planning diagnostic",)),
            "broken": _record("fail", failed=True),
        }
    }

    blocks = simulation_report_blocks(detail)

    assert blocks is not None
    title, (table, note) = blocks.sections[0]
    assert title == "Simulation Targets" and isinstance(table, Rows)
    assert [row[0] for row in table.rows] == ["broken", "warned", "clean"]
    assert table.tones == ("fail", "warn", "met")
    assert note == Text("warned: planning diagnostic", "warn")


def test_a_run_without_results_has_no_blocks() -> None:
    assert simulation_report_blocks({"records": {}, "targets": []}) is None
