"""Read-only authenticated observations of durable Simulation Record storage."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from booley.flows.sim.record_layout import RECORD_DIRECTORY, refuse_older_manifest_path

from .codec import SimulationRecordIntegrityError
from .model import SimulationRecordManifest, SimulationResult
from .planning import manifest_digest
from .store import SimulationRecordStore, collect_pre_sim_firings


class SimulationRecordWorkItemError(SimulationRecordIntegrityError):
    """One exact terminal Simulation Record work item could not be selected."""


@dataclass(frozen=True, slots=True)
class SimulationRecordWorkItemEvidence:
    """Immutable evidence read from one terminal Simulation Record work item."""

    manifest_path: Path
    manifest_sha256: str
    manifest: SimulationRecordManifest
    work_item_id: str
    work_item: Mapping[str, object]
    result: SimulationResult


def authenticate_work_item(
    manifest_path: Path, work_item_id: str
) -> SimulationRecordWorkItemEvidence:
    """Return one exact terminal result from an authenticated complete Simulation Record scan."""
    store = _store_for_manifest(manifest_path)
    try:
        manifest = store.load_manifest()
        digest = manifest_digest(manifest)
        recovery = store.scan(manifest, digest)
    except SimulationRecordIntegrityError:
        raise
    except OSError as exc:
        raise SimulationRecordIntegrityError(
            f"cannot inspect Simulation Record storage: {exc}"
        ) from exc
    recovered = tuple(item for item in recovery.items if item.work_item_id == work_item_id)
    if len(recovered) != 1 or recovered[0].result is None:
        raise SimulationRecordWorkItemError(
            f"Simulation Record has no exact terminal work item {work_item_id!r}"
        )
    manifest_items = cast(tuple[Mapping[str, object], ...], manifest.document["work_items"])
    selected = tuple(item for item in manifest_items if item["work_item_id"] == work_item_id)
    if len(selected) != 1:
        raise SimulationRecordWorkItemError(
            f"Simulation Record has no exact manifest work item {work_item_id!r}"
        )
    result = recovered[0].result
    assert result is not None
    return SimulationRecordWorkItemEvidence(
        store.manifest_path, digest, manifest, work_item_id, selected[0], result
    )


def _store_for_manifest(manifest_path: Path) -> SimulationRecordStore:
    canonical = manifest_path.absolute()
    refuse_older_manifest_path(canonical)
    if canonical.name != "manifest.json" or canonical.parent.name != RECORD_DIRECTORY:
        raise SimulationRecordIntegrityError("expected exact record/manifest.json path")
    return SimulationRecordStore(canonical.parent)


__all__ = [
    "SimulationRecordWorkItemError",
    "SimulationRecordWorkItemEvidence",
    "authenticate_work_item",
    "collect_pre_sim_firings",
]
