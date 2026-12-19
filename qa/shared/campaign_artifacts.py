"""Read a Target's ``simulation.json`` v5 Simulation Record for standalone QA validators.

Booley 0.6 keeps a Simulation Record in one file per Target:
``targets/<Target>/simulation.json`` (``booley.simulation-projection/v5``), whose
``checkpoint`` (``booley.simulation-checkpoint/v2``) holds the frozen plan in its
top-level fields and each work item's state, active attempt and result in
``work_item_states``. Attempt directories stay under
``targets/<Target>/record/work-items/``.

Keep this helper standard-library-only so retained evidence can be checked
without installing the Booley build under test.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import cast

PROJECTION_SCHEMA = "booley.simulation-projection/v5"
CHECKPOINT_SCHEMA = "booley.simulation-checkpoint/v2"

#: Older-Booley refusal table: documents Booley 0.6 no longer writes or reads.
_OLDER_FORMATS = {
    "booley.simulation-projection/v4": "a Booley 0.5 simulation.json",
    "booley.simulation-record-manifest/v1": "a retired record/manifest.json",
    "booley.simulation-record-summary/v1": "a retired record/summary.json",
    "booley.simulation-result/v5": "a retired work-item result.json",
    "booley.simulation-attempt/v2": "a retired attempt.json",
}
_OLDER_BACKLINK = "simulation_record_manifest"

#: The checkpoint's top-level fields that make up the frozen plan; Booley digests exactly these.
_PLAN_FIELDS = (
    "$schema",
    "simulation_record_id",
    "created_at",
    "origin",
    "target",
    "workload",
    "required_suite",
    "build_variants",
    "planning_disclosures",
    "prerequisites",
    "work_items",
    "fingerprints",
)

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_WORK_ITEM_ID = re.compile(r"item:(\d+):([0-9a-f]{16})")
#: One path component, as Booley names attempt directories.
_ATTEMPT_ID = re.compile(r"[^\s/\\\x00](?:[^/\\\x00]*[^\s/\\\x00])?")


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _object(value: object, message: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(message)
    return cast("dict[str, object]", value)


def _refuse_older(path: Path, document: dict[str, object]) -> None:
    schema = document.get("$schema")
    label = _OLDER_FORMATS.get(schema) if isinstance(schema, str) else None
    if label is None and _OLDER_BACKLINK in document:
        label = _OLDER_FORMATS["booley.simulation-projection/v4"]
    if label is not None:
        raise ValueError(
            f"{path}: {label} was written by an older Booley; "
            "pass a Target's simulation.json from Booley 0.6 or later"
        )


def load_simulation_json(path: Path) -> tuple[dict[str, object], dict[str, object], bytes]:
    """Return the projection, its checkpoint and the raw bytes of a v5 ``simulation.json``."""
    raw = path.read_bytes()
    projection = _object(json.loads(raw), f"{path}: expected a JSON object")
    _refuse_older(path, projection)
    _need(
        projection.get("$schema") == PROJECTION_SCHEMA, f"{path}: not a Booley 0.6 simulation.json"
    )
    _need(isinstance(projection.get("complete"), bool), f"{path}: complete flag is invalid")
    checkpoint = _object(
        projection.get("checkpoint"),
        f"{path}: simulation.json has no Simulation Record checkpoint",
    )
    _need(
        checkpoint.get("$schema") == CHECKPOINT_SCHEMA,
        f"{path}: checkpoint schema is not supported",
    )
    for key in ("work_items", "work_item_states"):
        items = checkpoint.get(key)
        _need(
            isinstance(items, list) and all(isinstance(item, dict) for item in items),
            f"{path}: checkpoint work items are invalid",
        )
    planned_ids = [
        item.get("work_item_id")
        for item in cast("list[dict[str, object]]", checkpoint["work_items"])
    ]
    state_ids = [
        item.get("work_item_id")
        for item in cast("list[dict[str, object]]", checkpoint["work_item_states"])
    ]
    _need(planned_ids == state_ids, f"{path}: checkpoint work item states disagree with the plan")
    record_id = projection.get("simulation_record_id")
    _need(
        isinstance(record_id, str) and bool(record_id),
        f"{path}: Simulation Record identity is invalid",
    )
    _need(
        checkpoint.get("simulation_record_id") == record_id,
        f"{path}: simulation.json names a different Simulation Record than its checkpoint",
    )
    digest = checkpoint.get("manifest_sha256")
    _need(
        isinstance(digest, str) and _DIGEST.fullmatch(digest) is not None,
        f"{path}: checkpoint manifest digest is invalid",
    )
    return projection, checkpoint, raw


def work_items(checkpoint: dict[str, object]) -> list[dict[str, object]]:
    """Return each work item of a loaded checkpoint joined with its run state."""
    planned = cast("list[dict[str, object]]", checkpoint["work_items"])
    states = cast("list[dict[str, object]]", checkpoint["work_item_states"])
    return [item | state for item, state in zip(planned, states, strict=True)]


def frozen_manifest(checkpoint: dict[str, object]) -> dict[str, object]:
    """Return the checkpoint's frozen plan and its digest, without run state."""
    keep = (*_PLAN_FIELDS, "manifest_sha256")
    return {key: value for key, value in checkpoint.items() if key in keep}


def manifest_digest(checkpoint: dict[str, object]) -> str:
    """Return the digest Booley records as ``manifest_sha256`` for this checkpoint's frozen plan."""
    plan = {key: value for key, value in checkpoint.items() if key in _PLAN_FIELDS}
    return canonical_sha256(plan)


def canonical(value: object) -> bytes:
    """Encode *value* as sorted compact JSON, so ``1`` and ``true`` compare unequal."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def canonical_sha256(value: object) -> str:
    """Return the SHA-256 of ``canonical(value)`` as ``sha256:<hex>``."""
    return "sha256:" + hashlib.sha256(canonical(value)).hexdigest()


def attempt_directory(
    simulation_path: Path, work_item: dict[str, object], attempt: dict[str, object]
) -> Path:
    """Return the attempt directory of *attempt* beside *simulation_path*."""
    match = _WORK_ITEM_ID.fullmatch(str(work_item.get("work_item_id")))
    if match is None:
        raise ValueError("work item identity is invalid")
    ordinal, attempt_id = attempt.get("attempt_ordinal"), attempt.get("attempt_id")
    _need(
        type(ordinal) is int
        and 1 <= ordinal <= 9_999
        and isinstance(attempt_id, str)
        and _ATTEMPT_ID.fullmatch(attempt_id) is not None,
        "attempt identity is invalid",
    )
    item_directory = f"{int(match.group(1)) + 1:04d}-{match.group(2)}"
    return (
        simulation_path.parent
        / "record"
        / "work-items"
        / item_directory
        / "attempts"
        / f"{ordinal:04d}-{attempt_id}"
    )
