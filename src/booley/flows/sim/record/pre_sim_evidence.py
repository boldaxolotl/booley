"""Immutable, attempt-owned evidence for actual Pre-Sim Commands firings.

Writing: one canonical document per firing. Reading: the firings that Targets'
``simulation.json`` checkpoints vouch for. The checkpoint names each work item's
attempts and which one a result binds, so collection reads the attempts'
sidecars and no record store document.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path
from typing import TYPE_CHECKING, cast

from booley.core.timefmt import utc_now_rfc3339
from booley.flows.sim.execution.contract import PreSimEvidence
from booley.flows.sim.record_files import read_bounded, record_reference
from booley.flows.sim.record_layout import RECORD_DIRECTORY
from booley.flows.sim.record_reports import report_link_ancestor

from .checkpoint import (
    CheckpointRecovery,
    CheckpointWorkItemRecovery,
    recover_simulation_checkpoint,
)
from .codec import (
    MANIFEST_MAX_BYTES,
    SimulationRecordIntegrityError,
    canonical_json_bytes,
    reads_simulation_record_documents,
)
from .model import FrozenJson, SimulationRecordDocument
from .planning import manifest_digest
from .record_paths import attempt_directories, pre_sim_paths, work_item_directory_name

if TYPE_CHECKING:
    from .model import SimulationRecordManifest

_SCHEMA = "booley.pre-sim-evidence/v2"


@dataclass(frozen=True, slots=True)
class PreSimFiring:
    """Parsed firing with its origin and terminal provenance."""

    target_root: Path
    """The Target's report directory, which holds the firing's Simulation Record."""
    path: Path
    document: Mapping[str, object]
    terminal: bool

    @property
    def key(self) -> tuple[str, str, str, int]:
        return _firing_key(self.document)

    @property
    def simulation_path(self) -> Path:
        """The Simulation projection ``report.json`` names beside the firing's role."""
        return self.target_root / "simulation.json"


@dataclass(frozen=True)
class PreSimFiringRecord(SimulationRecordDocument):
    """Recorded firing facts, without storage provenance."""


def _firing_key(value: Mapping[str, object]) -> tuple[str, str, str, int]:
    return (
        cast(str, value["simulation_record_id"]),
        cast(str, value["work_item_id"]),
        cast(str, value["attempt_id"]),
        cast(int, value["ordinal"]),
    )


def pre_sim_document(evidence: PreSimEvidence) -> dict[str, object]:
    """Normalize an execution result without deriving an exit code from status."""
    return {
        "command_count": len(evidence.commands),
        "test_names": list(evidence.test_names),
        "status": evidence.status,
        "returncode": evidence.returncode,
        "elapsed_s": evidence.elapsed_s,
        "detail": evidence.detail,
        "stdout_tail": evidence.stdout_tail,
        "stderr_tail": evidence.stderr_tail,
    }


def pre_sim_reference(path: Path, raw: bytes, owner: str) -> dict[str, object]:
    return record_reference(Path("pre-sim") / path.name, Path(), raw, "pre_sim_commands", owner)


def encode_pre_sim_firing(
    decoder: PreSimFiringDecoder,
    work_item: Mapping[str, object],
    attempt_id: str,
    producer_invocation_id: int,
    evidence: PreSimEvidence,
    *,
    ordinal: int = 1,
) -> tuple[bytes, tuple[str, str, str, int]]:
    """Encode one firing document and return its canonical bytes and key."""
    document = {
        "$schema": _SCHEMA,
        **decoder.owner(work_item, attempt_id, producer_invocation_id),
        "ordinal": ordinal,
        "recorded_at": utc_now_rfc3339(),
        **pre_sim_document(evidence),
    }
    raw = canonical_json_bytes(document)
    if len(raw) > MANIFEST_MAX_BYTES:
        raise SimulationRecordIntegrityError("Pre-Sim Commands evidence exceeds byte limit")
    return raw, _firing_key(document)


def decode_pre_sim_firing(raw: bytes) -> Mapping[str, object]:
    """Parse one recorded firing and check its schema; its fields are trusted."""
    try:
        value = cast(Mapping[str, FrozenJson], json.loads(raw))
        document = PreSimFiringRecord(value).document
        if document["$schema"] != _SCHEMA:
            raise ValueError(f"unsupported $schema {document['$schema']!r}")
    except (KeyError, TypeError, ValueError) as exc:
        raise SimulationRecordIntegrityError(f"invalid Pre-Sim Commands evidence: {exc}") from exc
    return document


