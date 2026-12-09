"""Authenticate the enclosing Simulation Record that owns a Coverage Record reference."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

from booley.flows.sim.coverage_reference import (
    MAX_REFERENCE_BYTES,
    CoverageRecordReference,
    CoverageRecordReferenceError,
)
from booley.flows.sim.record import (
    ArtifactReferenceError,
    CheckpointRecovery,
    SimulationRecordIntegrityError,
    SimulationRecordManifest,
    SimulationRecordManifestView,
    checkpoint_manifest,
    recover_simulation_checkpoint,
    resolve_artifact_reference,
)


@dataclass(frozen=True, slots=True)
class AuthenticatedCoverageOwner:
    """Authenticated sibling ``simulation.json`` checkpoint owning a Coverage Record."""

    simulation_path: Path
    recovery: CheckpointRecovery
    manifest: SimulationRecordManifest
    work_item_id: str
    result: Mapping[str, object]


class _ReferenceEnvelope(Protocol):
    @property
    def reference(self) -> CoverageRecordReference: ...
    @property
    def reference_path(self) -> Path: ...


def _verify_complete_checkpoint(
    resolved: _ReferenceEnvelope, recovery: CheckpointRecovery, owner: str
) -> None:
    if not recovery.complete or recovery.coverage_reference is None:
        raise CoverageRecordReferenceError("enclosing Simulation Record cannot be authenticated")
    try:
        artifact = resolve_artifact_reference(
            recovery.coverage_reference,
            bases={"origin_target": resolved.reference_path.parent},
            expected_kind="coverage_record_reference",
            expected_owner=owner,
            maximum=MAX_REFERENCE_BYTES,
        )
    except ArtifactReferenceError as exc:
        raise CoverageRecordReferenceError(
            "enclosing Simulation Record cannot be authenticated"
        ) from exc
    if artifact.path != resolved.reference_path:
        raise CoverageRecordReferenceError("enclosing Simulation Record disagrees with reference")


def _extract_nested_evidence(
    result: Mapping[str, object],
) -> list[tuple[object, object, tuple[str, ...]]]:
    evidence = result.get("evidence")
    if not isinstance(evidence, list | tuple):
        raise CoverageRecordReferenceError("enclosing Simulation result evidence is malformed")
    try:
        return [
            (item["bytes"], item["sha256"], Path(cast(str, item["path"])).parts)
            for item in evidence
            if item["kind"] == "coverage_record_manifest"
        ]
    except (KeyError, TypeError) as exc:
        raise CoverageRecordReferenceError(
            "enclosing Simulation result evidence is malformed"
        ) from exc


def authenticate_coverage_record_owner(
    resolved: _ReferenceEnvelope, *, require_complete: bool = True
) -> AuthenticatedCoverageOwner:
    """Authenticate the sibling ``simulation.json`` checkpoint, result, and nested evidence."""
    document = resolved.reference.document
    nested = cast(Mapping[str, object], document["coverage_record"])
    simulation_path = resolved.reference_path.parent / "simulation.json"
    try:
        recovery = recover_simulation_checkpoint(simulation_path)
        manifest = checkpoint_manifest(recovery)
    except (SimulationRecordIntegrityError, KeyError, TypeError) as exc:
        raise CoverageRecordReferenceError(
            "enclosing Simulation Record cannot be authenticated"
        ) from exc
    owner = str(document["simulation_record_id"])
    if require_complete:
        _verify_complete_checkpoint(resolved, recovery, owner)
    work_item_id = cast(str, document["simulation_work_item_id"])
    matched = [
        item
        for item in recovery.items
        if item.work_item_id == work_item_id
        and item.state == "complete"
        and item.result is not None
    ]
    if len(matched) != 1 or matched[0].result is None:
        raise CoverageRecordReferenceError("reference has no exact enclosing Simulation result")
    result = matched[0].result
    nested_evidence = _extract_nested_evidence(result)
    try:
        view = SimulationRecordManifestView(manifest)
        disagrees = (
            view.simulation_record_id != document["simulation_record_id"]
            or recovery.manifest_sha256 != document["simulation_manifest_sha256"]
            or view.target.selector != cast(Mapping[str, str], document["target"])["selector"]
            or view.target.identity != cast(Mapping[str, str], document["target"])["identity"]
            or result.get("attempt_id") != document["simulation_attempt_id"]
            or result.get("producer_invocation_id") != document["producer_invocation_id"]
            or nested_evidence
            != [(nested["bytes"], nested["sha256"], Path(cast(str, nested["path"])).parts[5:])]
        )
    except (SimulationRecordIntegrityError, KeyError, TypeError) as exc:
        raise CoverageRecordReferenceError(
            "enclosing Simulation Record cannot be authenticated"
        ) from exc
    if disagrees:
        raise CoverageRecordReferenceError("enclosing Simulation Record disagrees with reference")
    return AuthenticatedCoverageOwner(simulation_path, recovery, manifest, work_item_id, result)


__all__ = ["AuthenticatedCoverageOwner", "authenticate_coverage_record_owner"]
