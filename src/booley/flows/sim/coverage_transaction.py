"""Coverage Record collection, evaluation and durable publication.

Each Target's steps run in order. The module also builds the Test Run rows and
grades of the collected runs, and tracks progress over one invocation's Targets.
"""

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast

from booley.core.directories import make_directories
from booley.core.timefmt import utc_now_rfc3339
from booley.flows.progress_lifecycle import progress_document
from booley.flows.sim.record.test_run_report import test_run_grade, test_run_row
from booley.flows.test_runs import TestRun, build_test_run

from . import faults
from .coverage_invocation import CoverageTargetPlan
from .coverage_json import FrozenJson, coverage_mapping_document, freeze_coverage_mapping
from .coverage_policy import coverage_metrics, evaluate_coverage_record, threshold_number
from .coverage_provenance import coverage_digest, validate_coverage_sources
from .coverage_record import (
    CoverageCollector,
    CoverageFinding,
    CoverageRecord,
    CoverageRecordValidationError,
    CoverageRun,
    CoverageTarget,
    derive_coverage_rollups,
)
from .coverage_source_gaps import source_gap_findings
from .coverage_sqlite import SQLITE_POINT_STORE_NAME, publish_coverage_record
from .coverage_waivers import CoverageWaiverValidationError, WaiverSet, load_approved_waiver_set
from .execution.contract import PreSimStatus, pre_sim_failure_message
from .live_progress import publish_checkpoint
from .verilator_coverage import CoverageCollectionResult, SimulationExecutionPort, collect


@dataclass(frozen=True)
class CoverageTargetOutcome:
    target: str
    exit_code: int
    coverage_record_path: Path
    detail: Mapping[str, FrozenJson]
    abort_remaining: bool = False


@dataclass
class CoverageProgress:
    """Observational progress for one sequential Coverage Record invocation."""

    invocation_dir: Path
    targets: tuple[str, ...]
    outcomes: list[CoverageTargetOutcome] = field(default_factory=list)

    def checkpoint(self, *, complete: bool = False, phase: str | None = None) -> None:
        done = [outcome.target for outcome in self.outcomes]
        resolved_phase = phase or (
            "aborted"
            if complete and len(done) != len(self.targets)
            else ("complete" if complete else "running")
        )
        if complete != (resolved_phase in {"complete", "aborted", "superseded"}):
            raise ValueError("coverage progress complete and phase disagree")
        publish_checkpoint(
            self.invocation_dir / "progress.json",
            progress_document(
                flow="sim",
                run_id=os.environ.get("BOOLEY_RUN_ID", ""),
                phase=resolved_phase,
                targets=self.targets,
                completed_targets=done,
                detail={
                    outcome.target: {
                        **coverage_mapping_document(outcome.detail),
                        "exit_code": outcome.exit_code,
                    }
                    for outcome in self.outcomes
                },
                extra={"coverage": True},
            ),
        )


def coverage_test_run_rows(
    test_runs: Sequence[TestRun], runs: Sequence[CoverageRun]
) -> list[dict[str, object]]:
    """One row per collected run: the Test Run it is, and how it ended.

    *test_runs* are the Test Runs the invocation froze before collection; a
    row takes its Test Variant, seed, arguments and environment from there,
    never from the current ``tests.toml``. A run collected without frozen
    Test Runs is the bare Test with no declared inputs. A run whose recorded
    fingerprint is not the frozen Test Run's has no row.
    """
    frozen = {run.name: run for run in test_runs}
    rows: list[dict[str, object]] = []
    for run in runs:
        test_run = frozen.get(run.test_run) or _bare_test_run(run)
        if test_run is None or test_run.fingerprint != run.fingerprint:
            continue
        rows.append(test_run_row(test_run, coverage_run_grade(run)))
    return rows


def _bare_test_run(run: CoverageRun) -> TestRun | None:
    """The Test Run of a run that names only its Test, when that is a Test name."""
    if run.test_run != run.test:
        return None
    try:
        return build_test_run(run.test)
    except ValueError:
        return None


def coverage_run_grade(run: CoverageRun) -> str:
    """Grade a coverage run."""
    return test_run_grade(
        passed=run.simulation_verdict == "pass",
        infrastructure=(
            run.attributes.get("failure_kind") == "infrastructure"
            or run.attributes.get("execution") == "blocked_by_build"
        ),
        inconclusive=run.simulation_verdict == "inconclusive",
    )


