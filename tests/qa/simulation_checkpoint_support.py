"""Build Target ``simulation.json`` v5 fixtures for the standalone QA validators."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from booley.flows.sim.record.planning import PLAN_FIELDS
from booley.flows.sim.record.projection import (
    SIMULATION_CHECKPOINT_SCHEMA,
    SIMULATION_PROJECTION_SCHEMA,
)
from booley.flows.sim.record_files import canonical_json, document_digest

RECORD_ID = "f47ac10b-58cc-4372-a567-0e02b2c3d479"
#: A digest of the right form only; ``seal`` records the value Booley computes.
MANIFEST_SHA256 = "sha256:" + "a" * 64
V4_PROJECTION_SCHEMA = "booley.simulation-projection/v4"
_ITEM_STATE_KEYS = ("state", "attempt_count", "active_attempt", "result")


def attempt(ordinal: int = 1, attempt_id: str = "first") -> dict[str, object]:
    """Return a checkpoint ``active_attempt`` document."""
    return {
        "attempt_id": attempt_id,
        "attempt_ordinal": ordinal,
        "producer_invocation_id": 1,
        "child_execution_id": "child-1",
        "run_directory": "runs/1",
        "started_at": "2026-12-01T00:00:00Z",
    }


def result(
    ordinal: int = 1, attempt_id: str = "first", *, bundle_id: str | None = None
) -> dict[str, object]:
    """Return a checkpoint work-item ``result`` document."""
    doc: dict[str, object] = {
        "grade": "pass",
        "attempt_id": attempt_id,
        "attempt_ordinal": ordinal,
        "observations": [],
    }
    if bundle_id is not None:
        doc["bundle_id"] = bundle_id
    return doc


def work_item(
    ordinal: int,
    test: str | None = None,
    *,
    kind: str = "simulation",
    state: str = "complete",
    attempt_count: int = 1,
    active_attempt: dict[str, object] | None = None,
    item_result: dict[str, object] | None = None,
) -> dict[str, object]:
    """Return one checkpoint work item selecting *test* (or none for merge items)."""
    return {
        "work_item_id": f"item:{ordinal:04d}:{ordinal:016x}",
        "ordinal": ordinal,
        "kind": kind,
        "selection": {"kind": "named", "names": [] if test is None else [test]},
        "state": state,
        "attempt_count": attempt_count,
        "active_attempt": active_attempt,
        "result": item_result,
    }


def write_simulation_json(
    target_dir: Path,
    work_items: list[dict[str, object]],
    *,
    complete: bool,
    record_id: str = RECORD_ID,
) -> Path:
    """Write a v5 ``simulation.json`` holding *work_items* under *target_dir*."""
    checkpoint = {
        "$schema": SIMULATION_CHECKPOINT_SCHEMA,
        "simulation_record_id": record_id,
        "manifest_sha256": MANIFEST_SHA256,
        "checkout_root": str(target_dir),
        "coverage_reference": None,
        "required_suite": {"names": [name for names in _names(work_items) for name in names]},
        "fingerprints": {"workload_sha256": "sha256:" + "1" * 64},
        "work_items": [
            {k: v for k, v in item.items() if k not in _ITEM_STATE_KEYS} for item in work_items
        ],
        "work_item_states": [
            {k: item[k] for k in ("work_item_id", *_ITEM_STATE_KEYS)} for item in work_items
        ],
    }
    projection = {
        "$schema": SIMULATION_PROJECTION_SCHEMA,
        "flow": "sim",
        "mode": "simulate",
        "simulation_record_id": record_id,
        "complete": complete,
        "checkpoint": checkpoint,
    }
    path = target_dir / "simulation.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_json(projection))
    return path


def _names(work_items: list[dict[str, object]]) -> list[list[str]]:
    return [item["selection"]["names"] for item in work_items]  # type: ignore[index]


def edit_item(
    checkpoint: dict[str, Any], index: int, mutate: Callable[[dict[str, Any]], object]
) -> None:
    """Apply *mutate* to work item *index* as one dict of plan and run state, then split it back."""
    item = checkpoint["work_items"][index] | checkpoint["work_item_states"][index]
    mutate(item)
    checkpoint["work_items"][index] = {k: v for k, v in item.items() if k not in _ITEM_STATE_KEYS}
    checkpoint["work_item_states"][index] = {
        k: v for k, v in item.items() if k in ("work_item_id", *_ITEM_STATE_KEYS)
    }


def rewrite(path: Path, mutate: Callable[[dict[str, Any]], object]) -> None:
    """Apply *mutate* to the JSON document at *path* and write it back canonically."""
    document = json.loads(path.read_bytes())
    mutate(document)
    path.write_bytes(canonical_json(document))


def seal(path: Path) -> Path:
    """Record the manifest digest Booley computes for the frozen workload at *path*."""

    def mutate(document: dict[str, Any]) -> None:
        checkpoint = document["checkpoint"]
        checkpoint["manifest_sha256"] = document_digest(
            {k: v for k, v in checkpoint.items() if k in PLAN_FIELDS}
        )

    rewrite(path, mutate)
    return path


def as_v4(path: Path) -> None:
    """Rewrite *path* as a Booley 0.5 v4 projection with its retired backlink."""

    def mutate(document: dict[str, object]) -> None:
        document["$schema"] = V4_PROJECTION_SCHEMA
        document["simulation_record_manifest"] = {"path": "record/manifest.json"}

    rewrite(path, mutate)
