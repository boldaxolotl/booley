"""Authenticate the enclosing Simulation Record that owns a Coverage Record reference."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import cast

from booley.flows.sim import record
from booley.flows.sim.coverage_reference import (
    CoverageRecordReferenceError,
    ResolvedCoverageRecord,
)
from booley.flows.sim.record import (
    SimulationRecordIntegrityError,
    SimulationRecordManifestView,
    SimulationRecordWorkItemError,
    SimulationRecordWorkItemEvidence,
)
from booley.flows.sim.record_layout import RECORD_DIRECTORY


def authenticate_coverage_record_owner(
    resolved: ResolvedCoverageRecord,
) -> SimulationRecordWorkItemEvidence:
    """Authenticate the enclosing Simulation manifest, result, and nested evidence."""
    document = resolved.reference.document
    nested = cast(Mapping[str, object], document["coverage_record"])
    manifest_path = resolved.reference_path.parent / RECORD_DIRECTORY / "manifest.json"
    try:
        authenticated = record.authenticate_work_item(
            manifest_path, cast(str, document["simulation_work_item_id"])
        )
    except SimulationRecordWorkItemError as exc:
        raise CoverageRecordReferenceError(
            "reference has no exact enclosing Simulation result"
        ) from exc
    except SimulationRecordIntegrityError as exc:
        raise CoverageRecordReferenceError(
            "enclosing Simulation Record cannot be authenticated"
        ) from exc
    manifest = authenticated.manifest
    view = SimulationRecordManifestView(manifest)
    result = authenticated.result
    evidence = cast(tuple[Mapping[str, object], ...], result.document["evidence"])
    try:
        # The result decoder checks only the document boundary (#1744).
        nested_evidence = [
            (item["bytes"], item["sha256"], Path(cast(str, item["path"])).parts)
            for item in evidence
            if item["kind"] == "coverage_record_manifest"
        ]
    except (KeyError, TypeError) as exc:
        raise CoverageRecordReferenceError(
            "enclosing Simulation result evidence is malformed"
        ) from exc
    if (
        view.simulation_record_id != document["simulation_record_id"]
        or authenticated.manifest_sha256 != document["simulation_manifest_sha256"]
        or view.target.selector != cast(Mapping[str, str], document["target"])["selector"]
        or view.target.identity != cast(Mapping[str, str], document["target"])["identity"]
        or result.document["attempt_id"] != document["simulation_attempt_id"]
        or result.document["producer_invocation_id"] != document["producer_invocation_id"]
        or nested_evidence
        != [(nested["bytes"], nested["sha256"], Path(cast(str, nested["path"])).parts[5:])]
    ):
        raise CoverageRecordReferenceError("enclosing Simulation Record disagrees with reference")
    return authenticated


__all__ = ["authenticate_coverage_record_owner"]
