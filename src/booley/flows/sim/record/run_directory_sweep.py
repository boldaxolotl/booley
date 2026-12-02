"""Remove the owned run directories a killed run left behind (#6404).

A run that is killed leaves the owned run directories of its interrupted attempts on
disk; only resuming that Simulation Record removed them. A new run calls
:func:`sweep_dead_run_directories` once it holds its own invocation, to do for the
other records of its report root what a resume does for its own.
"""

from __future__ import annotations

import logging
from pathlib import Path

from booley.core.booley_dir import main_booley_dir_of
from booley.flows.sim.record_reports import (
    invocation_booley_dir,
    simulation_booley_dir,
    simulation_record_invocation_lock,
)
from booley.runtime.booley_dir import resolve_checkout_booley_dir
from booley.runtime.file_lock import LockContentionError

from .child_protocol import interrupted_run_directories, recover_interrupted_lanes
from .run_directory import cleanup_interrupted_run_directory
from .store import SimulationRecordStore

logger = logging.getLogger(__name__)


def sweep_dead_run_directories(invocation: Path, project_root: Path) -> None:
    """Clean the owned run directories of killed records beside ``invocation``.

    Best effort: only a report root inside this checkout's own Booley Directory is
    swept, since a custom root may hold records of another Project whose lanes and
    run locks this run cannot see. An invocation whose lock is held is running (or
    being resumed) and is skipped without waiting. Every failure is logged and the
    run goes on.
    """
    entry = simulation_booley_dir(project_root)
    if entry is None or invocation_booley_dir(invocation) != entry:
        return
    try:
        others = sorted(
            path
            for path in invocation.parent.iterdir()
            if path.name.isdigit() and path != invocation and (path / "targets").is_dir()
        )
    except OSError as exc:
        logger.warning(
            "cannot list Simulation Records to sweep under %s: %s", invocation.parent, exc
        )
        return
    project_data = resolve_checkout_booley_dir(project_root)
    main_dir = main_booley_dir_of(project_root)
    for other in others:
        try:
            with simulation_record_invocation_lock(other, booley_dir=entry):
                _sweep_invocation(other, entry, project_data, main_dir)
        except LockContentionError:
            continue
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning("cannot sweep run directories of %s: %s", other, exc)


def _sweep_invocation(invocation: Path, entry: Path, project_data: Path, main_dir: Path) -> None:
    for record in sorted((invocation / "targets").glob("*/record")):
        try:
            _sweep_record(record, entry, project_data, main_dir)
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning("cannot sweep run directories of %s: %s", record, exc)


def _sweep_record(record: Path, entry: Path, project_data: Path, main_dir: Path) -> None:
    """Recover the lanes of one unfinished record, then remove its interrupted attempts' directories."""
    store = SimulationRecordStore(record, booley_dir=entry)
    if store.summary_path.exists():  # finished: its attempts already removed their directories
        return
    manifest = store.load_manifest()
    attempts = store.interrupted_attempts(store.scan(manifest))
    if not attempts:
        return
    recover_interrupted_lanes(
        manifest, attempts, project_data, booley_dir=project_data, main_booley_dir=main_dir
    )
    for run, identity in interrupted_run_directories(
        attempts, project_data, booley_dir=project_data
    ):
        try:
            cleanup_interrupted_run_directory(run, identity=identity, wait=False)
        except LockContentionError:  # another live record's attempt uses this path
            continue
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning("cannot clean run directory %s: %s", run.path, exc)


__all__ = ["sweep_dead_run_directories"]
