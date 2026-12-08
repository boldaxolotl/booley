"""Read the Pre-Sim Commands firings that Targets' ``simulation.json`` checkpoints vouch for.

The checkpoint names each work item's attempts and which one a result binds, so
collection reads the attempts' sidecars and no record store document. It does
not live in :mod:`.pre_sim_evidence`: the checkpoint's import chain loads that
module.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import cast

from booley.flows.sim.record_files import read_bounded
from booley.flows.sim.record_layout import (
    RECORD_DIRECTORY,
    refuse_older_manifest_path,
    refuse_older_target_directory,
)
from booley.flows.sim.record_reports import report_link_ancestor

from .checkpoint import (
    CheckpointRecovery,
    CheckpointWorkItemRecovery,
    checkpoint_manifest,
    recover_simulation_checkpoint,
)
from .codec import (
    MANIFEST_MAX_BYTES,
    SimulationRecordIntegrityError,
    reads_simulation_record_documents,
)
from .pre_sim_evidence import PreSimFiring, decode_pre_sim_firing
from .record_paths import attempt_directories, pre_sim_paths, work_item_directory_name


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
    refuse_older_manifest_path(report)
    if report.name != "simulation.json":
        raise SimulationRecordIntegrityError("expected a Target's simulation.json")
    refuse_older_target_directory(report.parent)
    recovery = recover_simulation_checkpoint(report)
    checkpoint_manifest(recovery)  # the embedded manifest must match manifest_sha256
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


__all__ = ["collect_pre_sim_firings"]
