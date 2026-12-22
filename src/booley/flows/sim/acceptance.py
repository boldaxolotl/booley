"""Publish each Simulation Record outcome's ``simulation.json`` projection."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from booley.flows.sim.coverage_json import content_digest
from booley.flows.sim.coverage_point_query_contract import CoverageRecordMetadata
from booley.flows.sim.coverage_reference import (
    MAX_REFERENCE_BYTES,
    CoverageRecordReference,
    encode_coverage_record_reference,
    open_coverage_record_reference_query,
)
from booley.flows.sim.coverage_reference_owner import authenticate_coverage_record_owner
from booley.flows.sim.record import (
    SIMULATION_PROJECTION_SCHEMA,
    SimulationRecordObservation,
    SimulationRecordOutcome,
    build_artifact_reference,
    encode_artifact_reference,
    read_existing_checkpoint_payload,
)
from booley.flows.sim.record.codec import SimulationRecordIntegrityError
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
        write_compatibility_projection(
            item.simulation_report_path, projection, acceptance_committed=item.complete
        )


def _simulation_record_projection(outcome: SimulationRecordOutcome) -> dict[str, object]:
    target = outcome.target
    simulation_record_id = outcome.simulation_record_id
    target_directory = outcome.target_root
    test_runs = [
        {
            key: value
            for key, value in row.items()
            if key not in {"functional_failure", "failure_execution"}
        }
        for row in evidence_test_run_rows(
            outcome.manifest, outcome.observations, manifest_sha256=outcome.manifest_sha256
        )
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
    }
    if outcome.coverage_reference is not None:
        projection.update(
            _coverage_projection_fields(outcome, outcome.coverage_reference, simulation_record_id)
        )
    checkpoint = read_existing_checkpoint_payload(
        outcome.simulation_report_path,
        simulation_record_id=simulation_record_id,
        manifest_sha256=outcome.manifest_sha256,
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
    files = simulation_record_test_run_files(
        target_directory, outcome.observations, outcome.consumed_results
    )
    return [
        {
            "name": observation.test or "default",
            **_test_run_fields(run),
            "passed": observation.passed,
            "cycles": observation.cycle_count,
            "sva_errors": _assertion_count(observation),
            "timed_out": observation.execution is ExecutionObservation.TIMEOUT,
            "execution": observation.execution.value,
            "failure_kind": observation.failure_class.value if observation.failure_class else "",
            "error_tail": _observation_error_tail(observation),
            **found.relative_to(target_directory),
        }
        for observation, run, found in zip(outcome.observations, test_runs, files, strict=True)
    ]


def _test_run_fields(run: Mapping[str, object]) -> dict[str, object]:
    """What a per-Test row says about its Test Run (the coverage rows' keys)."""
    return {
        "test_run": run["name"],
        "variant": run["variant"],
        "seed": run["seed"],
        "fingerprint": run["fingerprint"],
    }


def _assertion_count(observation: SimulationRecordObservation) -> int:
    if observation.assertion_count is None:
        raise SimulationRecordIntegrityError("assertion_count must be an integer")
    return observation.assertion_count


def _observation_error_tail(observation: SimulationRecordObservation) -> str:
    reason = observation.reason
    if reason is None:
        raise SimulationRecordIntegrityError(
            "Simulation Record observation detail must contain a string reason"
        )
    if observation.passed:
        return ""
    return reason


def _coverage_projection_fields(
    outcome: SimulationRecordOutcome, reference: CoverageRecordReference, simulation_record_id: str
) -> dict[str, object]:
    public = _resolve_public_coverage(outcome.coverage_report_path, reference)
    coverage = public.metadata
    return {
        "coverage_record": _artifact_document(
            public.path,
            base=outcome.target_root,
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


def _resolve_public_coverage(
    public_path: Path, reference: CoverageRecordReference
) -> _PublicCoverage:
    """Resolve the public ``coverage.json`` and require it to be the outcome's reference."""
    with open_coverage_record_reference_query(public_path) as resolved:
        raw = encode_coverage_record_reference(resolved.reference)
        if raw != encode_coverage_record_reference(reference):
            raise AcceptanceRecordingError(
                "public Coverage Record reference disagrees with the Simulation Record outcome"
            )
        authenticate_coverage_record_owner(resolved, require_complete=False)
        metadata = resolved.query.metadata
    return _PublicCoverage(public_path, metadata, len(raw), content_digest(raw))


__all__ = ["publish_simulation_record_projections"]
