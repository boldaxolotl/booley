"""Remove the owned run directories a killed run left behind (#6404).

A run that is killed leaves the owned run directories of its interrupted attempts on
disk; only resuming that Simulation Record removed them. A new run calls
:func:`sweep_dead_run_directories` once it holds its own invocation, to do for the
other records of its report root what a resume does for its own. Doctor deletes an
invocation folder only through :func:`remove_dead_invocation`, since that folder's
checkpoints are the only record of the Run Views to clean.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from booley.core.booley_dir import BooleyPaths
from booley.core.directories import safe_rmtree
from booley.core.file_lock import LockContentionError
from booley.flows import state_retention
from booley.flows.sim.record_files import parse_json_object
from booley.flows.sim.record_reports import (
    invocation_booley_dir,
    invocation_lock_path,
    simulation_booley_dir,
    simulation_record_invocation_lock,
)

from .checkpoint import (
    CHECKPOINT_MAX_BYTES,
    CheckpointRecovery,
    checkpoint_manifest,
    probe_checkpoint_envelope,
    probe_simulation_checkpoint,
)
from .child_protocol import interrupted_run_directories, recover_interrupted_lanes
from .codec import SimulationRecordIntegrityError
from .run_directory import cleanup_interrupted_run_directory

logger = logging.getLogger(__name__)


def sweep_dead_run_directories(invocation: Path, project_root: Path) -> None:
    """Clean the owned run directories of killed records beside ``invocation``.

    Best effort: only a report root inside this checkout's own Booley Directory is
    swept, since a custom root may hold records of another Project whose lanes and
    run locks this run cannot see. An invocation whose lock is held is running (or
    being resumed) and is skipped without waiting. Every failure is logged and the
    run goes on.
    """
    try:
        entry = simulation_booley_dir(project_root)
        if entry is None or invocation_booley_dir(invocation) != entry:
            return
        paths = BooleyPaths.for_checkout(project_root)
        project_data = paths.checkout_dir
        main_dir = paths.common_dir
        others = sorted(
            path
            for path in invocation.parent.iterdir()
            if path.name.isdigit() and path != invocation and (path / "targets").is_dir()
        )
    except (OSError, ValueError, RuntimeError) as exc:
        logger.warning("cannot find Simulation Records to sweep beside %s: %s", invocation, exc)
        return
    for other in others:
        try:
            with simulation_record_invocation_lock(other):
                _sweep_invocation(other, project_data, main_dir)
        except LockContentionError:
            continue
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning("cannot sweep run directories of %s: %s", other, exc)


def remove_dead_invocation(invocation: Path, project_root: Path) -> bool:
    """Clean the Run Views of ``invocation``'s killed records, then delete it.

    Both steps run under the invocation's producer lock, so a live run (or resume)
    keeps its folder. Return whether the folder is gone; ``False`` when it is live,
    outside this checkout's Booley Directory (its Run Views cannot be found), keeps a
    Run View the sweep could not clean (its checkpoint stays for a later sweep), or
    could not be deleted.
    """
    try:
        entry = simulation_booley_dir(project_root)
        if entry is None or invocation_booley_dir(invocation) != entry:
            return False
        paths = BooleyPaths.for_checkout(project_root)
        with simulation_record_invocation_lock(invocation):
            if not _sweep_invocation(invocation, paths.checkout_dir, paths.common_dir):
                return False
            safe_rmtree(invocation)
    except LockContentionError:
        return False
    except (OSError, ValueError, RuntimeError) as exc:
        logger.warning("cannot remove Simulation invocation %s: %s", invocation, exc)
        return False
    with contextlib.suppress(OSError):
        invocation_lock_path(invocation).unlink(missing_ok=True)
    return True


_RESUMED_MARKER = ".resumed"
_CHECKPOINT = "simulation.json"


def mark_resumed(invocation: Path) -> None:
    """Mark *invocation* as the origin a resume continued, so the Flow-start cleanup keeps it.

    The resumed run's report names the origin's Record and evidence, wherever that
    report lives. Raises ``OSError`` when the marker cannot be written.
    """
    (invocation / _RESUMED_MARKER).touch()


def simulation_run_kept(run: state_retention.HeldRun) -> bool:
    """Whether the Flow-start cleanup must keep Simulation run folder *run*.

    It is kept when a resume continued it, or when any of its Simulation Records did
    not finish (a resume can continue it) or cannot be read. Every read goes through
    the held folder, so no path swapped meanwhile can change what is read.
    """
    if run.exists(_RESUMED_MARKER):
        return True
    try:
        if not run.exists("targets"):
            return False
        with run.child("targets") as targets:
            for name in sorted(targets.names()):
                recovery = _probe_held_record(targets, name)
                if recovery is not None and (not recovery.complete or _continued(recovery)):
                    return True
    except (OSError, ValueError) as exc:  # SimulationRecordIntegrityError is a ValueError
        logger.info("keeping %s: its Simulation Record cannot be read: %s", run.path, exc)
        return True
    return False


def _probe_held_record(targets: state_retention.HeldRun, name: str) -> CheckpointRecovery | None:
    """:func:`probe_simulation_checkpoint` of ``targets/<name>/simulation.json``, read through *targets*."""
    if targets.is_link(name):
        raise SimulationRecordIntegrityError(
            f"simulation.json path must not contain links: {name}"
        )
    try:
        with targets.child(name) as target:
            if target.is_link(_CHECKPOINT):
                raise SimulationRecordIntegrityError(f"{_CHECKPOINT} must not be a link: {name}")
            if not target.exists(_CHECKPOINT):
                return None
            raw = target.read_file(_CHECKPOINT, CHECKPOINT_MAX_BYTES)
    except (FileNotFoundError, NotADirectoryError):  # a stray file, or a record gone meanwhile
        return None
    envelope = parse_json_object(raw, error=SimulationRecordIntegrityError)
    return probe_checkpoint_envelope(envelope)


def _continued(recovery: CheckpointRecovery) -> bool:
    """Whether another invocation produced a work item: a resume made before ``.resumed`` existed."""
    origin = recovery.document.get("origin")
    origin_id = (
        cast(Mapping[str, object], origin).get("invocation_id")
        if isinstance(origin, Mapping)
        else None
    )
    return any(
        item.result is not None and item.result.get("producer_invocation_id") != origin_id
        for item in recovery.items
    )


def _sweep_invocation(invocation: Path, project_data: Path, main_dir: Path) -> bool:
    """Sweep every record of *invocation*; return whether each one's Run Views are gone."""
    swept = True
    for checkpoint in sorted((invocation / "targets").glob("*/simulation.json")):
        try:
            swept = _sweep_record(checkpoint, project_data, main_dir) and swept
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning("cannot sweep run directories of %s: %s", checkpoint, exc)
            swept = False
    return swept


