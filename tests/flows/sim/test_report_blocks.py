"""The Simulation report blocks order Targets and mark a warned Target."""

from __future__ import annotations

from booley.flows.sim.report_blocks import simulation_report_blocks
from booley.presentation.report_blocks import Rows, Text
from tests.flows.sim.report_blocks_support import coverage_target, simulation_record


def test_a_warned_target_sorts_between_failing_and_passing_targets() -> None:
    detail = {
        "records": {
            "clean": simulation_record("pass"),
            "warned": simulation_record("pass", warnings=("planning diagnostic",)),
            "broken": simulation_record("fail", failed=True),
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


def test_coverage_without_targets_or_records_has_no_blocks() -> None:
    assert simulation_report_blocks({"coverage": True, "targets": {}, "records": {}}) is None


def test_a_failed_simulation_marks_an_ungated_coverage_target_failing() -> None:
    detail = {
        "coverage": True,
        "targets": {
            "ok": coverage_target("pass", {"line": (100.0, 90.0)}),
            "broken": coverage_target("not_requested", simulation="fail"),
        },
        "records": {},
    }

    blocks = simulation_report_blocks(detail)

    assert blocks is not None
    table = blocks.sections[0][1][0]
    assert isinstance(table, Rows) and [row[0] for row in table.rows] == ["broken", "ok"]
    assert table.tones == ("fail", "met")


def test_coverage_blocks_mark_unmet_and_untrusted_targets_first() -> None:
    detail = {
        "coverage": True,
        "targets": {
            "met": coverage_target("pass", {"line": (100.0, 90.0)}),
            "ungated": coverage_target("not_requested", {"line": (66.67, None)}),
            "unmet": coverage_target("fail", {"line": (95.0, 90.0), "toggle": (None, 50.0)}),
            "blocked": coverage_target("blocked"),
            "partial": coverage_target("not_requested", collection="incomplete"),
            "errored": coverage_target(
                "not_requested", collection="infrastructure_error", error="merge failed"
            ),
        },
        "records": {"met": simulation_record(), "unmet": simulation_record("fail", failed=True)},
    }

    blocks = simulation_report_blocks(detail)

    assert blocks is not None
    assert blocks.headline == "Coverage: 1/6 Targets met"
    assert [title for title, _ in blocks.sections] == [
        "Coverage",
        "Coverage Metrics",
        "Simulation Targets",
        "Test Runs · unmet",
        "Test Runs · met",
    ]
    (targets, error), (metrics,) = blocks.sections[0][1], blocks.sections[1][1]
    assert isinstance(targets, Rows) and isinstance(metrics, Rows)
    assert [(row[0], tone) for row, tone in zip(targets.rows, targets.tones, strict=True)] == [
        ("unmet", "fail"),
        ("blocked", "fail"),
        ("partial", "fail"),
        ("errored", "fail"),
        ("met", "met"),
        ("ungated", None),
    ]
    assert error == Text("errored: merge failed", "fail")
    assert metrics.rows == (
        ("toggle", "unmet", "n/a", "50%", "unmet"),
        ("line", "met", "100%", "90%", "met"),
        ("line", "unmet", "95%", "90%", "met"),
        ("line", "ungated", "66.67%", "—", "—"),
    )
    assert metrics.tones == ("fail", "met", "met", None)
    assert blocks.highlights[-2:] == (
        ("unmet · Failed", "smoke", "fail"),
        ("unmet · Coverage toggle", "n/a (min 50%, missed)", "fail"),
    )


def test_a_failing_target_without_metrics_is_highlighted() -> None:
    detail = {"coverage": True, "targets": {"top": coverage_target("blocked")}, "records": {}}

    blocks = simulation_report_blocks(detail)

    assert blocks is not None
    assert blocks.highlights == (
        ("Coverage", "0/1 Targets met", "fail"),
        ("top", "simulation pass · collection complete · evaluation blocked", "fail"),
    )
