"""Simulation Record result presentation: report lines, details, artifacts, cards and exit grading."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import cast

from booley.flows.metric_declarations import metrics_document
from booley.flows.sim.coverage_json import FrozenJson
from booley.flows.sim.coverage_point_query_contract import CoverageRecordMetadata
from booley.flows.sim.coverage_policy import coverage_metrics
from booley.flows.sim.coverage_record import CoverageRollup
from booley.flows.sim.coverage_transaction import CoverageTargetOutcome
from booley.flows.sim.coverage_waiver_entries import UNCONVERTED_CODE
from booley.flows.sim.coverage_waivers import WAIVER_DIRECTORY_ABSENT_CODE, WAIVER_ENTRY_STALE_CODE
from booley.flows.sim.record.test_run_files import TestRunFiles, simulation_record_test_run_files
from booley.flows.sim.record.test_run_report import ROW_LIMIT as TEST_RUN_ROW_LIMIT
from booley.flows.sim.record.test_run_report import (
    simulation_record_run_directory_lines,
    simulation_record_test_run_lines,
    simulation_record_test_run_rows,
)
from booley.flows.test_runs import DEFAULT_SEED
from booley.runtime.endpoint_execution import (
    EXIT_CANCELLED,
    EXIT_ERROR,
    EXIT_FAILURE,
    EXIT_SUCCESS,
    EndpointOutcome,
)

from .. import output_budget
from .coverage_reference import MAX_REFERENCE_BYTES, open_coverage_record_reference_query
from .coverage_source_gaps import source_gap_report_lines
from .coverage_sqlite import open_coverage_sqlite_query
from .custom_metrics import CustomSimMetric, custom_metric_declarations
from .metrics import sim_table_metrics, simulation_flow_metrics
from .pre_sim_presentation import pre_sim_lines, pre_sim_projection
from .record import (
    OutcomeObservation,
    SimulationRecordCancellationError,
    SimulationRecordOutcome,
    SimulationRecordOutcomeView,
)
from .record.artifact_reference import report_artifact_reference
from .record.checkpoint import CHECKPOINT_MAX_BYTES
from .record.coordinator import (
    SimulationRecordPublicationError,
    SimulationRecordPublicationFailure,
)
from .record.coverage_execution import CoverageAggregateError, endpoint_collection
from .record.model import FailureClass, simulation_status_from_observations
from .record.outcome_view import OutcomeCoverageReference


def _simulation_record_observation_counts(
    observations: Sequence[OutcomeObservation],
) -> dict[str, dict[str, int]]:
    """Bounded structured summary preserving independent observation axes."""
    return {
        "execution": dict(Counter(item.execution.value for item in observations)),
        "functional": dict(Counter(item.functional.value for item in observations)),
        "assertions": dict(Counter(item.assertions.value for item in observations)),
    }


def _coverage_diagnostic_detail(diagnostics: FrozenJson) -> str | None:
    records = cast(tuple[FrozenJson, ...], diagnostics)
    if not records:
        return None
    first = records[0]
    if isinstance(first, str):
        return first
    diagnostic = cast(Mapping[str, FrozenJson], first)
    return str(diagnostic["code"])


def _compact_coverage_number(value: FrozenJson) -> str:
    assert isinstance(value, int | float) and not isinstance(value, bool)
    rendered = format(Decimal(str(value)), "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def _failed_metric_detail(metrics: FrozenJson) -> str | None:
    records = cast(tuple[Mapping[str, FrozenJson], ...], metrics)
    failed = next((item for item in records if item["verdict"] == "fail"), None)
    if failed is None:
        return None
    return (
        f"{failed['metric']}: observed {failed['covered_points']}/"
        f"{failed['eligible_points']} points; "
        f"displayed {_compact_coverage_number(failed['actual_percent'])}%; "
        f"minimum {_compact_coverage_number(failed['minimum_percent'])}%"
    )


def _coverage_report_suffix(coverage_record: CoverageRecordMetadata) -> str:
    collection = coverage_record.collection
    evaluation = coverage_record.evaluation
    collection_status = str(collection["status"]).upper()
    evaluation_status = str(evaluation["status"]).upper()
    collection_detail = None
    if collection["status"] != "complete":
        collection_detail = _coverage_diagnostic_detail(collection["diagnostics"])
    evaluation_detail = None
    if evaluation["status"] == "blocked":
        evaluation_detail = _coverage_diagnostic_detail(evaluation["diagnostics"])
    elif evaluation["status"] == "fail":
        evaluation_detail = _failed_metric_detail(evaluation["metrics"])
    if collection_detail:
        collection_status += f" ({collection_detail})"
    if evaluation_detail:
        evaluation_status += f" ({evaluation_detail})"
    return f"coverage collection {collection_status} · evaluation {evaluation_status}"


def _truncated_percent(rollup: CoverageRollup, decimals: int) -> str:
    """Return covered/eligible as a percentage truncated (not rounded) to *decimals*.

    Truncation keeps ``100.0%`` meaning full coverage and keeps a printed number on the
    same side of a minimum as the exact verdict, which a rounded value would not.
    """
    scale = 10**decimals
    scaled = Fraction(rollup.covered_points * 100 * scale, rollup.eligible_points)
    whole, fraction = divmod(scaled.numerator // scaled.denominator, scale)
    # Integer formatting: dividing by *scale* as a float can round a long-decimal value up.
    return f"{whole}.{fraction:0{decimals}d}%"


def _coverage_metric_part(rollup: CoverageRollup, threshold: object, met: object) -> str:
    """Render one metric of the card's ``coverage:`` line, with its floor when it has one."""
    decimals = 1
    suffix = ""
    if threshold is not None:
        minimum = _compact_coverage_number(cast(FrozenJson, threshold))
        decimals = max(1, len(minimum.partition(".")[2]))
        suffix = f" (min {minimum}%, {'met' if met else 'missed'})"
    value = "n/a" if rollup.eligible_points == 0 else _truncated_percent(rollup, decimals)
    return f"{rollup.metric} {value}{suffix}"


