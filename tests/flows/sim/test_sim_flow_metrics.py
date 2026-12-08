"""Typed metrics of the simulation and coverage Flows (issue #3497).

A run reports ``tests_failed``/``tests_total``, a Cycle Count per Test Run and, for a
coverage run, the five coverage percentages. The module under test is imported inside
the test bodies so a missing module fails the test, not collection.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from booley.flows.sim.execution.contract import SimulationTestOutcome
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.record.codec import canonical_json_bytes
from booley.flows.sim.record.coordinator import (
    NewSimulationRecordRunRequest,
    SimulationRecord,
    SimulationRecordPolicy,
)
from booley.flows.sim.record.coverage_execution import CoverageAggregateExecutor
from booley.flows.sim.record.store import SimulationRecordStore
from booley.flows.sim.record.store_records import observation_document
from booley.flows.sim.request import SimRequest
from booley.flows.sim.verilator_coverage import SimulationBuildResult, SimulationRunResult
from tests.flows.sim.simulation_record_test_support import (
    _admission,
    _coverage_simulation_record_plan,
    _observation,
    _simulation_outcome,
)
from tests.flows.sim.test_coverage_invocation import project
from tests.flows.sim.test_coverage_transaction import NativeExecution


def _row(test: str, **members: object) -> dict[str, object]:
    """One observation of *test*; a passing, assertion-clean, completed run by default."""
    return _observation(test) | members


# A timed-out Test Run as the serial executor records it (no verdict was observed).
_TIMED_OUT: dict[str, object] = {
    "execution": "timeout",
    "failure_class": "design",
    "functional": "not_observed",
    "assertions": "not_observed",
    "cycle_count": None,
}


def test_failing_and_timed_out_tests_count_as_failed(tmp_path: Path) -> None:
    from booley.flows.sim.metrics import simulation_flow_metrics

    outcome = _simulation_outcome(
        tmp_path,
        [
            _row("pass_test", cycle_count=120),
            _row("fail_test", functional="fail", failure_class="design"),
            _row("hang_test", **_TIMED_OUT),
        ],
        required=("pass_test", "fail_test", "hang_test"),
    )

    values = simulation_flow_metrics(outcome)

    # Exact equality: a plain run carries no coverage metric.
    assert values.plain == {"tests_failed": 2, "tests_total": 3}


GIT_LINE = "booley: git rev-parse HEAD: the measurement checkout is not a git repository"
VERILATOR_ERROR = "%Error: rtl/dut.sv:3:5: syntax error, unexpected x"


def _setup_failure_row(name: str, tail: str) -> dict[str, object]:
    """The row a failing Pre-Sim Command leaves for *name*, built as production builds it."""
    outcome = SimulationTestOutcome(
        name=name, verdict="elab_error", passed=False, elab_failed=True, error_tail=tail
    )
    return _row(name) | observation_document(outcome, execution="setup_error")


def test_failing_test_runs_keep_their_names_and_first_failure_line(tmp_path: Path) -> None:
    from booley.flows.metric_declarations import metrics_document
    from booley.flows.sim.metrics import simulation_flow_metrics, simulation_report_metric_values

    names = [f"t{index:02d}" for index in range(24)]
    rows = [_setup_failure_row(name, f"\n{GIT_LINE}\nsecond line") for name in names]
    rows += [_setup_failure_row("a_verbose", "x" * 300 + "\nsecond line"), _row("ok")]
    # Issue #4897: a cut build output tail starts with a source echo, not the error.
    rows += [_setup_failure_row("a_build", f"   3 | x\n{VERILATOR_ERROR}\n%Error: Exiting")]
    outcome = _simulation_outcome(tmp_path, rows, required=(*names, "a_verbose", "ok", "a_build"))

    values = simulation_flow_metrics(outcome)

    listed = values.counted_items["tests_failed"]
    assert [line.split(":")[0] for line in listed] == ["a_build", "a_verbose", *names[:18]]
    assert listed[0] == f"a_build: {VERILATOR_ERROR}"
    assert listed[2] == f"t00: {GIT_LINE}"
    assert listed[1] == f"a_verbose: {'x' * 200}"
    assert values.plain == {"tests_failed": 26, "tests_total": 27}
    assert values.per_test == {}
    stored = {"records": {"sim_0": {"metrics": metrics_document(lambda: values)}}}
    assert simulation_report_metric_values(json.loads(json.dumps(stored)))["sim_0"] == values


def test_inconclusive_test_counts_as_failed_and_its_cycles_are_not_a_value(tmp_path: Path) -> None:
    from booley.flows.sim.metrics import simulation_flow_metrics

    outcome = _simulation_outcome(
        tmp_path,
        [
            _row("ok", cycle_count=10),
            _row("silent", functional="inconclusive", cycle_count=77),
            _row("broken", functional="fail", failure_class="design", cycle_count=55),
        ],
        required=("ok", "silent", "broken"),
    )

    values = simulation_flow_metrics(outcome)

    assert values.plain == {"tests_failed": 2, "tests_total": 3}
    assert values.per_test == {"cycle_count": {"ok": 10}}


def test_cycle_count_is_keyed_by_test_run_name(tmp_path: Path) -> None:
    from booley.flows.sim.metrics import simulation_flow_metrics

    outcome = _simulation_outcome(
        tmp_path,
        [_row("reset", cycle_count=40), _row("smoke", cycle_count=90)],
        required=("reset", "smoke"),
        seeds={"smoke": 7},
    )

    values = simulation_flow_metrics(outcome)

    assert values.per_test == {"cycle_count": {"reset": 40, "smoke@7": 90}}


def test_test_run_without_a_cycle_count_gives_no_value(tmp_path: Path) -> None:
    from booley.flows.sim.metrics import simulation_flow_metrics

    outcome = _simulation_outcome(tmp_path, [_row("reset"), _row("count", cycle_count=3)])

    values = simulation_flow_metrics(outcome)

    assert values.per_test == {"cycle_count": {"count": 3}}


def test_incomplete_simulation_record_produces_no_metrics(tmp_path: Path) -> None:
    from booley.flows.metric_declarations import MetricsUnavailableError
    from booley.flows.sim.metrics import sim_table_metrics, simulation_flow_metrics

    outcome = _simulation_outcome(tmp_path, [_row("reset")], complete=False)

    for measure in (simulation_flow_metrics, sim_table_metrics):
        with pytest.raises(MetricsUnavailableError, match="did not finish"):
            measure(outcome)


def test_infrastructure_failure_produces_no_metrics(tmp_path: Path) -> None:
    from booley.flows.metric_declarations import MetricsUnavailableError
    from booley.flows.sim.metrics import sim_table_metrics, simulation_flow_metrics

    outcome = _simulation_outcome(
        tmp_path,
        [
            _row("reset"),
            _row(
                "count",
                execution="setup_error",
                failure_class="infrastructure",
                functional="not_observed",
                detail={"reason": "build crashed"},
            ),
        ],
    )

    for measure in (simulation_flow_metrics, sim_table_metrics):
        with pytest.raises(MetricsUnavailableError, match="count") as raised:
            measure(outcome)
        assert "(build crashed)" in str(raised.value)  # the first errored Test Run's reason


def test_cocotb_import_failure_produces_no_metrics_and_names_the_module(tmp_path: Path) -> None:
    from booley.flows.metric_declarations import MetricsUnavailableError
    from booley.flows.sim.backends.cocotb_results import IMPORT_FAILURE_PREFIX
    from booley.flows.sim.metrics import sim_table_metrics, simulation_flow_metrics

    reason = f"{IMPORT_FAILURE_PREFIX} 'tb_top': ModuleNotFoundError: No module named 'pyuvm'"
    outcome = _simulation_outcome(
        tmp_path,
        [_row("silent", functional="inconclusive", detail={"reason": reason})],
        required=("silent",),
    )

    for measure in (simulation_flow_metrics, sim_table_metrics):
        with pytest.raises(MetricsUnavailableError, match=r"tb_top.*pyuvm"):
            measure(outcome)


# ---- coverage runs ----------------------------------------------------------------------


def _coverage_record(metric: str, line: int, hits: int) -> str:
    """One native Verilator counter entry of *metric* at *line* of ``rtl/counter.sv``."""
    identity = (
        f"\x01f\x02rtl/counter.sv\x01l\x02{line}\x01n\x021"
        f"\x01h\x02TOP.counter\x01t\x02{metric}\x01o\x02point{line}"
    )
    return f"C '{identity}' {hits}\n"


class _MixedCoverageExecution(NativeExecution):
    """Hits chosen so every metric has a different, known percentage.

    line 1/2, branch 3/4, expression 1/1, toggle 2/3 and user (cover property) 1/5. A
    point's hits scale with *hits* so the merged database equals the sum of the runs.
    """

    def payload(self, hits: int) -> str:
        records = (
            ("line", (1, 0)),
            ("branch", (1, 1, 1, 0)),
            ("expr", (1,)),
            ("toggle", (1, 1, 0)),
            ("user", (1, 0, 0, 0, 0)),
        )
        body = ""
        line = 1
        for metric, point_hits in records:
            for point_hit in point_hits:
                body += _coverage_record(metric, line, point_hit * hits)
                line += 1
        return "# SystemC::Coverage-3\n" + body


class _TimedOutCoverageExecution(_MixedCoverageExecution):
    """The ``wrap`` Test Run never finishes; ``reset`` passes."""

    def run(self, request: Any) -> SimulationRunResult:
        result = super().run(request)
        if request.test.name == "wrap":
            return SimulationRunResult("timeout", termination="timeout", cycles=self.cycles)
        return result


def _coverage_outcome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution: Any) -> Any:
    """Run ``sim --coverage`` on a two-test Target; return its record outcome and report detail."""
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    project(tmp_path)
    data = tmp_path / ".booley"
    data.mkdir()
    (data / "tests.toml").write_text('[sim_0]\ntests = ["reset", "wrap"]\n')
    flow = SimulateFlow(coverage_execution=lambda *_args: execution)
    result = flow.execute(
        SimRequest(
            target="sim_0", work_dir=tmp_path, coverage=True, report_dir=tmp_path / "reports"
        )
    )
    # Private seam: the outcome is read before the Flow publishes it; the public result carries only the rendered report.
    outcome = next(iter(flow._simulation_record_outcomes), None)
    return outcome, json.loads(json.dumps(result.outcome.detail))


def test_coverage_run_returns_coverage_percents_with_simulation_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.metrics import coverage_run_sim_metric_values, simulation_flow_metrics

    outcome, detail = _coverage_outcome(tmp_path, monkeypatch, _MixedCoverageExecution(cycles=40))

    values = simulation_flow_metrics(outcome)

    observed = [(row["test_run"], row["cycle_count"]) for row in outcome.observations]
    assert observed == [("reset@1", 40), ("wrap@1", 40)]
    assert values.plain == {
        "tests_failed": 0,
        "tests_total": 2,
        "line_coverage": 50.0,
        "branch_coverage": 75.0,
        "expression_coverage": 100.0,
        # Exact fraction: a value rounded to two decimals (66.67) would fail this.
        "toggle_coverage": 200 / 3,
        "cover_property_coverage": 20.0,
    }
    assert values.per_test == {}  # the coverage table declares no Cycle Count
    sim = coverage_run_sim_metric_values(detail)["sim_0"]
    assert sim.plain == {"tests_failed": 0, "tests_total": 2}
    assert sim.per_test == {"cycle_count": {"reset@1": 40, "wrap@1": 40}}


def test_coverage_run_with_timed_out_test_keeps_simulation_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.metrics import coverage_run_sim_metric_values, simulation_flow_metrics

    outcome, detail = _coverage_outcome(
        tmp_path, monkeypatch, _TimedOutCoverageExecution(cycles=40)
    )

    values = simulation_flow_metrics(outcome)

    observed = [(row["test_run"], row["cycle_count"]) for row in outcome.observations]
    assert observed == [("reset@1", 40), ("wrap@1", None)]
    # Collection fails after a timeout: no coverage value, but the failing test is a value.
    assert values.plain == {"tests_failed": 1, "tests_total": 2}
    assert values.counted_items == {"tests_failed": ["wrap@1"]}
    sim = coverage_run_sim_metric_values(detail)["sim_0"]
    assert sim.plain == values.plain
    assert sim.per_test == {"cycle_count": {"reset@1": 40}}  # the timed-out run has no count
    assert sim.counted_items == values.counted_items


def test_a_coverage_collector_error_keeps_the_sim_table_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.metric_declarations import MetricsUnavailable
    from booley.flows.sim.metrics import (
        coverage_run_sim_metric_values,
        simulation_report_metric_values,
    )

    execution = _MixedCoverageExecution(cycles=40, missing=True)
    _, detail = _coverage_outcome(tmp_path, monkeypatch, execution)

    coverage = simulation_report_metric_values(detail)["sim_0"]
    assert isinstance(coverage, MetricsUnavailable)
    assert coverage.reason.startswith("the coverage collection did not complete")
    sim = coverage_run_sim_metric_values(detail)["sim_0"]
    assert sim.plain == {"tests_failed": 0, "tests_total": 2}
    assert sim.per_test == {"cycle_count": {"reset@1": 40, "wrap@1": 40}}


class _FailedBuildCoverageExecution(_MixedCoverageExecution):
    def build(self, request: Any) -> SimulationBuildResult:
        return SimulationBuildResult(False, "%Error: coverage instrumentation failed")


class _InfrastructureCoverageExecution(_MixedCoverageExecution):
    def run(self, request: Any) -> SimulationRunResult:
        return SimulationRunResult("inconclusive", infrastructure_error=True)


@pytest.mark.parametrize(
    ("execution", "why"),
    [
        pytest.param(
            _FailedBuildCoverageExecution,
            "the coverage-instrumented build failed, so no Test Run ran: "
            "%Error: coverage instrumentation failed",
            id="build-failure",
        ),
        # The abort leaves the Simulation Record unfinished: no entry for either table.
        pytest.param(_InfrastructureCoverageExecution, None, id="infrastructure-error"),
    ],
)
def test_a_coverage_run_without_a_verdict_gives_the_sim_table_no_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution: type, why: str | None
) -> None:
    from booley.flows.metric_declarations import MetricsUnavailable
    from booley.flows.sim.metrics import (
        coverage_run_sim_metric_values,
        simulation_report_metric_values,
    )

    _, detail = _coverage_outcome(tmp_path, monkeypatch, execution())

    coverage = simulation_report_metric_values(detail)
    sim = coverage_run_sim_metric_values(detail)
    if why is None:
        assert (coverage, sim) == ({}, {})
        return
    assert isinstance(coverage["sim_0"], MetricsUnavailable)
    assert sim["sim_0"] == MetricsUnavailable(why)


def test_boolean_cycle_count_gives_no_value(tmp_path: Path) -> None:
    from booley.flows.sim.metrics import simulation_flow_metrics

    outcome = _simulation_outcome(
        tmp_path, [_row("flag", cycle_count=True), _row("count", cycle_count=3)]
    )

    assert simulation_flow_metrics(outcome).per_test == {"cycle_count": {"count": 3}}


def test_unreadable_coverage_record_produces_no_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.metric_declarations import MetricsUnavailableError
    from booley.flows.sim.metrics import coverage_record_path, simulation_flow_metrics

    outcome, _ = _coverage_outcome(tmp_path, monkeypatch, _MixedCoverageExecution())
    coverage_record_path(outcome).write_bytes(b"{ not json")

    with pytest.raises(MetricsUnavailableError, match="Coverage Record could not be read"):
        simulation_flow_metrics(outcome)


def test_a_stored_coverage_record_keeps_its_old_failure_wording(tmp_path: Path) -> None:
    from booley.flows.sim.acceptance import publish_simulation_record_projections
    from booley.flows.sim.metrics import simulation_flow_metrics
    from booley.flows.sim.record import SimulationRecordOutcomeView

    plan, target = _coverage_simulation_record_plan(tmp_path)
    execution = _TimedOutCoverageExecution(cycles=40)
    record = SimulationRecord(
        CoverageAggregateExecutor(
            plans={target.handle.identity: target}, execution_factory=lambda *_args: execution
        )
    )
    invocation = tmp_path / "reports" / "1"
    invocation.mkdir(parents=True)
    policy = SimulationRecordPolicy()
    first = record.run(
        NewSimulationRecordRunRequest(
            plan, tmp_path, invocation.parent, policy, invocation, _admission()
        )
    )
    assert [row["detail"]["reason"] for row in first.observations] == ["", ""]
    # Rewrite the Result as a run before this wording change stored it.
    store = SimulationRecordStore(invocation / "targets/sim_0/record")
    (path,) = store.root.glob("work-items/*/result.json")
    document = json.loads(path.read_text(encoding="utf-8"))
    document["observations"][1]["detail"]["reason"] = "coverage simulation timeout"
    document["observations"][1]["detail"]["retired_member"] = {"kept": True}
    path.chmod(0o600)
    path.write_bytes(canonical_json_bytes(document))
    sim_json = invocation / "targets/sim_0/simulation.json"
    cp_doc = json.loads(sim_json.read_text(encoding="utf-8"))
    cp_obs = cp_doc["checkpoint"]["work_items"][0]["result"]["observations"][1]["detail"]
    cp_obs["reason"] = "coverage simulation timeout"
    cp_obs["retired_member"] = {"kept": True}
    sim_json.write_bytes(canonical_json_bytes(cp_doc))

    stored = record.run(
        NewSimulationRecordRunRequest(
            plan,
            tmp_path,
            invocation.parent,
            policy,
            record_directory=store.root,
            invocation_directory=invocation,
            admission=_admission(),
        )
    )
    publish_simulation_record_projections((stored,))

    assert stored.complete is True
    assert stored.aggregate_grade == first.aggregate_grade
    reasons = [row["detail"]["reason"] for row in stored.observations]
    assert reasons == ["", "coverage simulation timeout"]
    view = SimulationRecordOutcomeView(stored)
    assert [
        (o.test, o.seed, o.execution.value, o.reason, o.termination, o.build_stage)
        for o in view.observations
    ] == [
        ("reset", None, "completed", "", None, None),
        ("wrap", None, "timeout", "coverage simulation timeout", None, None),
    ]
    assert view.observations[1].document["detail"]["retired_member"] == {"kept": True}
    assert view.target.selector == "sim_0" and view.coverage_reference is not None
    assert simulation_flow_metrics(stored).counted_items == {
        "tests_failed": ["wrap: coverage simulation timeout"]
    }


def test_coverage_metrics_authenticate_against_completed_sibling_simulation_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.metric_declarations import MetricsUnavailableError
    from booley.flows.sim.metrics import coverage_record_path, simulation_flow_metrics

    outcome, _ = _coverage_outcome(tmp_path, monkeypatch, _MixedCoverageExecution(cycles=40))
    target_dir = coverage_record_path(outcome).parent
    sim_json = target_dir / "simulation.json"
    manifest_path = target_dir / "record" / "manifest.json"

    # Succeeds without legacy record/manifest.json when sibling simulation.json is complete.
    manifest_raw = manifest_path.read_bytes()
    manifest_path.unlink()
    try:
        assert simulation_flow_metrics(outcome).plain["toggle_coverage"] == 200 / 3
    finally:
        manifest_path.write_bytes(manifest_raw)

    # Rejects incomplete sibling simulation.json.
    sim_raw = sim_json.read_bytes()
    incomplete = json.loads(sim_raw)
    incomplete["complete"] = False
    sim_json.write_bytes(canonical_json_bytes(incomplete))
    with pytest.raises(MetricsUnavailableError, match="Coverage Record could not be read"):
        simulation_flow_metrics(outcome)

    # Rejects tampered checkpoint evidence in sibling simulation.json.
    tampered = json.loads(sim_raw)
    tampered["checkpoint"]["work_items"][0]["result"]["evidence"][0]["sha256"] = (
        "sha256:" + "0" * 64
    )
    sim_json.write_bytes(canonical_json_bytes(tampered))
    with pytest.raises(MetricsUnavailableError, match="Coverage Record could not be read"):
        simulation_flow_metrics(outcome)

    # Rejects missing sibling simulation.json.
    sim_json.unlink()
    with pytest.raises(MetricsUnavailableError, match="Coverage Record could not be read"):
        simulation_flow_metrics(outcome)


def test_custom_sim_metrics_emitted_for_passing_runs_only(tmp_path: Path) -> None:
    from booley.flows.metric_declarations import Better, metrics_document, metrics_from_document
    from booley.flows.sim.custom_metrics import CustomSimMetric, custom_metric_declarations
    from booley.flows.sim.metrics import sim_table_metrics, simulation_flow_metrics

    decls = custom_metric_declarations(
        (
            CustomSimMetric("loop_cycles", Better.LOWER, unit="cycles"),
            CustomSimMetric("ipc", Better.HIGHER),
            CustomSimMetric("bad_m", Better.LOWER),
            CustomSimMetric("dup_m", Better.LOWER),
            CustomSimMetric("gone_m", Better.LOWER),
            CustomSimMetric("other_m", Better.LOWER),
        )
    )
    outcome = _simulation_outcome(
        tmp_path,
        [
            _row(
                "ok",
                cycle_count=10,
                custom_metrics={
                    "loop_cycles": {"status": "observed", "value": 4},
                    "ipc": {"status": "unnamed", "value": 1.5},
                    "bad_m": {"status": "malformed", "value": None},
                    "dup_m": {"status": "duplicate", "value": None},
                    "gone_m": {"status": "missing", "value": None},
                    "other_m": {"status": "wrong_test", "value": None},
                },
            ),
            _row(
                "silent",
                functional="inconclusive",
                custom_metrics={"loop_cycles": {"status": "observed", "value": 9}},
            ),
            _row(
                "broken",
                functional="fail",
                failure_class="design",
                custom_metrics={"loop_cycles": {"status": "observed", "value": 7}},
            ),
        ],
        required=("ok", "silent", "broken"),
    )
    expected = {"cycle_count": {"ok": 10}, "loop_cycles": {"ok": 4}, "ipc": {"ok": 1.5}}
    reasons = {
        "bad_m": {"ok": "its record has no number"},
        "dup_m": {"ok": "its log has more than one record of it"},
        "gone_m": {"ok": "its log has no record of it"},
        "other_m": {"ok": "its log records it only for another test"},
    }
    for measure in (simulation_flow_metrics, sim_table_metrics):
        values = measure(outcome, custom_declarations=decls)
        assert values.per_test == expected
        assert values.per_test_reasons == reasons
        document = metrics_document(lambda values=values: values)
        assert metrics_from_document(json.loads(json.dumps(document))) == values


def test_coverage_run_persists_and_emits_custom_sim_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.custom_metrics import CustomMetricObservation
    from booley.flows.sim.metrics import coverage_run_sim_metric_values, simulation_flow_metrics

    class _CustomMetricsCoverageExecution(_MixedCoverageExecution):
        def run(self, request: Any) -> SimulationRunResult:
            base = super().run(request)
            val = 10 if request.test.name == "reset" else 20
            return SimulationRunResult(
                base.verdict,
                base.output,
                cycles=None,
                custom_metrics={
                    "loop_cycles": CustomMetricObservation("observed", val),
                    "ipc": CustomMetricObservation("unnamed", val / 10.0),
                    "queue": CustomMetricObservation("duplicate")
                    if request.test.name == "wrap"
                    else CustomMetricObservation("observed", 3),
                },
            )

    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    project(tmp_path)
    data = tmp_path / ".booley"
    data.mkdir()
    (data / "tests.toml").write_text('[sim_0]\ntests = ["reset", "wrap"]\n', encoding="utf-8")
    (data / "metrics.toml").write_text(
        '[sim_metrics.loop_cycles]\nbetter = "lower"\n[sim_metrics.ipc]\nbetter = "higher"\n'
        '[sim_metrics.queue]\nbetter = "lower"\n',
        encoding="utf-8",
        newline="\n",
    )
    flow = SimulateFlow(coverage_execution=lambda *_args: _CustomMetricsCoverageExecution())
    result = flow.execute(
        SimRequest(
            target="sim_0", work_dir=tmp_path, coverage=True, report_dir=tmp_path / "reports"
        )
    )
    outcome = next(iter(flow._simulation_record_outcomes), None)
    assert outcome is not None
    detail = json.loads(json.dumps(result.outcome.detail))

    observed = {row["test_run"]: row["custom_metrics"] for row in outcome.observations}
    assert observed == {
        "reset@1": {
            "loop_cycles": {"status": "observed", "value": 10},
            "ipc": {"status": "unnamed", "value": 1.0},
            "queue": {"status": "observed", "value": 3},
        },
        "wrap@1": {
            "loop_cycles": {"status": "observed", "value": 20},
            "ipc": {"status": "unnamed", "value": 2.0},
            "queue": {"status": "duplicate", "value": None},
        },
    }
    assert simulation_flow_metrics(outcome).per_test == {}
    sim = coverage_run_sim_metric_values(detail)["sim_0"]
    assert sim.per_test == {
        "loop_cycles": {"reset@1": 10, "wrap@1": 20},
        "ipc": {"reset@1": 1.0, "wrap@1": 2.0},
        "queue": {"reset@1": 3},
    }
    assert sim.per_test_reasons == {"queue": {"wrap@1": "its log has more than one record of it"}}
