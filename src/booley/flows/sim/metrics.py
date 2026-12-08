"""Typed metrics of the simulation and coverage Flows (issue #3497).

A Simulation Record outcome carries one observation per Test Run, and a coverage
run also a Coverage Record. :func:`simulation_flow_metrics` turns an outcome into
the typed values the ``sim`` and ``coverage`` declarations below name. Flow-neutral
types and the emission funnel live in :mod:`booley.flows.metric_declarations`.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from booley.core.boundary import as_dict
from booley.flows.eda_failures import first_tool_diagnostic
from booley.flows.metric_declarations import (
    COUNTED_ITEM_CHARS,
    COUNTED_ITEMS_CAP,
    Better,
    CostTier,
    FlowMetricValues,
    MetricDeclaration,
    MetricKind,
    MetricsUnavailable,
    MetricsUnavailableError,
    MetricValue,
    metric_values,
    metrics_from_document,
)
from booley.flows.sim.backends.cocotb_results import IMPORT_FAILURE_PREFIX
from booley.flows.sim.coverage_record import CoverageRecordValidationError
from booley.flows.sim.coverage_record_store import CoverageRecordStoreError
from booley.flows.sim.coverage_reference import (
    CoverageRecordReferenceError,
    open_coverage_record_reference_query,
)
from booley.flows.sim.coverage_reference_owner import authenticate_coverage_record_owner
from booley.flows.sim.custom_metrics import unobserved_reason
from booley.flows.sim.record.codec import UnsupportedSimulationRecordFormatError
from booley.flows.sim.record.coordinator import SimulationRecordOutcome
from booley.flows.sim.record.model import ExecutionObservation
from booley.flows.sim.record.outcome_view import OutcomeObservation, SimulationRecordOutcomeView

# Coverage Record metric key (``coverage_policy``) -> declared metric name.
COVERAGE_METRIC_NAMES = {
    "line": "line_coverage",
    "branch": "branch_coverage",
    "expression": "expression_coverage",
    "toggle": "toggle_coverage",
    "cover_property": "cover_property_coverage",
}


def _declarations(tier: CostTier, *, coverage: bool) -> tuple[MetricDeclaration, ...]:
    """The simulation metrics at *tier*; a coverage run adds the five coverage percentages.

    The shared names are written once so a coverage run cannot drift from a plain
    one. A coverage run observes Cycle Counts too, but the ``coverage`` table does not
    declare them; the ``sim`` table reads them through :func:`sim_table_metrics`.
    """
    shared = (
        MetricDeclaration(
            "tests_failed", "tests", Better.LOWER, tier, MetricKind.PLAIN, minimum=0
        ),
        MetricDeclaration(
            "tests_total", "tests", Better.HIGHER, tier, MetricKind.PLAIN, minimum=0
        ),
    )
    if not coverage:
        return (
            *shared,
            MetricDeclaration(
                "cycle_count", "cycles", Better.LOWER, tier, MetricKind.PER_TEST, minimum=0
            ),
        )
    return (
        *shared,
        *(
            MetricDeclaration(
                name, "%", Better.HIGHER, tier, MetricKind.PLAIN, minimum=0, maximum=100
            )
            for name in COVERAGE_METRIC_NAMES.values()
        ),
    )


# A plain simulation costs less than an instrumented build plus the whole suite.
SIM_METRIC_DECLARATIONS = _declarations(CostTier.MEDIUM, coverage=False)
COVERAGE_METRIC_DECLARATIONS = _declarations(CostTier.HIGH, coverage=True)


def coverage_record_path(outcome: SimulationRecordOutcome) -> Path:
    """Return the public ``coverage.json`` beside the Target's Simulation Record directory."""
    return SimulationRecordOutcomeView(outcome).coverage_report_path