def _coverage_metrics_line(coverage_record: CoverageRecordMetadata) -> str | None:
    """Return the card's ``coverage:`` line, or ``None`` unless collection is complete."""
    if coverage_record.collection["status"] != "complete" or not coverage_record.rollups:
        return None
    metrics = coverage_metrics(coverage_record)
    parts = [
        _coverage_metric_part(
            rollup, metrics[rollup.metric]["threshold"], metrics[rollup.metric]["met"]
        )
        for rollup in coverage_record.rollups
    ]
    return "  coverage: " + " · ".join(parts)


def _coverage_record_lines(outcomes: Sequence[SimulationRecordOutcome]) -> list[str]:
    """One ``Coverage Record:`` line per finished coverage outcome."""
    return [
        f"  Coverage Record: {view.coverage_report_path.resolve()}"
        for view in map(SimulationRecordOutcomeView, outcomes)
        if view.coverage_reference is not None
    ]


def _waiver_block_hint_lines(coverage_record: CoverageRecordMetadata) -> list[str]:
    """Suggest raw numbers when approved waivers, not the evidence, blocked evaluation."""
    evaluation = coverage_record.evaluation
    if evaluation["status"] != "blocked":
        return []
    diagnostics = [
        item
        for item in cast(tuple[FrozenJson, ...], evaluation["diagnostics"])
        if isinstance(item, Mapping)
    ]
    if not any(str(item.get("code", "")).startswith("COV_WAIVER_") for item in diagnostics):
        return []
    # Only this message names the file to convert and the command that converts it.
    unconverted = [item for item in diagnostics if item.get("code") == UNCONVERTED_CODE]
    return [
        "  approved coverage waivers are invalid; fix them or rerun with "
        "--no-waivers for raw coverage",
        *(f"  {item['message']}" for item in unconverted[:1]),
    ]


def _absent_waiver_directory_lines(coverage_record: CoverageRecordMetadata) -> list[str]:
    return [
        f"  {finding.message}"
        for finding in coverage_record.findings
        if finding.code == WAIVER_DIRECTORY_ABSENT_CODE
    ]


def _stale_waiver_lines(coverage_record: CoverageRecordMetadata) -> list[str]:
    stale = [
        finding.message
        for finding in coverage_record.findings
        if finding.code == WAIVER_ENTRY_STALE_CODE
    ]
    lines = [f"  warning: {message}" for message in stale[:3]]
    if len(stale) > 3:
        noun = "waiver" if len(stale) == 4 else "waivers"
        lines.append(f"  {len(stale) - 3} more stale coverage {noun}; see coverage.json")
    return lines


def _resolved_coverage_records(
    outcomes: Sequence[SimulationRecordOutcome],
) -> dict[str, CoverageRecordMetadata]:
    coverage_records: dict[str, CoverageRecordMetadata] = {}
    for view in map(SimulationRecordOutcomeView, outcomes):
        if view.coverage_reference is None:
            continue
        with open_coverage_record_reference_query(view.coverage_report_path) as resolved:
            coverage_records[view.target.selector] = resolved.query.metadata
    return coverage_records


