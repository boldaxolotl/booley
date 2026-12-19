from __future__ import annotations

from dataclasses import replace
from fractions import Fraction
from types import MappingProxyType

import pytest

from booley.flows.sim.coverage_json import content_digest
from booley.flows.sim.coverage_policy import (
    CoverageCriterion,
    CoverageThreshold,
    StoredEvaluationError,
    WaiverSet,
    criterion_from_evaluation,
    evaluate_coverage_record,
)
from booley.flows.sim.coverage_record import (
    NO_DECLARED_INPUTS_FINGERPRINT,
    CoverageCapability,
    CoverageCollector,
    CoveragePoint,
    CoveragePointIdentity,
    CoverageRecord,
    CoverageRollup,
    CoverageRun,
    CoverageTarget,
    DurableTargetIdentity,
)
from booley.flows.sim.coverage_waiver_entries import WaiverEntry, source_lines_sha256
from tests.flows.sim.coverage_record_test_support import decode_document

_TARGET = DurableTargetIdentity("acme:demo:counter:1.0#sim_counter")


def _point(point_id: str, hits: int, *, metric: str = "line") -> CoveragePoint:
    return CoveragePoint(
        id=point_id,
        identity=CoveragePointIdentity(
            metric=metric,
            location=MappingProxyType({"source": "rtl/counter.sv"}),
            hierarchy="TOP.counter",
            subject=MappingProxyType({"basic_block": int(point_id[-1])}),
            collector=MappingProxyType({"record_type": "v_line", "native_key": point_id}),
        ),
        hits_by_run=MappingProxyType({"run:smoke": hits}) if hits else MappingProxyType({}),
        disposition=MappingProxyType({"kind": "eligible"}),
    )


_RTL = b"module counter;\n  logic a;\nendmodule\n"


def _coverage_record(*, simulation_verdict: str = "pass") -> CoverageRecord:
    points = (_point("point-0", 1), _point("point-1", 0))
    return CoverageRecord(
        coverage_record_id="campaign:sim_counter:12",
        invocation=MappingProxyType({"id": 12}),
        target=CoverageTarget(identity=str(_TARGET), selector="sim_counter"),
        collector=CoverageCollector(
            kind="verilator",
            version=MappingProxyType({"tag": "v5.046", "commit": "abc"}),
            native_format=MappingProxyType(
                {"name": "verilator-coverage", "compatibility": "compatible"}
            ),
            capabilities=(
                CoverageCapability(
                    record_class="line",
                    status="reported",
                    attributes=MappingProxyType(
                        {"collection": "supported", "scoring": "scored_v1"}
                    ),
                ),
            ),
        ),
        build=MappingProxyType({}),
        coverage_window=MappingProxyType({}),
        fingerprints=MappingProxyType({}),
        source_closure=MappingProxyType(
            {
                "rtl": (
                    MappingProxyType({"path": "rtl/counter.sv", "sha256": content_digest(_RTL)}),
                )
            }
        ),
        declared_tests=("smoke",),
        selected_tests=("smoke",),
        runs=(
            CoverageRun(
                id="run:smoke",
                test="smoke",
                simulation_verdict=simulation_verdict,
                collection="included",
                raw_artifact="artifact:smoke",
                attributes=MappingProxyType({}),
                test_run="smoke",
                fingerprint=NO_DECLARED_INPUTS_FINGERPRINT,
                variant=None,
                seed=None,
            ),
        ),
        artifacts=(),
        normalization=MappingProxyType({"status": "complete"}),
        points=points,
        rollups=(
            CoverageRollup(
                metric="line",
                semantics="line semantics",
                total_points=2,
                eligible_points=2,
                covered_points=1,
                waived_points=0,
                percent=50.0,
            ),
        ),
        collection=MappingProxyType({"status": "complete"}),
        findings=(),
        evaluation=MappingProxyType({"status": "not_requested"}),
    )