def _sweep_record(checkpoint: Path, project_data: Path, main_dir: Path) -> bool:
    """Recover the lanes of one unfinished record, then remove its interrupted attempts' Run Views.

    Return whether no Run View of an interrupted attempt is left.
    """
    recovery = probe_simulation_checkpoint(checkpoint)
    if recovery is None or recovery.complete:
        return True
    manifest = checkpoint_manifest(recovery)
    workload = cast(Mapping[str, object], manifest.document["workload"])
    if cast(Mapping[str, object], workload["run_cwd"])["kind"] == "literal":
        return True  # a literal run_cwd is never owned: nothing to remove
    attempts = recovery.interrupted_attempts
    if not attempts:
        return True
    recover_interrupted_lanes(manifest, attempts, project_data, main_booley_dir=main_dir)
    cleaned = True
    for work_item_id, document in attempts.items():
        try:  # one attempt at a time: a bad one never keeps the others' directories
            ((run, identity),) = interrupted_run_directories(
                {work_item_id: document}, project_data
            )
            cleanup_interrupted_run_directory(
                run, identity=identity, wait=False, refuse_links=True
            )
        except LockContentionError:  # another live record's attempt uses this path
            cleaned = False
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning("cannot clean run directory of %s: %s", work_item_id, exc)
            cleaned = False
    return cleaned


__all__ = [
    "mark_resumed",
    "remove_dead_invocation",
    "simulation_run_kept",
    "sweep_dead_run_directories",
]