def _runs_with_provenance(
    runs: tuple[CoverageRun, ...], run_provenance: Mapping[str, Mapping[str, FrozenJson]] | None
) -> tuple[CoverageRun, ...]:
    if run_provenance is None:
        return runs
    return tuple(
        replace(
            run,
            attributes=freeze_coverage_mapping({**run.attributes, **run_provenance[run.test_run]}),
        )
        if run.test_run in run_provenance
        else run
        for run in runs
    )


def _coverage_record(
    plan: CoverageTargetPlan,
    result: CoverageCollectionResult,
    *,
    run_provenance: Mapping[str, Mapping[str, FrozenJson]] | None = None,
) -> CoverageRecord:
    assert plan.invocation_dir is not None
    build = _build_metadata(plan, result)
    incompatible = result.native_format.compatibility == "incompatible"
    points = () if incompatible else result.points
    scoreable = result.status == "complete" and not incompatible
    return CoverageRecord(
        coverage_record_id=f"coverage-record:{plan.started_at}:{plan.invocation_dir.name}:{plan.handle.identity}",
        invocation=freeze_coverage_mapping(
            {"id": int(plan.invocation_dir.name), "started_at": plan.started_at}
        ),
        target=CoverageTarget(plan.handle.identity, plan.handle.selector),
        collector=_collector(result),
        build=build,
        coverage_window=freeze_coverage_mapping(
            {
                "mode": result.coverage_window.mode,
                "hook_evidence_artifacts": result.coverage_window.hook_artifacts,
            }
        ),
        fingerprints=_fingerprints(plan, build),
        source_closure=plan.source_closure,
        declared_tests=plan.declared_tests,
        selected_tests=plan.selected_tests,
        runs=_runs_with_provenance(result.runs, run_provenance),
        artifacts=result.artifacts,
        normalization=_normalization(result),
        points=points,
        rollups=derive_coverage_rollups(points) if scoreable else (),
        collection=_collection_metadata(result),
        findings=(
            *result.findings,
            *(
                source_gap_findings(
                    plan.rtl_candidates, plan.source_closure, result.native_sources
                )
                if scoreable and result.native_format.compatibility == "compatible"
                else ()
            ),
        ),
        evaluation=_ungated_evaluation(),
    )


def _build_metadata(
    plan: CoverageTargetPlan, result: CoverageCollectionResult
) -> Mapping[str, FrozenJson]:
    return freeze_coverage_mapping(
        {
            "recipe_fingerprint": plan.recipe_fingerprint,
            "instrumentation": result.build.instrumentation,
            "trace": plan.trace,
            "coverage": True,
            "verilator": {"tag": result.collector.tag, "commit": result.collector.commit},
        }
    )


def _fingerprints(
    plan: CoverageTargetPlan, build: Mapping[str, FrozenJson]
) -> Mapping[str, FrozenJson]:
    return freeze_coverage_mapping(
        {
            "target_definition": plan.target_fingerprint,
            "rtl_sources": coverage_digest(plan.source_closure["rtl"]),
            "testbench_sources": coverage_digest(plan.source_closure["testbench"]),
            "test_declarations": coverage_digest(plan.declared_tests),
            "instrumented_build": coverage_digest(build),
        }
    )


def _collector(result: CoverageCollectionResult) -> CoverageCollector:
    return CoverageCollector(
        "verilator",
        freeze_coverage_mapping({"tag": result.collector.tag, "commit": result.collector.commit}),
        freeze_coverage_mapping(
            {
                "name": result.native_format.name,
                "compatibility": result.native_format.compatibility,
            }
        ),
        result.capabilities,
    )


def _normalization(result: CoverageCollectionResult) -> Mapping[str, FrozenJson]:
    status = "complete" if result.status == "complete" else "partial"
    if result.native_format.compatibility == "incompatible":
        status = "incompatible"
    elif status == "complete" and result.unrecognized_records:
        status = "complete_with_unknown_records"
    return freeze_coverage_mapping(
        {"status": status, "unrecognized_records": result.unrecognized_records}
    )