def _criterion(minimum: Fraction = Fraction(50)) -> CoverageCriterion:
    return CoverageCriterion(
        target=_TARGET,
        thresholds=(CoverageThreshold(metric="line", minimum_percent=minimum),),
        tests=None,
    )


def _empty_waivers() -> WaiverSet:
    return WaiverSet(
        configuration=MappingProxyType({"status": "disabled"}),
        digest="sha256:empty",
        sources=MappingProxyType({"rtl/counter.sv": _RTL}),
    )


def _two_metric_coverage_record() -> CoverageRecord:
    coverage_record = _coverage_record()
    branch_points = (
        _point("branch-0", 1, metric="branch"),
        _point("branch-1", 0, metric="branch"),
    )
    branch_capability = CoverageCapability(
        record_class="branch",
        status="reported",
        attributes=MappingProxyType({"collection": "supported", "scoring": "scored_v1"}),
    )
    branch_rollup = CoverageRollup(
        metric="branch",
        semantics="branch semantics",
        total_points=2,
        eligible_points=2,
        covered_points=1,
        waived_points=0,
        percent=50.0,
    )
    return replace(
        coverage_record,
        collector=replace(
            coverage_record.collector,
            capabilities=(*coverage_record.collector.capabilities, branch_capability),
        ),
        points=(*coverage_record.points, *branch_points),
        rollups=(*coverage_record.rollups, branch_rollup),
    )


def test_exact_threshold_pass_preserves_failed_simulation_truth() -> None:
    evaluated = evaluate_coverage_record(
        _coverage_record(simulation_verdict="fail"), _criterion(), _empty_waivers()
    )

    assert evaluated.evaluation["status"] == "pass"
    assert evaluated.evaluation["metrics"] == (
        MappingProxyType(
            {
                "metric": "line",
                "total_points": 2,
                "eligible_points": 2,
                "covered_points": 1,
                "waived_points": 0,
                "actual_numerator": 100,
                "actual_denominator": 2,
                "actual_percent": 50.0,
                "minimum_percent": 50,
                "verdict": "pass",
            }
        ),
    )
    assert evaluated.runs[0].simulation_verdict == "fail"


def test_threshold_miss_uses_exact_rational_not_display_percentage() -> None:
    evaluated = evaluate_coverage_record(
        _coverage_record(), _criterion(Fraction(500001, 10000)), _empty_waivers()
    )

    assert evaluated.evaluation["status"] == "fail"
    assert evaluated.evaluation["metrics"][0]["actual_percent"] == 50.0
    assert evaluated.evaluation["metrics"][0]["minimum_percent"] == 50.0001
    assert evaluated.evaluation["metrics"][0]["verdict"] == "fail"