@dataclass(frozen=True)
class PreSimFiringDecoder:
    """Derive firing owners from one immutable manifest's authenticated identity."""

    manifest: SimulationRecordManifest
    manifest_sha256: str = dataclass_field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "manifest_sha256", manifest_digest(self.manifest))

    def owner(
        self, item: Mapping[str, object], attempt_id: object, invocation: object
    ) -> dict[str, object]:
        return {
            "simulation_record_id": self.manifest.document["simulation_record_id"],
            "manifest_sha256": self.manifest_sha256,
            "work_item_id": item["work_item_id"],
            "attempt_id": attempt_id,
            "producer_invocation_id": invocation,
            "target": self.manifest.document["target"],
            "role": item["role"],
            "revision": item["revision"],
        }


def collect_pre_sim_firings(*simulation_reports: Path) -> tuple[PreSimFiring, ...]:
    """Read each Target's Pre-Sim firings from its ``simulation.json``; the only entry that does.

    Deduplicates by full firing identity ``(simulation_record_id, work_item_id,
    attempt_id, ordinal)``.  Each distinct path is read once, in the order given.
    """
    firings: dict[tuple[str, str, str, int], PreSimFiring] = {}
    for path in dict.fromkeys(Path(path).absolute() for path in simulation_reports):
        for firing in _report_firings(path):
            firings[firing.key] = firing
    return tuple(firings.values())


@reads_simulation_record_documents
def _report_firings(report: Path) -> list[PreSimFiring]:
    """The firings of every attempt the checkpoint at *report* counts."""
    if report.name != "simulation.json":
        raise SimulationRecordIntegrityError("expected a Target's simulation.json")
    recovery = recover_simulation_checkpoint(report)
    return [
        firing
        for item in recovery.items
        for firing in _work_item_firings(report.parent, recovery, item)
    ]


def _work_item_firings(
    target_root: Path, recovery: CheckpointRecovery, item: CheckpointWorkItemRecovery
) -> list[PreSimFiring]:
    """One work item's firings; only the attempt its result binds is terminal.

    An attempt is counted in the checkpoint before it can publish a sidecar, so
    directories beyond ``attempt_count`` are not read.
    """
    work_item = target_root / RECORD_DIRECTORY / "work-items"
    attempts = work_item / work_item_directory_name(item.work_item_id) / "attempts"
    # An attempt without sidecars opens no file, so the listing itself must refuse links.
    if report_link_ancestor(attempts) is not None:
        raise SimulationRecordIntegrityError(f"record path contains a link: {attempts}")
    directories = attempt_directories(attempts)
    if len(directories) < item.attempt_count:
        raise SimulationRecordIntegrityError(
            "simulation.json checkpoint counts an attempt with no directory"
        )
    counted = {
        ordinal: (directory, directory.name.removeprefix(f"{ordinal:04d}-"))
        for ordinal, directory in enumerate(directories[: item.attempt_count], start=1)
    }
    bindings: list[Mapping[str, object]] = []
    if item.active_attempt is not None:
        bindings.append(item.active_attempt)
    terminal_ordinal: object = None
    if item.state == "complete":
        result = cast(Mapping[str, object], item.result)
        terminal_ordinal = result["attempt_ordinal"]
        bindings.append(result)
    for binding in bindings:
        bound = counted.get(cast(int, binding["attempt_ordinal"]))
        if bound is None or bound[1] != binding["attempt_id"]:
            raise SimulationRecordIntegrityError(
                "Pre-Sim Commands attempt directory owner disagrees with its "
                "simulation.json checkpoint"
            )
    firings: list[PreSimFiring] = []
    for ordinal, (directory, attempt_id) in counted.items():
        identity = (
            recovery.simulation_record_id,
            recovery.manifest_sha256,
            item.work_item_id,
            attempt_id,
        )
        firings.extend(
            _attempt_firings(target_root, directory, identity, ordinal == terminal_ordinal)
        )
    return firings


def _attempt_firings(
    target_root: Path, directory: Path, identity: tuple[str, str, str, str], terminal: bool
) -> list[PreSimFiring]:
    """Parse one attempt's sidecars and check each against its checkpoint *identity*."""
    firings: list[PreSimFiring] = []
    for ordinal, path in enumerate(pre_sim_paths(directory), start=1):
        raw = read_bounded(path, limit=MANIFEST_MAX_BYTES, error=SimulationRecordIntegrityError)
        document = decode_pre_sim_firing(raw)
        if document["ordinal"] != ordinal or path.name != f"{ordinal:04d}.json":
            raise SimulationRecordIntegrityError("Pre-Sim Commands ordinal disagrees")
        recorded = (
            document["simulation_record_id"],
            document["manifest_sha256"],
            document["work_item_id"],
            document["attempt_id"],
        )
        if recorded != identity:
            raise SimulationRecordIntegrityError(
                "Pre-Sim Commands firing identity disagrees with its simulation.json checkpoint"
            )
        firings.append(PreSimFiring(target_root, path, document, terminal))
    return firings
