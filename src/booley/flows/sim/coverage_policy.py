"""Pure deterministic policy evaluation for Coverage Records."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Any, Protocol, TypeAlias, cast

from booley.flows.sim.coverage_json import (
    CRITERION_FINGERPRINT_JSON,
    FrozenJson,
    content_digest,
    coverage_mapping_document,
    freeze_coverage_mapping,
)
from booley.flows.sim.coverage_record import (
    EVALUATION_MISMATCH,
    CoverageRecord,
    CoverageRecordValidationError,
    CoverageRollup,
    DurableTargetIdentity,
    apply_point_dispositions,
)
from booley.flows.sim.coverage_waivers import ApprovedWaiver, ApprovedWaiverMatch, WaiverSet


class _CoverageMetricsInput(Protocol):
    @property
    def evaluation(self) -> Mapping[str, FrozenJson]: ...
    @property
    def rollups(self) -> tuple[CoverageRollup, ...]: ...


__all__ = [
    "ApprovedWaiver",
    "CoverageCriterion",
    "CoverageThreshold",
    "EvaluatedCoverageRecord",
    "StoredEvaluationError",
    "ThresholdScore",
    "WaiverSet",
    "coverage_metrics",
    "coverage_threshold",
    "criterion_from_evaluation",
    "evaluate_coverage_record",
    "evaluation_json",
    "rescore_stored_evaluation",
    "score_thresholds",
    "strict_reevaluation",
]

_CRITERION_SCHEMA = "booley.coverage-criterion/v1"
_COVERAGE_SEMANTICS = "booley.coverage-semantics/v1"
_METRIC_ORDER = ("line", "branch", "expression", "toggle", "cover_property")


@dataclass(frozen=True)
class CoverageThreshold:
    """One exact inclusive minimum for a scored V1 metric."""

    metric: str
    minimum_percent: Fraction


@dataclass(frozen=True)
class CoverageCriterion:
    """One expanded Target-bound coverage policy."""

    target: DurableTargetIdentity
    thresholds: tuple[CoverageThreshold, ...]
    tests: tuple[str, ...] | None

    def __post_init__(self) -> None:
        """Reject a Criterion no evaluation could score or persist exactly."""
        metrics = [item.metric for item in self.thresholds]
        if not metrics or len(set(metrics)) != len(metrics) or set(metrics) - set(_METRIC_ORDER):
            raise ValueError("Coverage Criterion must name unique V1 metrics")
        for item in self.thresholds:
            value = item.minimum_percent
            if isinstance(value, bool) or not 0 < value <= 100:
                raise ValueError("Coverage thresholds must be finite numbers in (0, 100]")
            if coverage_threshold(item.metric, threshold_number(value)).minimum_percent != value:
                raise ValueError(
                    f"Coverage threshold for {item.metric} does not round-trip "
                    f"through its persisted number: {value}"
                )


EvaluatedCoverageRecord: TypeAlias = CoverageRecord


def threshold_number(value: Fraction) -> int | float:
    return value.numerator if value.denominator == 1 else float(value)


def coverage_threshold(metric: str, stored: int | float) -> CoverageThreshold:
    """Recover a threshold from its persisted number: the one recovery rule."""
    return CoverageThreshold(metric, Fraction(str(stored)))


class StoredEvaluationError(ValueError):
    """A stored coverage evaluation cannot rebuild the Coverage Criterion it was scored with."""


def criterion_from_evaluation(coverage_record: CoverageRecord) -> CoverageCriterion:
    """Rebuild the Coverage Criterion a scored strict evaluation was computed with.

    Thresholds persist as exact ints or shortest-repr floats of authored decimal
    minima, so ``coverage_threshold`` restores the authored value. Criterion
    construction rejects a stored value that is out of range or malformed.
    """
    evaluation = coverage_record.evaluation
    if evaluation["status"] not in {"pass", "fail"}:
        raise StoredEvaluationError("Coverage Record has no scored strict coverage evaluation")
    thresholds = cast(Mapping[str, int | float], evaluation["thresholds"])
    suite = cast(Mapping[str, tuple[str, ...]], evaluation["suite"])
    stored = [(str(metric), minimum) for metric, minimum in thresholds.items()]
    required = tuple(str(item) for item in suite["required"])
    tests = None if sorted(required) == sorted(coverage_record.declared_tests) else required
    try:
        rebuilt = tuple(coverage_threshold(metric, minimum) for metric, minimum in stored)
        return CoverageCriterion(
            DurableTargetIdentity(coverage_record.target.identity), rebuilt, tests
        )
    except ValueError as exc:
        raise StoredEvaluationError(f"Coverage Record threshold is malformed: {exc}") from exc


def _criterion_fingerprint(
    criterion: CoverageCriterion, required_tests: tuple[str, ...], waivers: WaiverSet
) -> str:
    thresholds = {
        item.metric: {
            "numerator": item.minimum_percent.numerator,
            "denominator": item.minimum_percent.denominator,
        }
        for item in sorted(criterion.thresholds, key=lambda item: _METRIC_ORDER.index(item.metric))
    }
    payload = {
        "$schema": _CRITERION_SCHEMA,
        "coverage_semantics": _COVERAGE_SEMANTICS,
        "target": str(criterion.target),
        "metrics": thresholds,
        "tests": sorted(required_tests),
        "waiver_configuration": waivers.configuration,
        "approved_waiver_set_digest": waivers.digest,
    }
    return content_digest(CRITERION_FINGERPRINT_JSON.encode(payload))


def _metric_result(rollup: CoverageRollup, threshold: CoverageThreshold) -> dict[str, object]:
    actual = Fraction(rollup.covered_points * 100, rollup.eligible_points)
    return {
        "metric": threshold.metric,
        "total_points": rollup.total_points,
        "eligible_points": rollup.eligible_points,
        "covered_points": rollup.covered_points,
        "waived_points": rollup.waived_points,
        "actual_numerator": rollup.covered_points * 100,
        "actual_denominator": rollup.eligible_points,
        "actual_percent": rollup.percent,
        "minimum_percent": threshold_number(threshold.minimum_percent),
        "verdict": "pass" if actual >= threshold.minimum_percent else "fail",
    }


@dataclass(frozen=True)
class ThresholdScore:
    """Per-metric rows of one scoring, the metrics it could not score, and the verdict."""

    metrics: tuple[dict[str, object], ...]
    empty: tuple[str, ...]
    status: str


def score_thresholds(
    rollups: tuple[CoverageRollup, ...], thresholds: tuple[CoverageThreshold, ...]
) -> ThresholdScore:
    """Score *thresholds* against *rollups*: the one exact scorer.

    Each threshold whose rollup has eligible points gets a row in metric order;
    the others are listed in ``empty``. ``status`` is ``pass`` only with at least
    one row, no ``empty`` metric and every row passing. It is meaningful only for
    a non-empty threshold set (Criterion construction guarantees one) with no
    ``empty`` metrics, which callers block on. The rounded percent never decides.
    """
    by_metric = {rollup.metric: rollup for rollup in rollups}
    rows: list[dict[str, object]] = []
    empty: list[str] = []
    for threshold in sorted(thresholds, key=lambda item: _METRIC_ORDER.index(item.metric)):
        rollup = by_metric.get(threshold.metric)
        if rollup is None or rollup.eligible_points == 0:
            empty.append(threshold.metric)
        else:
            rows.append(_metric_result(rollup, threshold))
    passed = bool(rows) and not empty and all(row["verdict"] == "pass" for row in rows)
    return ThresholdScore(tuple(rows), tuple(empty), "pass" if passed else "fail")


def coverage_metrics(coverage_record: _CoverageMetricsInput) -> dict[str, dict[str, object]]:
    """Report per-metric threshold results for the Job report.

    Independent of the aggregate Criterion verdict, so blocked evaluations keep
    ``met``. Reads only the score's rows: a thresholded metric with no row has an
    empty denominator and cannot meet its floor.
    """
    # The Coverage Record validator admits only an object of finite numbers here.
    stored = cast(Mapping[str, int | float], coverage_record.evaluation["thresholds"])
    thresholds = tuple(
        coverage_threshold(rollup.metric, stored[rollup.metric])
        for rollup in coverage_record.rollups
        if stored.get(rollup.metric) is not None
    )
    rows = score_thresholds(coverage_record.rollups, thresholds).metrics
    passed = {row["metric"] for row in rows if row["verdict"] == "pass"}
    return {
        rollup.metric: {
            "percent": rollup.percent,
            "threshold": stored.get(rollup.metric),
            "met": None if stored.get(rollup.metric) is None else rollup.metric in passed,
        }
        for rollup in coverage_record.rollups
    }


def _diagnostic(code: str, pointer: str, message: str) -> dict[str, str]:
    return {"code": code, "pointer": pointer, "message": message}


def _metric_available(coverage_record: CoverageRecord, metric: str) -> bool:
    return any(
        capability.record_class == metric
        and capability.status == "reported"
        and capability.attributes.get("collection") == "supported"
        and capability.attributes.get("scoring") == "scored_v1"
        for capability in coverage_record.collector.capabilities
    )


def _blocked_coverage_record(
    coverage_record: CoverageRecord,
    criterion: CoverageCriterion,
    waivers: WaiverSet,
    required_tests: tuple[str, ...],
    diagnostics: list[dict[str, str]],
) -> EvaluatedCoverageRecord:
    ordered = sorted(criterion.thresholds, key=lambda item: _METRIC_ORDER.index(item.metric))
    evaluation = {
        "status": "blocked",
        "criterion_fingerprint": _criterion_fingerprint(criterion, required_tests, waivers),
        "approved_waiver_set_digest": waivers.digest,
        "suite": {
            "status": "mismatch"
            if sorted(required_tests) != sorted(coverage_record.selected_tests)
            else "match",
            "required": sorted(required_tests),
            "selected": sorted(coverage_record.selected_tests),
        },
        "thresholds": {item.metric: threshold_number(item.minimum_percent) for item in ordered},
        "metrics": [],
        "diagnostics": diagnostics,
    }
    return replace(coverage_record, evaluation=freeze_coverage_mapping(evaluation))


def _target_suite_diagnostics(
    coverage_record: CoverageRecord, criterion: CoverageCriterion, required_tests: tuple[str, ...]
) -> list[dict[str, str]]:
    diagnostics: list[dict[str, str]] = []
    if str(criterion.target) != coverage_record.target.identity:
        diagnostics.append(
            _diagnostic(
                "COV_EVAL_TARGET_MISMATCH",
                "/target/identity",
                "Coverage Record and Coverage Criterion belong to different Targets.",
            )
        )
    if sorted(required_tests) != sorted(coverage_record.selected_tests):
        diagnostics.append(
            _diagnostic(
                "COV_EVAL_SUITE_MISMATCH",
                "/tests/selected",
                "Coverage Record selection does not match the Coverage Criterion suite.",
            )
        )
    return diagnostics


def _evidence_diagnostics(
    coverage_record: CoverageRecord, criterion: CoverageCriterion, required_tests: tuple[str, ...]
) -> list[dict[str, str]]:
    diagnostics = _target_suite_diagnostics(coverage_record, criterion, required_tests)
    if coverage_record.collection.get("status") != "complete":
        diagnostics.append(
            _diagnostic(
                "COV_EVAL_COLLECTION_INCOMPLETE",
                "/collection/status",
                "Coverage collection is not complete.",
            )
        )
    if coverage_record.normalization.get("status") == "incompatible":
        diagnostics.append(
            _diagnostic(
                "COV_EVAL_NORMALIZATION_INCOMPATIBLE",
                "/normalization/status",
                "Coverage normalization is incompatible.",
            )
        )
    unavailable = [
        item.metric
        for item in criterion.thresholds
        if not _metric_available(coverage_record, item.metric)
    ]
    diagnostics.extend(
        _diagnostic(
            "COV_EVAL_METRIC_UNAVAILABLE",
            "/collector/capabilities",
            f"Configured metric is unavailable for V1 scoring: {metric}.",
        )
        for metric in sorted(unavailable, key=_METRIC_ORDER.index)
    )
    return diagnostics


def _ungated_coverage_record(coverage_record: CoverageRecord) -> EvaluatedCoverageRecord:
    """Report a Coverage Record with no Criterion.

    Waivers have already been applied by the caller: they need no Criterion,
    only thresholds do.
    """
    evaluation = {
        "status": "not_requested",
        "criterion_fingerprint": None,
        "suite": {"status": "not_evaluated"},
        "thresholds": {},
        "metrics": [],
        "diagnostics": [],
    }
    return replace(coverage_record, evaluation=freeze_coverage_mapping(evaluation))


def _scored_coverage_record(
    coverage_record: CoverageRecord,
    criterion: CoverageCriterion,
    approved_waivers: WaiverSet,
    required_tests: tuple[str, ...],
    score: ThresholdScore,
) -> EvaluatedCoverageRecord:
    ordered = sorted(criterion.thresholds, key=lambda item: _METRIC_ORDER.index(item.metric))
    evaluation = {
        "status": score.status,
        "criterion_fingerprint": _criterion_fingerprint(
            criterion, required_tests, approved_waivers
        ),
        "approved_waiver_set_digest": approved_waivers.digest,
        "suite": {
            "status": "match",
            "required": sorted(required_tests),
            "selected": sorted(coverage_record.selected_tests),
        },
        "thresholds": {item.metric: threshold_number(item.minimum_percent) for item in ordered},
        "metrics": list(score.metrics),
        "diagnostics": [],
    }
    return replace(coverage_record, evaluation=freeze_coverage_mapping(evaluation))


def _waived_dispositions(waiver_match: ApprovedWaiverMatch) -> dict[str, dict[str, object]]:
    """Waived disposition per matched Coverage Point id, with its waiver provenance."""
    return {
        waiver.point_id: {
            "kind": "waived",
            "reason": waiver.reason,
            "waiver_file": waiver.waiver_file,
            "waiver_fingerprint": waiver.waiver_fingerprint,
            "provenance": waiver.provenance,
        }
        for waiver in waiver_match.waivers
    }


def evaluate_coverage_record(
    coverage_record: CoverageRecord,
    criterion: CoverageCriterion | None,
    approved_waivers: WaiverSet,
) -> EvaluatedCoverageRecord:
    """Return a new immutable Coverage Record with deterministic policy evidence."""
    waiver_match = approved_waivers.match(coverage_record)
    coverage_record = apply_point_dispositions(coverage_record, _waived_dispositions(waiver_match))
    coverage_record = replace(
        coverage_record, findings=(*coverage_record.findings, *waiver_match.warnings)
    )
    if criterion is None:
        return _ungated_coverage_record(coverage_record)
    required_tests = coverage_record.declared_tests if criterion.tests is None else criterion.tests
    diagnostics = _evidence_diagnostics(coverage_record, criterion, required_tests)
    score = score_thresholds(coverage_record.rollups, criterion.thresholds)
    if (
        coverage_record.collection.get("status") == "complete"
        and coverage_record.normalization.get("status") != "incompatible"
    ):
        diagnostics.extend(
            _diagnostic(
                "COV_EVAL_EMPTY_DENOMINATOR",
                "/rollups",
                f"Configured metric has no eligible points: {metric}.",
            )
            for metric in score.empty
        )
    if diagnostics:
        return _blocked_coverage_record(
            coverage_record, criterion, approved_waivers, required_tests, diagnostics
        )
    return _scored_coverage_record(
        coverage_record, criterion, approved_waivers, required_tests, score
    )


def _without_approved_waivers(coverage_record: CoverageRecord) -> CoverageRecord:
    """The Coverage Record before any Approved Waiver was applied to its points."""
    return apply_point_dispositions(
        coverage_record,
        {
            point.id: {"kind": "eligible"}
            for point in coverage_record.points
            if point.disposition.get("kind") == "waived" and "waiver_file" in point.disposition
        },
    )


def rescore_stored_evaluation(coverage_record: CoverageRecord) -> CoverageRecord:
    """Re-score a stored pass/fail evaluation against the record's derived rollups."""
    if coverage_record.evaluation["status"] not in {"pass", "fail"}:
        return coverage_record
    try:
        criterion = criterion_from_evaluation(coverage_record)
    except StoredEvaluationError as exc:
        raise CoverageRecordValidationError((EVALUATION_MISMATCH,)) from exc
    score = score_thresholds(coverage_record.rollups, criterion.thresholds)
    if score.empty:
        raise CoverageRecordValidationError((EVALUATION_MISMATCH,))
    evaluation = {
        **coverage_record.evaluation,
        "status": score.status,
        "metrics": list(score.metrics),
    }
    return replace(coverage_record, evaluation=freeze_coverage_mapping(evaluation))


def strict_reevaluation(
    coverage_record: CoverageRecord, waivers: WaiverSet, *, criterion: CoverageCriterion
) -> EvaluatedCoverageRecord:
    """Evaluate a persisted Coverage Record strictly against a new Waiver Set."""
    return evaluate_coverage_record(_without_approved_waivers(coverage_record), criterion, waivers)


def evaluation_json(coverage_record: EvaluatedCoverageRecord) -> Mapping[str, Any]:
    """Plain JSON of an evaluation, as Criterion details store it."""
    return coverage_mapping_document(coverage_record.evaluation)
