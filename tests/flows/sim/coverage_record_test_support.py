"""Shared helpers for hostile persisted Coverage Record fixtures."""

from __future__ import annotations

import json
from pathlib import Path

from booley.flows.sim.coverage_policy import rescore_stored_evaluation
from booley.flows.sim.coverage_record import CoverageRecord, DurableTargetIdentity, decode_manifest


def decode_document(document: dict, target: DurableTargetIdentity) -> CoverageRecord:
    """Decode a single-document test Coverage Record and rescore any pass/fail evaluation."""
    return rescore_stored_evaluation(decode_manifest(document, list(document["points"]), target))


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