def run_coverage_target(
    plan: CoverageTargetPlan,
    execution: SimulationExecutionPort,
    *,
    embedded_root: Path,
    run_provenance: Mapping[str, Mapping[str, FrozenJson]] | None = None,
) -> CoverageTargetOutcome:
    """Collect, evaluate and publish one Target's Coverage Record under the attempt-owned root.

    The nested ``coverage.json`` manifest is the commit marker: the point store
    is written first and removed if the manifest never lands. Late-failure rule:
    before the manifest is published, a persistence error keeps any observed
    simulation verdict but reports collection as ``infrastructure_error`` and
    blocks a requested evaluation; after it, later failures keep the committed
    collection and evaluation and never turn them into ``blocked``.
    """
    assert plan.invocation_dir is not None and plan.collection_request is not None
    return _execute_coverage_transaction(
        plan, execution, embedded_root, run_provenance=run_provenance
    )


def _execute_coverage_transaction(
    plan: CoverageTargetPlan,
    execution: SimulationExecutionPort,
    root: Path,
    *,
    run_provenance: Mapping[str, Mapping[str, FrozenJson]] | None = None,
) -> CoverageTargetOutcome:
    result = None
    coverage_record = None
    coverage_record_published = False
    request = plan.collection_request
    assert request is not None

    def record_coverage_record_publication() -> None:
        nonlocal coverage_record_published
        coverage_record_published = True

    try:
        validate_coverage_sources(plan)
        _start_target(root)
        result = collect(replace(request, artifact_root=root), execution)
        validate_coverage_sources(plan)
        coverage_record = _evaluate(
            plan, _coverage_record(plan, result, run_provenance=run_provenance)
        )
        outcome = _publish(
            plan,
            result,
            root,
            coverage_record,
            coverage_record_published=record_coverage_record_publication,
        )
    except (OSError, ValueError) as exc:
        return _transaction_error(
            plan,
            root,
            result,
            exc,
            coverage_record,
            coverage_record_published=coverage_record_published,
        )
    return outcome


def _start_target(root: Path) -> None:
    if any(
        (root / name).exists() for name in ("coverage.json", SQLITE_POINT_STORE_NAME, "native")
    ):
        raise ValueError("Coverage attempts cannot resume; allocate a new invocation")
    make_directories(root)
    # Exclusive creation also rejects an interrupted build with no native output.
    with (root / ".collection-started").open("x", encoding="utf-8"):
        pass


def _publish(
    plan: CoverageTargetPlan,
    result: CoverageCollectionResult,
    root: Path,
    coverage_record: CoverageRecord,
    *,
    coverage_record_published: Callable[[], None],
) -> CoverageTargetOutcome:
    coverage_record_path = root / "coverage.json"
    faults.fault_point("before:coverage_record")
    publish_coverage_record(root, coverage_record)
    coverage_record_published()
    faults.fault_point("after:coverage_record")
    observed = _has_completed_run(result)
    passed = all(run.simulation_verdict == "pass" for run in result.runs) if observed else None
    detail = _simulation_projection(plan, coverage_record, result, passed)
    status = coverage_record.evaluation["status"]
    exit_code = _coverage_exit_code(result, status, passed)
    outcome = CoverageTargetOutcome(
        plan.handle.selector,
        exit_code,
        coverage_record_path,
        freeze_coverage_mapping(detail),
        abort_remaining=result.infrastructure_error,
    )
    return outcome


def _load_waivers_snapshot(plan: CoverageTargetPlan) -> WaiverSet | tuple[CoverageFinding, ...]:
    if plan.frozen_waivers is not None:
        return plan.frozen_waivers
    assert plan.roots is not None
    try:
        return load_approved_waiver_set(plan.waiver_config, plan.roots, plan.known_targets)
    except CoverageWaiverValidationError as exc:
        return exc.findings


def freeze_coverage_evaluation(plan: CoverageTargetPlan) -> CoverageTargetPlan:
    """Bind one immutable Waiver Set snapshot to *plan* before planning and evaluation."""
    return replace(plan, frozen_waivers=_load_waivers_snapshot(plan))


def coverage_evaluation_digest(plan: CoverageTargetPlan) -> str:
    """Hash frozen evaluation inputs (Waiver Set and Coverage Criterion) for resume."""
    snapshot = _load_waivers_snapshot(plan)
    if isinstance(snapshot, WaiverSet):
        waivers_payload: object = {
            "digest": snapshot.digest,
            "advisories": [(f.code, f.pointer, f.message) for f in snapshot.advisories],
        }
    else:
        waivers_payload = {"error": [(f.code, f.pointer, f.message) for f in snapshot]}
    criterion = (
        None
        if plan.criterion is None
        else {
            "target": str(plan.criterion.target),
            "thresholds": sorted(
                (item.metric, threshold_number(item.minimum_percent))
                for item in plan.criterion.thresholds
            ),
            "tests": None if plan.criterion.tests is None else sorted(plan.criterion.tests),
        }
    )
    return coverage_digest({"waivers": waivers_payload, "criterion": criterion})


