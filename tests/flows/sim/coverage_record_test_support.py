"""Shared helpers for hostile persisted Coverage Record fixtures."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from booley.flows.sim.coverage_json import freeze_coverage_mapping
from booley.flows.sim.coverage_point_query_contract import CoverageRecordMetadata
from booley.flows.sim.coverage_policy import rescore_stored_evaluation
from booley.flows.sim.coverage_record import (
    CoveragePoint,
    CoveragePointIdentity,
    CoverageRecord,
    CoverageRollup,
    DurableTargetIdentity,
    decode_manifest,
    derive_coverage_rollups,
)


def record_from_metadata(
    meta: CoverageRecordMetadata,
    *,
    points: tuple[CoveragePoint, ...] = (),
    rollups: tuple[CoverageRollup, ...] | None = None,
) -> CoverageRecord:
    """Build an in-memory ``CoverageRecord`` from ``CoverageRecordMetadata`` for test setup."""
    return CoverageRecord(
        coverage_record_id=meta.coverage_record_id,
        invocation=meta.invocation,
        target=meta.target,
        collector=meta.collector,
        build=meta.build,
        coverage_window=meta.coverage_window,
        fingerprints=meta.fingerprints,
        source_closure=meta.source_closure,
        declared_tests=meta.declared_tests,
        selected_tests=meta.selected_tests,
        runs=meta.runs,
        artifacts=meta.artifacts,
        normalization=meta.normalization,
        points=points,
        rollups=meta.rollups if rollups is None else rollups,
        collection=meta.collection,
        findings=meta.findings,
        evaluation=meta.evaluation,
    )


def _test_point(document: Mapping[str, Any]) -> CoveragePoint:
    identity = document["identity"]
    hits = document["hits_by_run"]
    return CoveragePoint(
        id=str(document["id"]),
        identity=CoveragePointIdentity(
            metric=str(identity["metric"]),
            location=freeze_coverage_mapping(identity["location"]),
            hierarchy=str(identity["hierarchy"]),
            subject=freeze_coverage_mapping(identity["subject"]),
            collector=freeze_coverage_mapping(identity["collector"]),
        ),
        hits_by_run=MappingProxyType(
            {str(run_id): int(hits[run_id]) for run_id in sorted(hits, key=str)}
        ),
        disposition=freeze_coverage_mapping(document["disposition"]),
    )


def decode_document(document: dict[str, Any], target: DurableTargetIdentity) -> CoverageRecord:
    """Decode a single-document test Coverage Record and rescore any pass/fail evaluation."""
    record = decode_manifest(document, target)
    points = tuple(_test_point(point) for point in document.get("points", ()))
    rollups = derive_coverage_rollups(points) if record.collection["status"] == "complete" else ()
    return rescore_stored_evaluation(replace(record, points=points, rollups=rollups))


def rewrite_manifest_as_v4(manifest: dict) -> None:
    """Turn a freshly published manifest into what Booley 0.3.0 wrote (v4).

    Runs named a bare Test, with no Test Run identity.
    """
    manifest["$schema"] = "booley.coverage-campaign/v4"
    for run in manifest["tests"]["runs"]:
        for field in ("test_run", "variant", "seed", "fingerprint"):
            del run[field]


def corrupt_coverage_record_with_invalid_thresholds(
    coverage_record_path: Path, *, threshold_key: str = "run:reset"
) -> None:
    """Rewrite one Coverage Record manifest with invalid threshold-key validation findings."""
    manifest = json.loads(coverage_record_path.read_text(encoding="utf-8"))
    manifest["evaluation"]["thresholds"] = {
        threshold_key: "invalid",
        "extra_bad_metric": "invalid",
    }
    coverage_record_path.write_text(
        json.dumps(manifest, sort_keys=True, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