def _coverage_percents(outcome: SimulationRecordOutcome) -> dict[str, MetricValue]:
    """Coverage percentages by declared name; empty unless collection completed.

    Raises :class:`MetricsUnavailableError` when the collector itself failed (an unreadable
    or incompatible native database, a failed or disagreeing merge): the run measured no
    coverage. It also raises when the coverage evaluation is blocked, naming its first
    diagnostic: the run exits 2 and its rollups cannot be trusted. A design-caused abort
    with an unblocked evaluation returns ``{}``, so the test counts stay values.

    Computed from the point counts, not the stored two-decimal ``percent``, which would
    round 20,000 of 20,001 points up to ``100.0`` where the coverage floor compares the
    exact fraction.
    """
    try:
        with open_coverage_record_reference_query(coverage_record_path(outcome)) as resolved:
            authenticate_coverage_record_owner(resolved)
            coverage_record = resolved.query.metadata
    except (
        CoverageRecordReferenceError,
        CoverageRecordStoreError,
        CoverageRecordValidationError,
        UnsupportedSimulationRecordFormatError,
    ) as error:
        raise MetricsUnavailableError(f"the Coverage Record could not be read: {error}") from error
    collection = coverage_record.collection
    if collection["status"] != "complete":
        for diagnostic in cast("Iterable[Mapping[str, Any]]", collection["diagnostics"]):
            if diagnostic["code"] != "COV_SIMULATION_ABORTED":
                raise MetricsUnavailableError(
                    f"the coverage collection did not complete: {diagnostic['message']}"
                )
    evaluation = coverage_record.evaluation
    if evaluation["status"] == "blocked":
        first = cast("Sequence[Mapping[str, Any]]", evaluation["diagnostics"])[0]
        raise MetricsUnavailableError(
            f"the coverage evaluation was blocked: {first['code']}: {first['message']}"
        )
    if collection["status"] != "complete":
        return {}
    return {
        COVERAGE_METRIC_NAMES[rollup.metric]: rollup.covered_points * 100 / rollup.eligible_points
        for rollup in coverage_record.rollups
        if rollup.metric in COVERAGE_METRIC_NAMES and rollup.eligible_points > 0
    }


def _observation_reason(row: OutcomeObservation, limit: int | None = 500) -> str:
    """The reason text of observation *row*'s ``detail``, cut to *limit* characters."""
    reason = row.reason or ""
    return reason if limit is None else reason[:limit]


def _failing_tests(grades: Sequence[tuple[OutcomeObservation, str]]) -> list[str]:
    """The non-passing Test Runs by name, each with one reason line (the Flow caps them).

    The line is the reason's first tool error line, else its first line: a build's
    output tail starts wherever the tail was cut.
    """
    failing = [(row.test_run, row) for row, grade in grades if grade != "pass"]
    failing.sort(key=lambda item: item[0])
    lines: list[str] = []
    for name, row in failing[:COUNTED_ITEMS_CAP]:
        text = _observation_reason(row, limit=None)
        first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
        reason = first_tool_diagnostic(text, default=first_line)[:COUNTED_ITEM_CHARS]
        lines.append(f"{name}: {reason}" if reason else name)
    return lines


def simulation_report_metric_values(
    detail: dict[str, Any],
) -> dict[str, FlowMetricValues | MetricsUnavailable]:
    """Each Target's values from a ``sim`` report's ``detail.records.<selector>.metrics``.

    A Target whose record carries no metrics entry is skipped.
    """
    return _record_entries(detail, "metrics")


def coverage_run_sim_metric_values(
    detail: dict[str, Any],
) -> dict[str, FlowMetricValues | MetricsUnavailable]:
    """Each Target's ``sim`` table values from a coverage run's ``sim_metrics`` entries."""
    return _record_entries(detail, "sim_metrics")


def _record_entries(
    detail: dict[str, Any], key: str
) -> dict[str, FlowMetricValues | MetricsUnavailable]:
    values: dict[str, FlowMetricValues | MetricsUnavailable] = {}
    for selector, record in (as_dict(detail.get("records")) or {}).items():
        entry = metrics_from_document((as_dict(record) or {}).get(key))
        if entry is not None:
            values[str(selector)] = entry
    return values


def _graded_test_runs(outcome: SimulationRecordOutcome) -> list[tuple[OutcomeObservation, str]]:
    """Each Test Run's observation and grade; raises when any Test Run has no verdict."""
    if not outcome.complete:
        raise MetricsUnavailableError("the Simulation Record did not finish every Test Run")
    view = SimulationRecordOutcomeView(outcome)
    grades = [(row, row.grade) for row in view.observations]
    errored = [row.test_run for row, grade in grades if grade == "error"]
    if errored:
        first = next(row for row, grade in grades if grade == "error")
        raise MetricsUnavailableError(
            "Test Runs ended in infrastructure error, with no verdict: "
            f"{', '.join(sorted(errored))} ({_observation_reason(first)})"
        )
    for row, grade in grades:
        reason = _observation_reason(row, limit=None)
        if grade == "inconclusive" and IMPORT_FAILURE_PREFIX in reason:
            raise MetricsUnavailableError(f"Test Run {row.test_run}: {reason}")
    return grades