def _evaluate(plan: CoverageTargetPlan, coverage_record: CoverageRecord) -> CoverageRecord:
    """Evaluate the Coverage Record; Waiver Set loads unless ``--no-waivers``."""
    snapshot = _load_waivers_snapshot(plan)
    if not isinstance(snapshot, WaiverSet):
        evaluation: dict[str, object] = dict(coverage_record.evaluation)
        evaluation.update(
            status="blocked",
            thresholds={
                item.metric: threshold_number(item.minimum_percent)
                for item in plan.criterion.thresholds
            }
            if plan.criterion is not None
            else {},
            diagnostics=[
                {"code": finding.code, "pointer": finding.pointer, "message": finding.message}
                for finding in snapshot
            ],
        )
        return replace(
            coverage_record,
            evaluation=freeze_coverage_mapping(evaluation),
            findings=(*coverage_record.findings, *snapshot),
        )
    evaluated = evaluate_coverage_record(coverage_record, plan.criterion, snapshot)
    return replace(evaluated, findings=(*evaluated.findings, *snapshot.advisories))


def _transaction_error(
    plan, root, result, exc, coverage_record, *, coverage_record_published: bool
) -> CoverageTargetOutcome:
    detail = {
        "target": plan.handle.selector,
        "passed": None,
        "simulation": "not_run",
        "collection": "infrastructure_error",
        "evaluation": "not_requested" if plan.criterion is None else "blocked",
        "error": str(exc),
        "abort_remaining": True,
    }
    if isinstance(exc, CoverageRecordValidationError):
        detail["findings"] = [
            {"code": f.code, "pointer": f.pointer, "message": f.message} for f in exc.findings
        ]
    if result is not None:
        observed = _has_completed_run(result)
        detail.update(
            passed=(
                all(run.simulation_verdict == "pass" for run in result.runs) if observed else None
            ),
            tests=[coverage_test_projection(run) for run in result.runs],
            simulation=_simulation_status(result) if observed else "not_run",
        )
        if (
            coverage_record_published
            and coverage_record is not None
            and not result.infrastructure_error
        ):
            if coverage_record.collection["status"] != "collector_error":
                detail["collection"] = coverage_record.collection["status"]
            detail["evaluation"] = coverage_record.evaluation["status"]
    if coverage_record_published and coverage_record is not None:
        detail["coverage_metrics"] = coverage_metrics(coverage_record)
    return CoverageTargetOutcome(
        plan.handle.selector, 2, root / "coverage.json", freeze_coverage_mapping(detail), True
    )


def _has_completed_run(result: CoverageCollectionResult) -> bool:
    return any(
        run.attributes.get("execution") not in {"not_completed", "not_run", "blocked_by_build"}
        for run in result.runs
    )


def _has_design_abort(result: CoverageCollectionResult) -> bool:
    return any(run.attributes.get("failure_kind") == "missing_input" for run in result.runs)


def _coverage_exit_code(
    result: CoverageCollectionResult, evaluation: object, passed: bool | None
) -> int:
    """Exit reflects simulation and collection trust; a threshold miss is recorded, not exited."""
    if _has_design_abort(result):
        return 1
    if result.status != "complete" or evaluation == "blocked":
        return 2
    return 1 if not passed else 0


def _collection_metadata(result: CoverageCollectionResult) -> Mapping[str, FrozenJson]:
    status = "incomplete" if _has_design_abort(result) else result.status
    return freeze_coverage_mapping(
        {
            "status": "incompatible"
            if result.native_format.compatibility == "incompatible"
            else status,
            "merge": {"status": result.merge.status, "artifact": result.merge.artifact},
            "diagnostics": [
                {"code": f.code, "pointer": f.pointer, "message": f.message}
                for f in result.findings
                if f.severity == "error"
            ],
        }
    )


def _ungated_evaluation() -> Mapping[str, FrozenJson]:
    return freeze_coverage_mapping(
        {
            "status": "not_requested",
            "criterion_fingerprint": None,
            "suite": {"status": "not_evaluated"},
            "thresholds": {},
            "metrics": [],
            "diagnostics": [],
        }
    )