def _simulation_record_report_lines(
    outcomes: Sequence[SimulationRecordOutcome],
    coverage_records: Mapping[str, CoverageRecordMetadata] | None = None,
    trailing_lines: Sequence[str] | None = (),
    *,
    report_path: Path | None = None,
    default_seeds: Mapping[str, int | None] | None = None,
    custom_metrics: Sequence[CustomSimMetric] = (),
) -> list[str]:
    if coverage_records is None:
        coverage_records = _resolved_coverage_records(outcomes)
    blocks = _simulation_record_report_blocks(
        outcomes, coverage_records, report_path, default_seeds
    )
    budget = 0
    if trailing_lines is not None:
        stream = min(output_budget.mcp_stdout_budget(), output_budget.mcp_stderr_budget())
        parts = [line for prefix, suffix in blocks for line in (*prefix, *suffix)]
        parts.extend(trailing_lines)
        used = sum(len(line.encode()) + 1 for line in parts) + 1
        budget = min(stream // 4, max(0, stream - used))
    metric_order = tuple(metric.name for metric in custom_metrics)
    additions = _simulation_record_cycle_lines(outcomes, budget, metric_order=metric_order)
    return [
        "\n".join((*prefix, *extra, *suffix))
        for (prefix, suffix), extra in zip(blocks, additions, strict=True)
    ]


def _metric_display_parts(item: OutcomeObservation, metric_order: Sequence[str]) -> list[str]:
    parts: list[str] = []
    if item.cycle_count is not None:
        parts.append(f"cycles={item.cycle_count}")
    observed = item.custom_metrics
    seen: set[str] = set()
    for name in metric_order:
        obs = observed.get(name)
        if obs is not None and obs.value is not None:
            parts.append(f"{name}={obs.value}")
            seen.add(name)
    for name in sorted(set(observed) - seen):
        obs = observed[name]
        if obs.value is not None:
            parts.append(f"{name}={obs.value}")
    return parts


def _simulation_record_cycle_lines(
    outcomes: Sequence[SimulationRecordOutcome], budget: int, *, metric_order: Sequence[str] = ()
) -> list[list[str]]:
    additions: list[list[str]] = [[] for _ in outcomes]
    records = [
        (index, item, parts)
        for index, view in enumerate(map(SimulationRecordOutcomeView, outcomes))
        for item in view.observations
        if (parts := _metric_display_parts(item, metric_order))
    ]
    has_custom = any(
        any(obs.value is not None for obs in item.custom_metrics.values())
        for _, item, _ in records
    )
    label = "metric summaries omitted" if has_custom else "cycle counts omitted"
    notice = f"  {len(records)} {label}"
    remaining = max(0, budget - len(notice.encode("utf-8")) - 1)
    omitted = len(records)
    for index, item, parts in records[:32]:
        line = _cycle_display_line(item, remaining, parts)
        if line is None:
            continue
        additions[index].append(line)
        remaining -= len(line.encode("utf-8")) + 1
        omitted -= 1
    notice = f"  {omitted} {label}"
    if omitted and len(notice.encode("utf-8")) + 1 <= budget:
        additions[-1].append(notice)
    return additions


def _cycle_display_line(
    item: OutcomeObservation, budget: int, parts: Sequence[str] | None = None
) -> str | None:
    try:
        rendered = parts if parts is not None else _metric_display_parts(item, ())
        if not rendered:
            return None
        suffix = f": {', '.join(rendered)}"
    except ValueError:
        return None
    name = (item.test or "default").replace("\n", " ").replace("\r", " ")
    available = budget - len(suffix.encode("utf-8")) - 3
    if available < 3:
        return None
    if len(name.encode("utf-8")) > available:
        name = name.encode("utf-8")[: available - 3].decode("utf-8", errors="ignore") + "…"
    return f"  {name}{suffix}"


def _observation_reasons(view: SimulationRecordOutcomeView) -> list[str]:
    """Each distinct reason the observations of *view* give, in order."""
    reasons: list[str] = []
    for observation in view.observations:
        reason = observation.reason
        if reason and reason not in reasons:
            reasons.append(reason)
    return reasons


def _result_error_lines(outcome: SimulationRecordOutcome, reasons: Sequence[str]) -> list[str]:
    seen = set(reasons)
    lines: list[str] = []
    consumed = outcome.acceptance_facts.document.get("consumed_results")
    if not isinstance(consumed, tuple | list):
        return lines
    for result in consumed:
        if not isinstance(result, Mapping):
            continue
        diagnostics = result.get("diagnostics")
        if not isinstance(diagnostics, tuple | list):
            continue
        for item in diagnostics:
            if not isinstance(item, Mapping) or item.get("severity") != "error":
                continue
            message = str(item.get("message") or "").strip()
            if message and message not in seen:
                seen.add(message)
                lines.extend(f"  {part}" for part in message.splitlines())
    return lines


def _result_error_exit_code(outcomes: Sequence[SimulationRecordOutcome]) -> int:
    for outcome in outcomes:
        if _result_error_lines(outcome, ()):
            return EXIT_ERROR
    return 0


def _simulation_record_report_blocks(
    outcomes: Sequence[SimulationRecordOutcome],
    coverage_records: Mapping[str, CoverageRecordMetadata],
    report_path: Path | None,
    default_seeds: Mapping[str, int | None] | None,
) -> list[tuple[list[str], list[str]]]:
    blocks = []
    for outcome in outcomes:
        view = SimulationRecordOutcomeView(outcome)
        simulation_record_id = view.simulation_record_id
        selector = view.target.selector
        label = outcome.aggregate_grade.upper()
        if view.coverage_reference is not None:
            coverage_record = coverage_records[selector]
            label = f"simulation {label} · {_coverage_report_suffix(coverage_record)}"
        line = f"{selector}: {label} (Simulation Record {simulation_record_id})"
        reasons = _observation_reasons(view)
        build_detail = _simulation_record_build_infrastructure_detail([outcome])
        if build_detail and reasons:
            line += f": {reasons[0].splitlines()[0]}"
        coverage_lines: list[str] = []
        if view.coverage_reference is not None:
            metrics_line = _coverage_metrics_line(coverage_record)
            coverage_lines = [
                *([metrics_line] if metrics_line else []),
                *_coverage_record_lines([outcome]),
            ]
        report_lines = [
            line,
            f"  manifest: {view.simulation_report_path.resolve()}",
            *([f"  report: {report_path.resolve()}"] if report_path is not None else []),
            *_simulation_record_run_directory_lines(outcome),
            *coverage_lines,
            *(f"  {reason}" for reason in reasons),
            *_result_error_lines(outcome, reasons),
            *_simulation_record_test_run_lines(
                selector, outcome, _effective_default_seed(default_seeds, selector)
            ),
        ]
        suffix = []
        if view.coverage_reference is not None:
            suffix.extend(_waiver_block_hint_lines(coverage_record))
            suffix.extend(_absent_waiver_directory_lines(coverage_record))
            suffix.extend(_stale_waiver_lines(coverage_record))
            suffix.extend(source_gap_report_lines(coverage_record))
        suffix.extend(f"  warning: {line}" for line in outcome.diagnostics)
        blocks.append((report_lines, suffix))
    return blocks


def _effective_default_seed(
    default_seeds: Mapping[str, int | None] | None, selector: str
) -> int | None:
    """*selector*'s Default Seed for report wording.

    A Target whose own Default Seed is not known here is judged by the
    Booley-wide one, which is what it uses unless its ``tests.toml`` says
    otherwise.
    """
    return (default_seeds or {}).get(selector, DEFAULT_SEED)


def _simulation_record_hook_inputs(outcomes, invocation):
    firings = {f.key: f for outcome in outcomes for f in outcome.pre_sim_firings}
    keys = frozenset(
        key
        for outcome in outcomes
        if invocation is not None
        and outcome.producer_invocation_directory == invocation.absolute()
        for key in outcome.current_pre_sim_keys
    )
    return firings, keys


def _report_metrics_fields(
    outcome: SimulationRecordOutcome,
    view: SimulationRecordOutcomeView,
    custom_metrics: Sequence[CustomSimMetric],
) -> dict[str, object]:
    custom_decls = custom_metric_declarations(custom_metrics)
    fields: dict[str, object] = {
        "metrics": metrics_document(
            lambda: simulation_flow_metrics(outcome, custom_declarations=custom_decls)
        )
    }
    if view.coverage_reference is not None:
        fields["sim_metrics"] = metrics_document(
            lambda: sim_table_metrics(outcome, custom_declarations=custom_decls)
        )
    return fields


def _simulation_record_report_detail(
    outcome: SimulationRecordOutcome,
    report_invocation: Path | None,
    *,
    custom_metrics: Sequence[CustomSimMetric] = (),
) -> dict[str, object]:
    view = SimulationRecordOutcomeView(outcome)
    owner = view.simulation_record_id
    facts = outcome.acceptance_facts.document
    origin = facts["origin"]
    assert isinstance(origin, Mapping)
    paths = _simulation_record_artifact_paths(view)
    artifacts = _simulation_record_report_artifacts(
        paths,
        report_invocation=report_invocation,
        external_origin_target=view.target_root,
        owner=owner,
    )
    local = report_invocation is not None and view.target_root.is_relative_to(report_invocation)
    detail: dict[str, object] = {
        "simulation_record_id": owner,
        "manifest_sha256": facts.get("manifest_sha256"),
        "origin_invocation_id": origin.get("invocation_id"),
        "dependency": "local_record" if local else "external_origin_record",
        "dependency_available": "simulation" in artifacts,
        "artifacts": artifacts,
        "grade": outcome.aggregate_grade,
        "complete": outcome.complete,
        "observation_counts": _simulation_record_observation_counts(view.observations),
        **_report_metrics_fields(outcome, view, custom_metrics),
        **_simulation_record_observation_preview(
            view.observations, simulation_record_test_run_files(outcome), view.target_root
        ),
        **_simulation_record_test_run_detail(outcome),
    }
    if outcome.diagnostics:
        detail["warnings"] = list(outcome.diagnostics)
    if report_invocation is None:
        detail["resolved_artifacts"] = {
            name: str(path) for name, (path, _kind, _maximum) in paths.items()
        }
    return detail


def _simulation_record_test_runs(outcome: SimulationRecordOutcome) -> list[dict[str, object]]:
    """Per-Test-Run rows of *outcome*; empty for an object that has no manifest."""
    if getattr(outcome, "manifest", None) is None:
        return []
    return simulation_record_test_run_rows(outcome)


def _simulation_record_test_run_lines(
    selector: str, outcome: SimulationRecordOutcome, default_seed: int | None = DEFAULT_SEED
) -> list[str]:
    """Report rows only where they say more than the Target's own line.

    The rows name each Test Run's evidence files: where its log and waveform are.
    """
    if getattr(outcome, "manifest", None) is None:
        return []
    return simulation_record_test_run_lines(selector, outcome, default_seed=default_seed)


def _simulation_record_run_directory_lines(outcome: SimulationRecordOutcome) -> list[str]:
    """Where the attempts' kept run directories are; none unless a run kept one."""
    if getattr(outcome, "manifest", None) is None:
        return []
    return simulation_record_run_directory_lines(outcome)


def _simulation_record_test_run_detail(outcome: SimulationRecordOutcome) -> dict[str, object]:
    """The structured rows of every Test Run, bounded like the observations."""
    rows = _simulation_record_test_runs(outcome)
    if not rows:
        return {}
    return {
        "test_runs": rows[:TEST_RUN_ROW_LIMIT],
        "test_run_total": len(rows),
        "test_runs_truncated": len(rows) > TEST_RUN_ROW_LIMIT,
    }


def _simulation_record_artifact_paths(
    view: SimulationRecordOutcomeView,
) -> dict[str, tuple[Path, str, int]]:
    paths = {
        "simulation": (view.simulation_report_path, "simulation_projection", CHECKPOINT_MAX_BYTES)
    }
    if view.coverage_reference is not None:
        paths["coverage"] = (
            view.coverage_report_path,
            "coverage_record_reference",
            MAX_REFERENCE_BYTES,
        )
    return paths


def _simulation_record_report_artifacts(
    paths: Mapping[str, tuple[Path, str, int]],
    *,
    report_invocation: Path | None,
    external_origin_target: Path,
    owner: str,
) -> dict[str, object]:
    artifacts: dict[str, object] = {}
    for name, (path, kind, maximum) in paths.items():
        reference = report_artifact_reference(
            path,
            report_invocation=report_invocation,
            external_origin_target=external_origin_target,
            kind=kind,
            owner=owner,
            maximum=maximum,
        )
        if reference is not None:
            artifacts[name] = reference
    return artifacts


def _simulation_record_observation_preview(
    observations: Sequence[OutcomeObservation],
    files: Sequence[TestRunFiles],
    target_directory: Path,
) -> dict[str, object]:
    """The bounded observation rows, each with its Test Run's ``log`` and ``trace`` paths.

    *files* is aligned with *observations*; the paths are relative to
    *target_directory*, the directory of the Target's ``simulation.json``, and
    ``None`` where the file does not exist.
    """
    limit = 32
    preview = [
        {
            "test": item.document["test"],
            "execution": item.document["execution"],
            "failure_class": item.document["failure_class"],
            "functional": item.document["functional"],
            "assertions": item.document["assertions"],
            "assertion_count": item.document["assertion_count"],
            "cycle_count": item.document.get("cycle_count"),
            **(
                {"custom_metrics": _structured_json(item.document["custom_metrics"])}
                if "custom_metrics" in item.document
                else {}
            ),
            "detail": _structured_json(item.document["detail"]),
            **found.relative_to(target_directory),
        }
        for item, found in zip(observations[:limit], files[:limit], strict=True)
    ]
    total = len(observations)
    return {
        "observations": preview,
        "observation_total": total,
        "observations_truncated": total > limit,
        "termination_counts": _simulation_record_termination_counts(observations),
        "build_stage": _simulation_record_build_stages(observations),
    }


def _simulation_record_build_infrastructure_detail(
    outcomes: Sequence[SimulationRecordOutcome],
) -> dict[str, object]:
    """Preserve the endpoint's first-build diagnostic compatibility interface."""
    for view in map(SimulationRecordOutcomeView, outcomes):
        for item in view.observations:
            if (
                item.failure_class is FailureClass.INFRASTRUCTURE
                and item.build_stage_infrastructure
            ):
                return {
                    "eda_tool_error": "build_infrastructure",
                    "target": view.target.selector,
                    "build_stage": _structured_json(item.build_stage),
                }
    return {}


def _simulation_record_build_stages(observations: Sequence[OutcomeObservation]) -> list[object]:
    """Retain bounded, distinct build diagnostics from the complete observation set."""
    stages: list[object] = []
    for item in observations:
        if item.failure_class is not FailureClass.INFRASTRUCTURE:
            continue
        stage = item.build_stage
        if stage is not None:
            projected = _structured_json(stage)
            if projected not in stages and len(stages) < 32:
                stages.append(projected)
    return stages


def _simulation_record_termination_counts(
    observations: Sequence[OutcomeObservation],
) -> dict[str, int]:
    """Keep every infrastructure termination visible beyond the bounded preview."""
    counts: dict[str, int] = {}
    for item in observations:
        if item.failure_class is not FailureClass.INFRASTRUCTURE:
            continue
        termination = item.termination
        if termination is not None:
            # Adapter failure codes are external input; aggregate unusual codes together.
            key = termination if len(termination) <= 64 and len(counts) < 32 else "other"
            if termination in counts:
                key = termination
            counts[key] = counts.get(key, 0) + 1
    return counts


def _structured_json(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _structured_json(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [_structured_json(item) for item in value]
    return value


def _coverage_compatibility_targets(
    outcomes: Sequence[SimulationRecordOutcome],
    report_invocation: Path | None = None,
    coverage_records: Mapping[str, CoverageRecordMetadata] | None = None,
) -> dict[str, object]:
    """Preserve bounded coverage endpoint fields while authority stays referenced."""
    resolved = (
        coverage_records if coverage_records is not None else _resolved_coverage_records(outcomes)
    )
    targets: dict[str, object] = {}
    for view in map(SimulationRecordOutcomeView, outcomes):
        if view.coverage_reference is None:
            continue
        selector = view.target.selector
        coverage_record = resolved[selector]
        target = {
            "target": selector,
            "passed": _simulation_record_passed(view),
            "simulation": view.simulation_status,
            "collection": coverage_record.collection["status"],
            "evaluation": coverage_record.evaluation["status"],
            "coverage_metrics": coverage_metrics(coverage_record),
            "abort_remaining": False,
        }
        reference = _coverage_reference_artifact(
            view.coverage_report_path, report_invocation, view.simulation_record_id
        )
        if reference is not None:
            target["coverage_record"] = reference
        targets[selector] = target
    return targets


def _simulation_record_passed(view: SimulationRecordOutcomeView) -> bool | None:
    status = view.simulation_status
    return None if status == "not_run" else view.outcome.aggregate_grade == "pass"


def _coverage_reference_artifact(
    public: Path, report_invocation: Path | None, owner: str
) -> dict[str, object] | None:
    return report_artifact_reference(
        public,
        report_invocation=report_invocation,
        external_origin_target=public.parent,
        kind="coverage_record_reference",
        owner=owner,
        maximum=MAX_REFERENCE_BYTES,
    )


def _attach_failure_reference(
    detail: dict[str, object], public: Path, report_invocation: Path | None, owner: str
) -> None:
    try:
        reference = _coverage_reference_artifact(public, report_invocation, owner)
    except (OSError, ValueError):
        return
    if reference is not None:
        detail["coverage_record"] = reference


def _observed_failure_detail(
    selector: str, simulation: str, tests: list[dict[str, object]], evaluation: str
) -> dict[str, object]:
    """Report the Simulation truth in *simulation* and *tests* with an infrastructure collection."""
    detail: dict[str, object] = {
        "target": selector,
        "passed": None if simulation == "not_run" else simulation == "pass",
        "simulation": simulation,
        "collection": "infrastructure_error",
        "evaluation": evaluation,
    }
    if tests:
        detail["tests"] = tests
    return detail


def _publication_failure_detail(
    failure: SimulationRecordPublicationFailure, evaluation: str, report_invocation: Path | None
) -> dict[str, object]:
    """Project a publication failure from coordinator-held facts with one nested load."""
    detail = _observed_failure_detail(
        failure.target_selector,
        simulation_status_from_observations(failure.observations),
        [_failure_test(item) for item in failure.observations],
        evaluation,
    )
    if failure.nested_coverage_record is not None:
        try:
            with open_coverage_sqlite_query(failure.nested_coverage_record) as query:
                coverage_record = query.metadata
        except (OSError, ValueError):
            pass  # No committed nested Coverage Record: keep infrastructure_error and the prepared policy.
        else:
            detail.update(
                collection=endpoint_collection(coverage_record.collection["status"]),
                evaluation=coverage_record.evaluation["status"],
                coverage_metrics=coverage_metrics(coverage_record),
            )
    if failure.coverage_reference is not None:
        _attach_failure_reference(
            detail,
            failure.target_root / "coverage.json",
            report_invocation,
            OutcomeCoverageReference(failure.coverage_reference.document).simulation_record_id,
        )
    return detail


def _coverage_failed_target(
    failed: str,
    error: Exception,
    evaluation: str,
    outcome: SimulationRecordOutcome | None = None,
    report_invocation: Path | None = None,
) -> dict[str, object]:
    """Use one failure precedence, retaining simulation truth without retrying retention."""
    if isinstance(error, CoverageAggregateError):
        detail = {str(key): _structured_json(value) for key, value in error.detail.items()}
    elif isinstance(error, SimulationRecordPublicationError):
        detail = _publication_failure_detail(error.failure, evaluation, report_invocation)
    elif outcome is None:
        detail = _observed_failure_detail(failed, "not_run", [], evaluation)
    else:
        view = SimulationRecordOutcomeView(outcome)
        detail = _observed_failure_detail(
            failed,
            view.simulation_status,
            [_failure_test(item.document) for item in view.observations],
            evaluation,
        )
    detail.update(error=str(error), abort_remaining=True)
    return detail


def _unmatched_coverage_failure(
    outcomes: Sequence[SimulationRecordOutcome],
    targets: Mapping[str, object],
    error: Exception,
    *,
    custom_metrics: Sequence[CustomSimMetric] = (),
) -> EndpointOutcome:
    return EndpointOutcome(
        exit_code=EXIT_ERROR,
        detail={
            "coverage": True,
            "records": simulation_record_detail(outcomes, custom_metrics=custom_metrics),
            "targets": dict(targets),
        },
        report_text="\n".join(
            [
                "Simulation Record coverage execution failed: cannot match failed "
                f"Target to the prepared Coverage plan ({error})",
                *_coverage_record_lines(outcomes),
            ]
        ),
    )


def _coverage_failure_outcome(
    outcomes: Sequence[SimulationRecordOutcome],
    targets: Mapping[str, object],
    pending: list[str],
    error: Exception,
    report_invocation: Path | None,
    *,
    custom_metrics: Sequence[CustomSimMetric] = (),
) -> EndpointOutcome:
    return EndpointOutcome(
        exit_code=EXIT_ERROR,
        detail={
            "coverage": True,
            "records": simulation_record_detail(
                outcomes, report_invocation, custom_metrics=custom_metrics
            ),
            "targets": dict(targets),
            "pending_targets": pending,
        },
        report_text="\n".join(
            [
                f"Simulation Record coverage execution failed: {error}",
                *_coverage_record_lines(outcomes),
            ]
        ),
    )


def _coverage_record_exit_code(
    outcomes: Sequence[SimulationRecordOutcome],
    coverage_records: Mapping[str, CoverageRecordMetadata] | None = None,
) -> int:
    """Untrusted coverage forces exit 2; a threshold miss never changes the exit code."""
    resolved = (
        coverage_records if coverage_records is not None else _resolved_coverage_records(outcomes)
    )
    for view in map(SimulationRecordOutcomeView, outcomes):
        if view.coverage_reference is None:
            continue
        coverage_record = resolved[view.target.selector]
        if (
            coverage_record.collection["status"] != "complete"
            or coverage_record.evaluation["status"] == "blocked"
        ):
            return EXIT_ERROR
    return 0


def _grade_exit_code(grade: str) -> int:
    """Map an aggregate Simulation grade to an exit code (error 2, any non-pass 1)."""
    if grade == "error":
        return EXIT_ERROR
    return EXIT_SUCCESS if grade == "pass" else EXIT_FAILURE


def _failure_test(item: Mapping[str, object]) -> dict[str, object]:
    return {
        "name": item["test"],
        # Absent in a result written before observations named Test Runs.
        **({"test_run": item["test_run"]} if "test_run" in item else {}),
        "verdict": item["functional"],
        "passed": item["functional"] == "pass",
        "failure_kind": item["failure_class"] or "",
        "error_tail": cast(Mapping[str, object], item["detail"]).get("reason", ""),
    }


@dataclass(frozen=True, slots=True)
class FailedCoverageTarget:
    """The coverage Target whose Simulation Record stopped the run.

    *evaluation* is ``None`` when the Target matches no prepared Coverage plan.
    """

    selector: str
    evaluation: str | None
    outcome: SimulationRecordOutcome | None = None


def simulation_record_detail(
    outcomes: Sequence[SimulationRecordOutcome],
    invocation: Path | None = None,
    *,
    custom_metrics: Sequence[CustomSimMetric] = (),
) -> dict[str, object]:
    """Expose one canonical artifact map based on the containing report."""
    return {
        view.target.selector: _simulation_record_report_detail(
            view.outcome, invocation, custom_metrics=custom_metrics
        )
        for view in map(SimulationRecordOutcomeView, outcomes)
    }


def simulation_record_report(
    outcomes: Sequence[SimulationRecordOutcome],
    *,
    invocation: Path | None = None,
    report_path: Path | None = None,
    default_seeds: Mapping[str, int | None] | None = None,
    published_pre_sim_keys: frozenset[tuple[str, str, str, int]] = frozenset(),
    custom_metrics: Sequence[CustomSimMetric] = (),
) -> EndpointOutcome:
    """The finished run's card: exit code, report lines (with Pre-Sim lines) and detail."""
    coverage_records = _resolved_coverage_records(outcomes)
    grades = [outcome.aggregate_grade for outcome in outcomes]
    exit_code = (
        _coverage_record_exit_code(outcomes, coverage_records)
        or _result_error_exit_code(outcomes)
        or max((_grade_exit_code(grade) for grade in grades), default=EXIT_SUCCESS)
    )
    detail: dict[str, object] = {
        "records": simulation_record_detail(outcomes, invocation, custom_metrics=custom_metrics)
    }
    coverage_targets = _coverage_compatibility_targets(outcomes, invocation, coverage_records)
    firings, current_keys = _simulation_record_hook_inputs(outcomes, invocation)
    pre_sim_detail, hook_lines = pre_sim_projection(firings, current_keys, invocation)
    detail.update(pre_sim_detail)
    detail.update(_simulation_record_build_infrastructure_detail(outcomes))
    budget_lines: list[str] | None = None
    if published_pre_sim_keys.issubset(firings):
        _, budget_lines = pre_sim_lines(firings, published_pre_sim_keys)
    lines = _simulation_record_report_lines(
        outcomes,
        coverage_records,
        budget_lines,
        report_path=report_path,
        default_seeds=default_seeds,
        custom_metrics=custom_metrics,
    )
    lines.extend(hook_lines)
    if coverage_targets:
        detail.update(coverage=True, targets=coverage_targets, pending_targets=[])
    return EndpointOutcome(exit_code=exit_code, detail=detail, report_text="\n".join(lines))


def coverage_target_outcome(outcome: SimulationRecordOutcome) -> CoverageTargetOutcome:
    """Authenticate one completed Target's ``coverage.json`` and build its progress entry."""
    view = SimulationRecordOutcomeView(outcome)
    public = view.coverage_report_path
    with open_coverage_record_reference_query(public) as resolved:
        coverage_record = resolved.query.metadata
    return CoverageTargetOutcome(
        view.target.selector,
        _coverage_record_exit_code([outcome], {view.target.selector: coverage_record})
        or _grade_exit_code(outcome.aggregate_grade),
        public,
        coverage_record.evaluation,
    )


def coverage_failure_outcome(
    outcomes: Sequence[SimulationRecordOutcome],
    error: Exception,
    *,
    invocation: Path | None = None,
    pending: Sequence[str] = (),
    failed: FailedCoverageTarget | None = None,
    custom_metrics: Sequence[CustomSimMetric] = (),
) -> EndpointOutcome:
    """The outcome of a coverage run that stopped early, after the finished *outcomes*."""
    if isinstance(error, SimulationRecordCancellationError):
        lines = _coverage_record_lines(outcomes)
        return EndpointOutcome(
            exit_code=EXIT_CANCELLED, report_text="\n".join([str(error), *lines])
        )
    targets = _coverage_compatibility_targets(outcomes, invocation)
    if failed is None:
        return _coverage_failure_outcome(
            outcomes, targets, list(pending), error, invocation, custom_metrics=custom_metrics
        )
    if failed.evaluation is None:
        return _unmatched_coverage_failure(outcomes, targets, error, custom_metrics=custom_metrics)
    targets[failed.selector] = _coverage_failed_target(
        failed.selector, error, failed.evaluation, failed.outcome, invocation
    )
    return _coverage_failure_outcome(
        outcomes,
        targets,
        [failed.selector, *pending],
        error,
        invocation,
        custom_metrics=custom_metrics,
    )