def _test_counts(
    grades: Sequence[tuple[OutcomeObservation, str]],
) -> dict[str, MetricValue | None]:
    return {
        "tests_failed": sum(grade != "pass" for _, grade in grades),
        "tests_total": len(grades),
    }


def _with_failing_tests(
    values: FlowMetricValues, grades: Sequence[tuple[OutcomeObservation, str]]
) -> FlowMetricValues:
    failing = _failing_tests(grades)
    return dataclasses.replace(values, counted_items={"tests_failed": failing} if failing else {})


def _sim_table_values(
    grades: Sequence[tuple[OutcomeObservation, str]],
    custom_declarations: Sequence[MetricDeclaration] = (),
) -> FlowMetricValues:
    declarations = (*SIM_METRIC_DECLARATIONS, *custom_declarations)
    custom_names = tuple(d.name for d in custom_declarations if d.kind is MetricKind.PER_TEST)
    per_test: dict[str, dict[str, MetricValue | None]] = {"cycle_count": {}}
    reasons: dict[str, dict[str, str]] = {}
    for name in custom_names:
        per_test[name] = {}
    for row, grade in grades:
        if grade != "pass":
            continue
        if row.cycle_count is not None:
            per_test["cycle_count"][row.test_run] = row.cycle_count
        if custom_names:
            observed = row.custom_metrics
            for name in custom_names:
                obs = observed.get(name)
                if obs is None:
                    continue
                if obs.value is not None:
                    per_test[name][row.test_run] = obs.value
                elif why := unobserved_reason(obs.status):
                    reasons.setdefault(name, {})[row.test_run] = why
    values = metric_values(declarations, _test_counts(grades), per_test=per_test)
    return _with_failing_tests(dataclasses.replace(values, per_test_reasons=reasons), grades)


def sim_table_metrics(
    outcome: SimulationRecordOutcome, *, custom_declarations: Sequence[MetricDeclaration] = ()
) -> FlowMetricValues:
    """The ``sim`` table's values of a plain or coverage run, from its Test Run verdicts alone.

    The Coverage Record's collection status does not enter. Raises
    :class:`MetricsUnavailableError` as :func:`simulation_flow_metrics` does when a Test
    Run has no verdict, and for a coverage run whose instrumented build failed: its Test
    Runs never ran, and the plain build was never tried.
    """
    grades = _graded_test_runs(outcome)
    view = SimulationRecordOutcomeView(outcome)
    if view.coverage_reference is not None:
        for row, _grade in grades:
            if row.execution is ExecutionObservation.BLOCKED_BY_BUILD:
                raise MetricsUnavailableError(
                    "the coverage-instrumented build failed, so no Test Run ran: "
                    f"{_observation_reason(row)}"
                )
    return _sim_table_values(grades, custom_declarations=custom_declarations)


def simulation_flow_metrics(
    outcome: SimulationRecordOutcome, *, custom_declarations: Sequence[MetricDeclaration] = ()
) -> FlowMetricValues:
    """Return the typed metrics of one Target's simulation or coverage run.

    ``tests_failed`` counts every Test Run that did not pass (failed, timed out,
    crashed, not run or inconclusive).
    For a plain run, ``cycle_count`` and declared custom metrics are keyed by Test Run name
    and only for a Test Run that passed with an observed value. A coverage run adds the five
    coverage percentages, omitted when the coverage collection did not complete (a failing
    test is still a value). A collector failure or a blocked coverage evaluation raises
    instead. ``counted_items`` names the first failing Test Runs, each with one line of its
    reason.

    Raises :class:`MetricsUnavailableError` when the run produced no verdict for every
    Test Run: the Simulation Record did not finish, a Test Run ended in infrastructure error, or
    a cocotb test module could not be imported (the run measured nothing of that test).
    """
    grades = _graded_test_runs(outcome)
    view = SimulationRecordOutcomeView(outcome)
    if view.coverage_reference is None:
        return _sim_table_values(grades, custom_declarations=custom_declarations)
    plain = _test_counts(grades) | _coverage_percents(outcome)
    values = metric_values(COVERAGE_METRIC_DECLARATIONS, plain, per_test={})
    return _with_failing_tests(values, grades)