@pytest.mark.parametrize(
    ("minimum", "message"),
    [
        (Fraction(200, 3), "does not round-trip"),
        (Fraction(0), r"finite numbers in \(0, 100\]"),
        (Fraction(101), r"finite numbers in \(0, 100\]"),
        (Fraction(-5), r"finite numbers in \(0, 100\]"),
    ],
)
def test_invalid_threshold_is_rejected_at_criterion_construction(
    minimum: Fraction, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _criterion(minimum)


@pytest.mark.parametrize(
    "metrics", [(), ("line", "line"), ("line", "mutation")], ids=["empty", "duplicate", "unknown"]
)
def test_criterion_without_unique_v1_metrics_is_rejected_at_construction(
    metrics: tuple[str, ...],
) -> None:
    thresholds = tuple(CoverageThreshold(metric, Fraction(50)) for metric in metrics)
    with pytest.raises(ValueError, match="unique V1 metrics"):
        CoverageCriterion(_TARGET, thresholds, None)


@pytest.mark.parametrize("minimum", [Fraction(100), Fraction(3333, 100), Fraction(875, 10)])
def test_criterion_round_trips_through_the_persisted_strict_evaluation(minimum: Fraction) -> None:
    criterion = _criterion(minimum)
    evaluated = evaluate_coverage_record(_coverage_record(), criterion, _empty_waivers())

    assert criterion_from_evaluation(evaluated) == criterion


def test_rebuild_rejects_a_malformed_stored_threshold() -> None:
    evaluated = evaluate_coverage_record(_coverage_record(), _criterion(), _empty_waivers())
    stored = {**evaluated.evaluation, "thresholds": {"line": 150}}
    corrupt = replace(evaluated, evaluation=MappingProxyType(stored))

    with pytest.raises(StoredEvaluationError, match=r"threshold is malformed.*finite numbers"):
        criterion_from_evaluation(corrupt)


def test_criterion_cannot_be_rebuilt_from_an_unscored_evaluation() -> None:
    unscored = replace(_coverage_record(), evaluation=MappingProxyType({"status": "blocked"}))

    with pytest.raises(StoredEvaluationError, match="no scored"):
        criterion_from_evaluation(unscored)


def test_scorer_never_passes_an_empty_threshold_set() -> None:
    from booley.flows.sim.coverage_policy import score_thresholds

    assert score_thresholds(_coverage_record().rollups, ()).status == "fail"


def _waiver_entry(point_id: str, *, target: DurableTargetIdentity = _TARGET) -> WaiverEntry:
    digest = source_lines_sha256(_RTL, 1, 1)
    assert digest is not None
    return WaiverEntry(
        point_id=point_id,
        target=str(target),
        reason="excluded",
        justification="Reserved.",
        source_lines_sha256=digest,
        waiver_file="rtl/counter.sv.toml",
        waiver_fingerprint=f"sha256:{point_id}",
        source="rtl/counter.sv",
        start_line=1,
        end_line=1,
    )


def _reported_only(record: CoverageRecord) -> CoverageRecord:
    capability = replace(
        record.collector.capabilities[0],
        attributes=MappingProxyType({"collection": "supported", "scoring": "reported_only"}),
    )
    return replace(record, collector=replace(record.collector, capabilities=(capability,)))


def _incomplete(record: CoverageRecord) -> CoverageRecord:
    return replace(record, collection=MappingProxyType({"status": "incomplete"}), rollups=())


def _incompatible(record: CoverageRecord) -> CoverageRecord:
    return replace(record, normalization=MappingProxyType({"status": "incompatible"}))


def _other_target(criterion: CoverageCriterion) -> CoverageCriterion:
    return replace(criterion, target=DurableTargetIdentity("acme:demo:other:1.0#sim_other"))


@pytest.mark.parametrize(
    ("change_record", "change_criterion", "expected_codes"),
    [
        (None, _other_target, ["COV_EVAL_TARGET_MISMATCH"]),
        (None, lambda c: replace(c, tests=("reset",)), ["COV_EVAL_SUITE_MISMATCH"]),
        (_incomplete, None, ["COV_EVAL_COLLECTION_INCOMPLETE"]),
        (_incompatible, None, ["COV_EVAL_NORMALIZATION_INCOMPATIBLE"]),
        (_reported_only, None, ["COV_EVAL_METRIC_UNAVAILABLE"]),
        (
            lambda r: _reported_only(_incompatible(_incomplete(r))),
            None,
            [
                "COV_EVAL_COLLECTION_INCOMPLETE",
                "COV_EVAL_NORMALIZATION_INCOMPATIBLE",
                "COV_EVAL_METRIC_UNAVAILABLE",
            ],
        ),
    ],
    ids=["target", "suite", "incomplete", "incompatible", "reported-only", "aggregated-order"],
)
def test_blocked_evaluations_report_stable_diagnostics(
    change_record, change_criterion, expected_codes: list[str]
) -> None:
    coverage_record = change_record(_coverage_record()) if change_record else _coverage_record()
    criterion = change_criterion(_criterion()) if change_criterion else _criterion()

    evaluated = evaluate_coverage_record(coverage_record, criterion, _empty_waivers())

    assert evaluated.evaluation["status"] == "blocked"
    assert [item["code"] for item in evaluated.evaluation["diagnostics"]] == expected_codes
    assert evaluated.evaluation["metrics"] == ()
    if expected_codes == ["COV_EVAL_SUITE_MISMATCH"]:
        assert evaluated.evaluation["suite"]["status"] == "mismatch"


def test_waiving_every_point_blocks_zero_eligible_denominator() -> None:
    waivers = replace(
        _empty_waivers(), entries=tuple(_waiver_entry(point) for point in ("point-0", "point-1"))
    )

    evaluated = evaluate_coverage_record(_coverage_record(), _criterion(), waivers)

    assert evaluated.evaluation["status"] == "blocked"
    assert [point.disposition["kind"] for point in evaluated.points] == ["waived", "waived"]
    assert evaluated.points[0].disposition == {
        "kind": "waived",
        "reason": "excluded",
        "waiver_file": "rtl/counter.sv.toml",
        "waiver_fingerprint": "sha256:point-0",
        "provenance": {
            "waiver_file": "rtl/counter.sv.toml",
            "point_id": "point-0",
            "target": str(_TARGET),
            "reason": "excluded",
            "justification": "Reserved.",
        },
    }
    assert evaluated.rollups[0].eligible_points == 0
    assert evaluated.rollups[0].waived_points == 2
    assert evaluated.rollups[0].percent is None
    assert [item["code"] for item in evaluated.evaluation["diagnostics"]] == [
        "COV_EVAL_EMPTY_DENOMINATOR"
    ]


def test_ungated_coverage_record_is_not_requested_and_preserves_observations() -> None:
    coverage_record = _coverage_record(simulation_verdict="fail")

    evaluated = evaluate_coverage_record(coverage_record, None, _empty_waivers())

    assert evaluated.evaluation == {
        "status": "not_requested",
        "criterion_fingerprint": None,
        "suite": {"status": "not_evaluated"},
        "thresholds": {},
        "metrics": (),
        "diagnostics": (),
    }
    assert evaluated.points == coverage_record.points
    assert evaluated.runs[0].simulation_verdict == "fail"


def test_ungated_coverage_record_applies_matched_waivers() -> None:
    waivers = replace(_empty_waivers(), entries=(_waiver_entry("point-1"),))

    evaluated = evaluate_coverage_record(_coverage_record(), None, waivers)

    assert evaluated.evaluation["status"] == "not_requested"
    assert evaluated.evaluation["diagnostics"] == ()
    assert [point.disposition["kind"] for point in evaluated.points] == ["eligible", "waived"]
    assert evaluated.points[1].disposition == {
        "kind": "waived",
        "reason": "excluded",
        "waiver_file": "rtl/counter.sv.toml",
        "waiver_fingerprint": "sha256:point-1",
        "provenance": {
            "waiver_file": "rtl/counter.sv.toml",
            "point_id": "point-1",
            "target": str(_TARGET),
            "reason": "excluded",
            "justification": "Reserved.",
        },
    }
    assert evaluated.rollups[0].eligible_points == 1
    assert evaluated.rollups[0].waived_points == 1


def test_ungated_partial_normalization_leaves_waivers_unmatched() -> None:
    """The matcher skips waivers on partial point sets; ungated runs inherit that."""
    coverage_record = replace(
        _coverage_record(), normalization=MappingProxyType({"status": "partial"})
    )
    waivers = replace(_empty_waivers(), entries=(_waiver_entry("point-1"),))

    evaluated = evaluate_coverage_record(coverage_record, None, waivers)

    assert evaluated.evaluation["status"] == "not_requested"
    assert evaluated.evaluation["diagnostics"] == ()
    assert all(point.disposition["kind"] == "eligible" for point in evaluated.points)


def test_blocked_gated_coverage_record_still_resolves_approved_dispositions() -> None:
    coverage_record = replace(
        _coverage_record(), collection=MappingProxyType({"status": "incomplete"})
    )
    waivers = replace(_empty_waivers(), entries=(_waiver_entry("point-1"),))

    evaluated = evaluate_coverage_record(coverage_record, _criterion(), waivers)

    assert evaluated.evaluation["status"] == "blocked"
    assert evaluated.points[1].disposition["kind"] == "waived"
    assert evaluated.rollups[0].eligible_points == 1
    assert evaluated.rollups[0].waived_points == 1


@pytest.mark.parametrize(
    ("collection_status", "expected_status"), [("complete", "pass"), ("incomplete", "blocked")]
)
def test_gated_evaluation_records_approved_waiver_set_digest(
    collection_status: str, expected_status: str
) -> None:
    coverage_record = replace(
        _coverage_record(), collection=MappingProxyType({"status": collection_status})
    )
    waivers = replace(_empty_waivers(), digest="sha256:reviewed-waivers")

    evaluated = evaluate_coverage_record(coverage_record, _criterion(), waivers)

    assert evaluated.evaluation["status"] == expected_status
    assert evaluated.evaluation["approved_waiver_set_digest"] == waivers.digest


def test_metrics_use_fixed_order_and_logical_and() -> None:
    criterion = CoverageCriterion(
        target=_TARGET,
        thresholds=(
            CoverageThreshold(metric="branch", minimum_percent=Fraction(60)),
            CoverageThreshold(metric="line", minimum_percent=Fraction(50)),
        ),
        tests=None,
    )

    evaluated = evaluate_coverage_record(
        _two_metric_coverage_record(), criterion, _empty_waivers()
    )

    assert evaluated.evaluation["status"] == "fail"
    assert [item["metric"] for item in evaluated.evaluation["metrics"]] == ["line", "branch"]
    assert [item["verdict"] for item in evaluated.evaluation["metrics"]] == ["pass", "fail"]


def test_fingerprint_ignores_metric_authoring_order_and_numeric_spelling() -> None:
    first = CoverageCriterion(
        target=_TARGET,
        thresholds=(
            CoverageThreshold(metric="line", minimum_percent=Fraction(50)),
            CoverageThreshold(metric="branch", minimum_percent=Fraction("60.0")),
        ),
        tests=("smoke",),
    )
    second = CoverageCriterion(
        target=_TARGET,
        thresholds=(
            CoverageThreshold(metric="branch", minimum_percent=Fraction(60)),
            CoverageThreshold(metric="line", minimum_percent=Fraction("50.00")),
        ),
        tests=("smoke",),
    )

    first_result = evaluate_coverage_record(_two_metric_coverage_record(), first, _empty_waivers())
    second_result = evaluate_coverage_record(
        _two_metric_coverage_record(), second, _empty_waivers()
    )

    assert (
        first_result.evaluation["criterion_fingerprint"]
        == second_result.evaluation["criterion_fingerprint"]
    )


def test_fingerprint_is_independent_of_coverage_record_storage_version(tmp_path) -> None:
    from booley.flows.sim.coverage_sqlite import (
        open_coverage_sqlite_query,
        publish_coverage_record,
    )
    from tests.flows.sim.test_coverage_record import _valid_document

    document = _valid_document()
    document["collector"]["capabilities"][0].update(collection="supported", scoring="scored_v1")
    coverage_record = decode_document(document, _TARGET)
    evaluated = evaluate_coverage_record(coverage_record, _criterion(), _empty_waivers())
    paths = publish_coverage_record(tmp_path, evaluated)
    with open_coverage_sqlite_query(paths.coverage_record, _TARGET) as query:
        assert (
            query.metadata.evaluation["criterion_fingerprint"]
            == evaluated.evaluation["criterion_fingerprint"]
        )