def project_coverage_abort(
    plan: CoverageTargetPlan, result: CoverageCollectionResult
) -> CoverageTargetOutcome:
    """Project an aborted collection in memory without publishing ``coverage.json``."""
    assert plan.invocation_dir is not None
    coverage_record = _evaluate(plan, _coverage_record(plan, result))
    observed = _has_completed_run(result)
    passed = all(run.simulation_verdict == "pass" for run in result.runs) if observed else None
    detail = _simulation_projection(plan, coverage_record, result, passed, published=False)
    return CoverageTargetOutcome(
        plan.handle.selector,
        2,
        plan.invocation_dir / "coverage.json",
        freeze_coverage_mapping(detail),
        abort_remaining=True,
    )


def _simulation_projection(
    plan: CoverageTargetPlan,
    coverage_record: CoverageRecord,
    result: CoverageCollectionResult,
    passed: bool | None,
    *,
    published: bool = True,
) -> dict[str, object]:
    tests = [coverage_test_projection(run) for run in result.runs]
    document: dict[str, object] = {
        "flow": "sim",
        "mode": "simulate",
        "timestamp": utc_now_rfc3339(),
        "complete": True,
        "target": plan.handle.selector,
        "target_identity": plan.handle.identity,
        "tb_top": plan.collection_request.target.toplevel if plan.collection_request else "",
        "eda_tool": "verilator",
        "passed": passed,
        "simulation": _simulation_status(result) if passed is not None else "not_run",
        "abort_remaining": result.infrastructure_error,
        "tests": tests,
        "test_runs": coverage_test_run_rows(plan.test_runs, result.runs),
        "collection": _public_collection_status(coverage_record, result),
        "evaluation": coverage_record.evaluation["status"],
        "coverage_metrics": coverage_metrics(coverage_record),
    }
    if published:
        document["coverage_record"] = "coverage.json"
    infrastructure_error = next(
        (finding.message for finding in result.findings if finding.severity == "error"), ""
    )
    errors = [str(item["error_tail"]) for item in tests if item.get("error_tail")]
    if result.infrastructure_error and infrastructure_error:
        document["error"] = infrastructure_error
    elif errors:
        document["error"] = errors[0]
    return document


def _public_collection_status(
    coverage_record: CoverageRecord, result: CoverageCollectionResult
) -> object:
    if result.infrastructure_error:
        return "infrastructure_error"
    return coverage_record.collection["status"]


def coverage_test_projection(run: CoverageRun) -> dict[str, object]:
    """One per-run row: the bare Test, its Test Run, Test Variant, seed and verdict."""
    entry: dict[str, object] = {
        "name": run.test,
        "test_run": run.test_run,
        "variant": run.variant,
        "seed": run.seed,
        "fingerprint": run.fingerprint,
        "verdict": run.simulation_verdict,
        "passed": run.simulation_verdict == "pass",
        "collection": run.collection,
    }
    for attribute in (
        "execution",
        "termination",
        "failure_kind",
        "error_tail",
        "simulator_returncode",
        "cycle_count",
    ):
        value = run.attributes.get(attribute)
        if (isinstance(value, str) and value) or (
            attribute in {"simulator_returncode", "cycle_count"} and isinstance(value, int)
        ):
            entry[attribute] = value
    custom_metrics = run.attributes.get("custom_metrics")
    if isinstance(custom_metrics, Mapping) and custom_metrics:
        entry["custom_metrics"] = coverage_mapping_document(custom_metrics)
    pre_sim = run.attributes.get("pre_sim")
    if isinstance(pre_sim, Mapping):
        projected = {
            key: value
            for key, value in pre_sim.items()
            if key not in {"stdout_tail", "stderr_tail"}
        }
        entry["pre_sim"] = projected
        if projected.get("status") != "passed":
            status = projected.get("status")
            assert status in {"failed", "timed_out", "spawn_error"}
            detail = str(projected.get("detail") or "").strip()
            entry["error_tail"] = pre_sim_failure_message(cast(PreSimStatus, status), detail)
    return entry


def _simulation_status(result: CoverageCollectionResult) -> str:
    if any(
        isinstance(run.attributes.get("termination"), str)
        and run.attributes.get("termination") != "completed"
        for run in result.runs
    ):
        return "aborted"
    verdicts = {run.simulation_verdict for run in result.runs}
    for verdict in ("elab_error", "fail", "timeout", "inconclusive", "pass"):
        if verdict in verdicts:
            return verdict
    return "not_run"
