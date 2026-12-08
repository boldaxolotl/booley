"""Tests for ``booley.measurement.verdicts``: one verdict per reported metric (#3949)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from booley.flows.metric_declarations import Better, FlowMetricValues
from booley.flows.sim.custom_metrics import CustomSimMetric
from booley.measurement.metrics_file import Bound, TableRules, TrackedMetric
from booley.measurement.run_document import Verdict
from booley.measurement.verdicts import (
    FlowFailed,
    FlowNotStarted,
    FlowValues,
    evaluate_table,
    measure_exit_code,
)


def _bound(
    key: str,
    metric: str,
    limit: str,
    value: float,
    prefix: str | None = None,
    test_run: str | None = None,
) -> Bound:
    return Bound(key, metric, limit, value, prefix, test_run, None)  # type: ignore[arg-type]


def _tracked(key: str, metric: str, prefix: str | None = None) -> TrackedMetric:
    return TrackedMetric(key, metric, prefix, None)


def _rules(
    flow: str, bounds: tuple[Bound, ...] = (), tracked: tuple[TrackedMetric, ...] = ()
) -> TableRules:
    return TableRules("t", "vlnv:x#t", flow, bounds, tracked)


def _values(
    plain: dict[str, float] | None = None,
    per_clock: dict[str, dict[str, float]] | None = None,
    per_test: dict[str, dict[str, float]] | None = None,
) -> FlowMetricValues:
    return FlowMetricValues(plain=plain or {}, per_clock=per_clock or {}, per_test=per_test or {})


def _flow_values(values: FlowMetricValues, clocks: tuple[str, ...] = ()) -> Any:
    return FlowValues(values=values, clocks=clocks)


def test_enforced_metric_is_met_at_its_bound_and_unmet_past_it() -> None:
    max_rules = _rules("synth", (_bound("cell_count_max", "cell_count", "max", 100),))
    min_rules = _rules("sim", (_bound("tests_total_min", "tests_total", "min", 5),))
    r2r = _rules("synth", (_bound("reg2reg_fmax_mhz_min", "reg2reg_fmax_mhz", "min", 250.0),))
    cases = [
        (max_rules, "cell_count", 100, Verdict.MET, 100),
        (max_rules, "cell_count", 101, Verdict.UNMET, 100),
        (min_rules, "tests_total", 5, Verdict.MET, 5),
        (min_rules, "tests_total", 4, Verdict.UNMET, 5),
        (r2r, "reg2reg_fmax_mhz", 250.0, Verdict.MET, 250.0),
        (r2r, "reg2reg_fmax_mhz", 249.5, Verdict.UNMET, 250.0),
    ]
    for rules, metric, value, verdict, bound in cases:
        (result,) = evaluate_table(rules, _flow_values(_values({metric: value})))
        assert result.verdict is verdict, (metric, value)
        assert result.value == value
        assert result.bound == bound
        if verdict is Verdict.UNMET:
            assert str(value) in result.detail and str(bound) in result.detail
        else:
            assert result.detail is None
    (above,) = evaluate_table(max_rules, _flow_values(_values({"cell_count": 101})))
    assert "above" in above.detail
    (below,) = evaluate_table(min_rules, _flow_values(_values({"tests_total": 4})))
    assert "below" in below.detail
    assert evaluate_table(r2r, _flow_values(_values()))[0].verdict is Verdict.ERROR


def test_tracked_metric_is_tracked_and_a_missing_metric_is_error() -> None:
    rules = _rules(
        "synth",
        (_bound("cell_count_max", "cell_count", "max", 100),),
        (_tracked("area_um2", "area_um2"),),
    )
    bound_result, tracked_result = evaluate_table(
        rules, _flow_values(_values({"cell_count": 90, "area_um2": 12.5}))
    )
    assert bound_result.verdict is Verdict.MET
    assert tracked_result.verdict is Verdict.TRACKED
    assert tracked_result.bound is None
    assert tracked_result.value == 12.5
    assert tracked_result.detail is None

    # Tracked metric missing: error naming the metric; the table exits 2 although the bound is met.
    results = evaluate_table(rules, _flow_values(_values({"cell_count": 90})))
    assert results[0].verdict is Verdict.MET
    assert results[1].verdict is Verdict.ERROR
    assert "area_um2" in results[1].detail
    assert measure_exit_code(r.verdict for r in results) == 2

    # Enforced metric missing: error naming the metric.
    results = evaluate_table(rules, _flow_values(_values({"area_um2": 1.0})))
    assert results[0].verdict is Verdict.ERROR
    assert "cell_count" in results[0].detail
    assert results[0].value is None
    assert results[0].bound == 100


def test_flow_outcome_decides_a_table_without_values() -> None:
    rules = _rules(
        "sim",
        (_bound("tests_failed_max", "tests_failed", "max", 0),),
        (_tracked("tests_total", "tests_total"),),
    )
    failed = evaluate_table(rules, FlowFailed("verilator: not found"))
    not_started = evaluate_table(rules, FlowNotStarted("stopped after another table"))
    for results, verdict, text in (
        (failed, Verdict.ERROR, "verilator: not found"),
        (not_started, Verdict.NOT_EVALUATED, "stopped after another table"),
    ):
        assert [r.verdict for r in results] == [verdict, verdict]
        assert all(text in r.detail for r in results)
        assert all(r.value is None for r in results)
        assert results[0].bound == 0
        assert results[1].bound is None

    # A Target with values is judged on them even when a test failed.
    (failing, total) = evaluate_table(
        rules, _flow_values(_values({"tests_failed": 2, "tests_total": 7}))
    )
    assert failing.verdict is Verdict.UNMET
    assert total.verdict is Verdict.TRACKED


def test_clock_prefix_must_name_one_reported_clock() -> None:
    two = _flow_values(
        _values(per_clock={"fmax_mhz": {"clk_a": 200.0, "clk_b": 300.0}}), ("clk_a", "clk_b")
    )
    rules = _rules(
        "synth",
        (
            _bound("clk_x.fmax_mhz_min", "fmax_mhz", "min", 150, prefix="clk_x"),
            _bound("fmax_mhz_min", "fmax_mhz", "min", 150),
        ),
        (_tracked("fmax_mhz", "fmax_mhz"),),
    )
    for result in evaluate_table(rules, two):
        assert result.verdict is Verdict.ERROR, result.key
        assert "clk_a" in result.detail and "clk_b" in result.detail
    # The unprefixed forms ask for a prefix, quoted the way TOML needs it.
    assert all("prefix" in result.detail for result in evaluate_table(rules, two)[1:])

    single_rules = _rules("synth", (_bound("fmax_mhz_min", "fmax_mhz", "min", 150),))
    for fmax, verdict in ((200.0, Verdict.MET), (100.0, Verdict.UNMET)):
        one = _flow_values(_values(per_clock={"fmax_mhz": {"clk": fmax}}), ("clk",))
        (result,) = evaluate_table(single_rules, one)
        assert result.verdict is verdict
        assert result.value == fmax

    no_value = _flow_values(_values(), ("clk",))
    (result,) = evaluate_table(single_rules, no_value)
    assert result.verdict is Verdict.ERROR
    assert "clk" in result.detail

    none_reported = _flow_values(_values())
    prefixed_rules = _rules(
        "synth", (_bound("clk.fmax_mhz_min", "fmax_mhz", "min", 150, prefix="clk"),)
    )
    for table in (single_rules, prefixed_rules):
        (result,) = evaluate_table(table, none_reported)
        assert result.verdict is Verdict.ERROR
        assert "no clock" in result.detail


def test_reported_clock_without_a_value_is_error() -> None:
    outcome = _flow_values(_values(per_clock={"fmax_mhz": {"clk_a": 200.0}}), ("clk_a", "clk_b"))
    rules = _rules(
        "synth",
        (
            _bound("fmax_mhz_min", "fmax_mhz", "min", 150),
            _bound("clk_b.fmax_mhz_min", "fmax_mhz", "min", 150, prefix="clk_b"),
            _bound("clk_a.fmax_mhz_min", "fmax_mhz", "min", 150, prefix="clk_a"),
        ),
    )
    unprefixed, missing, present = evaluate_table(rules, outcome)
    assert unprefixed.verdict is Verdict.ERROR
    assert "clk_a" in unprefixed.detail and "clk_b" in unprefixed.detail
    assert "prefix" in unprefixed.detail
    assert missing.verdict is Verdict.ERROR
    assert "clk_b" in missing.detail and "no fmax_mhz value" in missing.detail
    assert present.verdict is Verdict.MET


def test_per_test_metric_reads_its_test_run() -> None:
    rules = _rules(
        "sim", (_bound("smoke.cycle_count_max", "cycle_count", "max", 50, "smoke", "smoke@1"),)
    )
    (met,) = evaluate_table(
        rules, _flow_values(_values(per_test={"cycle_count": {"smoke@1": 40}}))
    )
    assert met.verdict is Verdict.MET
    (error,) = evaluate_table(
        rules, _flow_values(_values(per_test={"cycle_count": {"other@1": 40}}))
    )
    assert error.verdict is Verdict.ERROR
    assert "smoke@1" in error.detail

    custom = TableRules(
        "t",
        "vlnv:x#t",
        "sim",
        (_bound("smoke.ipc_min", "ipc", "min", 1.0, "smoke", "smoke@1"),),
        (TrackedMetric("smoke.queue_depth", "queue_depth", "smoke", "smoke@1"),),
        custom_metrics=(
            CustomSimMetric("ipc", Better.HIGHER),
            CustomSimMetric("queue_depth", Better.LOWER),
        ),
    )
    for ipc, verdict in ((1.2, Verdict.MET), (0.8, Verdict.UNMET)):
        per_test = {"ipc": {"smoke@1": ipc}, "queue_depth": {"smoke@1": 3}}
        results = evaluate_table(custom, _flow_values(_values(per_test=per_test)))
        assert [r.verdict for r in results] == [verdict, Verdict.TRACKED]
    unobserved = replace(
        _values(),
        per_test_reasons={
            "ipc": {"smoke@1": "its record has no number"},
            "queue_depth": {"smoke@1": "its log has no record of it"},
        },
    )
    assert [(r.verdict, r.detail) for r in evaluate_table(custom, _flow_values(unobserved))] == [
        (Verdict.ERROR, "no ipc for Test Run smoke@1: its record has no number"),
        (Verdict.ERROR, "no queue_depth for Test Run smoke@1: its log has no record of it"),
    ]
    bare = evaluate_table(custom, _flow_values(_values()))[0]
    assert (bare.verdict, bare.detail) == (Verdict.ERROR, "no ipc for Test Run smoke@1")


def test_exit_code_of_a_set_of_verdicts() -> None:
    cases = [
        ([Verdict.MET, Verdict.TRACKED, Verdict.NOT_EVALUATED], 0),
        ([Verdict.MET, Verdict.UNMET], 1),
        ([Verdict.UNMET, Verdict.ERROR], 2),
    ]
    for verdicts, code in cases:
        assert measure_exit_code(verdicts) == code, verdicts
