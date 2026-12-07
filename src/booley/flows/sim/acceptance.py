"""Publish each Simulation Record outcome's ``simulation.json`` projection."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from booley.flows.sim.coverage_json import content_digest
from booley.flows.sim.coverage_point_query import CoverageRecordMetadata
from booley.flows.sim.coverage_reference import (
    MAX_REFERENCE_BYTES,
    encode_coverage_record_reference,
    open_coverage_record_reference_query,
)
from booley.flows.sim.coverage_reference_owner import authenticate_coverage_record_owner
from booley.flows.sim.record import (
    SIMULATION_PROJECTION_SCHEMA,
    OutcomeObservation,
    SimulationRecordOutcome,
    SimulationRecordOutcomeView,
    build_artifact_reference,
    encode_artifact_reference,
    read_existing_checkpoint_payload,
)
from booley.flows.sim.record.codec import MANIFEST_MAX_BYTES, SimulationRecordIntegrityError
from booley.flows.sim.record.model import ExecutionObservation
from booley.flows.sim.record.test_run_files import simulation_record_test_run_files
from booley.flows.sim.record.test_run_report import evidence_test_run_rows
from booley.flows.sim.record_reports import write_compatibility_projection


class AcceptanceRecordingError(RuntimeError):
    """A Simulation Record projection could not be published."""


@dataclass(frozen=True, slots=True)
class _PublicCoverage:
    """One outcome's public ``coverage.json``: authenticated, with its canonical bytes' digest."""

    path: Path
    metadata: CoverageRecordMetadata
    size: int
    sha256: str


def publish_simulation_record_projections(outcomes: tuple[object, ...]) -> None:
    """Write each outcome's ``simulation.json`` projection next to its Target's record."""
    for item in outcomes:
        if not isinstance(item, SimulationRecordOutcome):
            raise TypeError("invalid Simulation Record outcome")
        projection = _simulation_record_projection(item)
        view = SimulationRecordOutcomeView(item)
        write_compatibility_projection(
            view.simulation_report_path, projection, acceptance_committed=item.complete
        )


def _simulation_record_projection(outcome: SimulationRecordOutcome) -> dict[str, object]:
    view = SimulationRecordOutcomeView(outcome)
    target = view.target
    simulation_record_id = view.simulation_record_id
    target_directory = view.target_root
    test_runs = [
        {
            key: value
            for key, value in row.items()
            if key not in {"functional_failure", "failure_execution"}
        }
        for row in evidence_test_run_rows(outcome)
    ]
    projection = {
        "$schema": SIMULATION_PROJECTION_SCHEMA,
        "flow": "sim",
        "mode": "simulate",
        "target": target.selector,
        "target_identity": target.identity,
        "passed": outcome.aggregate_grade == "pass",
        "inconclusive": outcome.aggregate_grade == "inconclusive",
        "tests": _simulation_record_test_projections(outcome, test_runs, target_directory),
        "test_runs": test_runs,
        "simulation_record_id": simulation_record_id,
        "simulation_record_manifest": _artifact_document(
            outcome.manifest_path,
            base=target_directory,
            kind="simulation_record_manifest",
            owner=simulation_record_id,
            maximum=MANIFEST_MAX_BYTES,
        ),
    }
    if view.coverage_reference is not None:
        projection.update(
            _coverage_projection_fields(outcome, target_directory, simulation_record_id)
        )
    checkpoint = read_existing_checkpoint_payload(
        view.simulation_report_path,
        simulation_record_id=simulation_record_id,
        manifest_sha256=str(outcome.acceptance_facts.document["manifest_sha256"]),
    )
    if checkpoint is not None:
        checkpoint["coverage_reference"] = projection.get("coverage_record")
        projection["checkpoint"] = checkpoint
    return projection


def _simulation_record_test_projections(
    outcome: SimulationRecordOutcome, test_runs: list[dict[str, object]], target_directory: Path
) -> list[dict[str, object]]:
    """One row per observation, with the Test Run it observed.

    *test_runs* is aligned with the observations. Each row names the Test
    Run's ``log`` and ``trace`` files relative to *target_directory* (the
    directory of ``simulation.json``), ``None`` where a file does not exist.
    They stay out of the ``test_runs`` rows, which rerun matching reads.
    """
    files = simulation_record_test_run_files(outcome)
    view = SimulationRecordOutcomeView(outcome)
    return [
        {
            "name": observation.test or "default",
            **_test_run_fields(run),
            "passed": observation.passed,
            "cycles": observation.cycle_count,
            "sva_errors": observation.assertion_count,
            "timed_out": observation.execution is ExecutionObservation.TIMEOUT,
            "execution": observation.execution.value,
            "failure_kind": observation.failure_class.value if observation.failure_class else "",
            "error_tail": _observation_error_tail(observation),
            **found.relative_to(target_directory),
        }
        for observation, run, found in zip(view.observations, test_runs, files, strict=True)
    ]


def _test_run_fields(run: Mapping[str, object]) -> dict[str, object]:
    """What a per-Test row says about its Test Run (the coverage rows' keys)."""
    return {
        "test_run": run["name"],
        "variant": run["variant"],
        "seed": run["seed"],
        "fingerprint": run["fingerprint"],
    }


def _observation_error_tail(observation: OutcomeObservation) -> str:
    reason = observation.reason
    if reason is None:
        raise SimulationRecordIntegrityError(
            "Simulation Record observation detail must contain a string reason"
        )
    if observation.passed:
        return ""
    return reason


def _coverage_projection_fields(
    outcome: SimulationRecordOutcome, target_directory: Path, simulation_record_id: str
) -> dict[str, object]:
    public = _resolve_facts_coverage(outcome)
    coverage = public.metadata
    return {
        "coverage_record": _artifact_document(
            public.path,
            base=target_directory,
            kind="coverage_record_reference",
            owner=simulation_record_id,
            maximum=MAX_REFERENCE_BYTES,
        ),
        "collection": coverage.collection["status"],
        "evaluation": coverage.evaluation["status"],
    }


def _artifact_document(
    path: Path, *, base: Path, kind: str, owner: str, maximum: int
) -> dict[str, object]:
    reference = build_artifact_reference(
        path, base_name="origin_target", base=base, kind=kind, owner=owner, maximum=maximum
    )
    return encode_artifact_reference(reference)


def _resolve_facts_coverage(outcome: SimulationRecordOutcome) -> _PublicCoverage:
    """Resolve the record's public ``coverage.json`` against its Acceptance Facts."""
    view = SimulationRecordOutcomeView(outcome)
    public_path = view.coverage_report_path
    reference = view.coverage_reference
    facts = outcome.acceptance_facts.document
    bound = facts["coverage_reference"]
    if not isinstance(bound, Mapping) or reference is None:
        raise AcceptanceRecordingError("coverage acceptance facts omit their public reference")
    document = bound["document"]
    evidence = bound["reference"]
    if not isinstance(document, Mapping) or not isinstance(evidence, Mapping):
        raise AcceptanceRecordingError("coverage acceptance reference is malformed")
    with open_coverage_record_reference_query(public_path) as resolved:
        raw = encode_coverage_record_reference(resolved.reference)
        digest = content_digest(raw)
        invocation = outcome.manifest_path.parents[3]
        expected_path = public_path.relative_to(invocation).as_posix()
        if (
            resolved.reference.document != document
            or reference.document != document
            or evidence["path"] != expected_path
            or evidence["bytes"] != len(raw)
            or evidence["sha256"] != digest
            or evidence["owner"] != facts["campaign_id"]
        ):
            raise AcceptanceRecordingError(
                "public Coverage Record reference disagrees with Acceptance Facts"
            )
        authenticate_coverage_record_owner(resolved, require_complete=False)
        metadata = resolved.query.metadata
    return _PublicCoverage(public_path, metadata, len(raw), digest)


__all__ = ["publish_simulation_record_projections"]
