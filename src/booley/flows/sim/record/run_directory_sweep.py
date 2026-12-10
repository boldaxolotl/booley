"""Remove the owned run directories a killed run left behind (#6404).

A run that is killed leaves the owned run directories of its interrupted attempts on
disk; only resuming that Simulation Record removed them. A new run calls
:func:`sweep_dead_run_directories` once it holds its own invocation, to do for the
other records of its report root what a resume does for its own. Doctor calls
:func:`remove_dead_invocation` before it deletes an invocation folder, since that
folder's checkpoints are the only record of the run directories to clean.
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
from booley.flows.sim.record_reports import (
    invocation_booley_dir,
    simulation_booley_dir,
    simulation_record_invocation_lock,
)

from .checkpoint import checkpoint_manifest, probe_simulation_checkpoint
from .child_protocol import interrupted_run_directories, recover_interrupted_lanes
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
    """Clean the killed records' run directories of ``invocation``, then delete it.

    Both steps run under the invocation's producer lock, so a live run (or resume)
    keeps its folder. Return whether the folder is gone; ``False`` when it is live,
    outside this checkout's Booley Directory (its run directories cannot be found),
    or could not be deleted.
    """
    try:
        entry = simulation_booley_dir(project_root)
        if entry is None or invocation_booley_dir(invocation) != entry:
            return False
        paths = BooleyPaths.for_checkout(project_root)
        with simulation_record_invocation_lock(invocation):
            _sweep_invocation(invocation, paths.checkout_dir, paths.common_dir)
            safe_rmtree(invocation)
    except LockContentionError:
        return False
    except (OSError, ValueError, RuntimeError) as exc:
        logger.warning("cannot remove Simulation invocation %s: %s", invocation, exc)
        return False
    with contextlib.suppress(OSError):
        invocation.with_name(f".invocation-{invocation.name}.lock").unlink(missing_ok=True)
    return True


def _sweep_invocation(invocation: Path, project_data: Path, main_dir: Path) -> None:
    for checkpoint in sorted((invocation / "targets").glob("*/simulation.json")):
        try:
            _sweep_record(checkpoint, project_data, main_dir)
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning("cannot sweep run directories of %s: %s", checkpoint, exc)


def _sweep_record(checkpoint: Path, project_data: Path, main_dir: Path) -> None:
    """Recover the lanes of one unfinished record, then remove its interrupted attempts' directories."""
    recovery = probe_simulation_checkpoint(checkpoint)
    if recovery is None or recovery.complete:
        return
    manifest = checkpoint_manifest(recovery)
    workload = cast(Mapping[str, object], manifest.document["workload"])
    if cast(Mapping[str, object], workload["run_cwd"])["kind"] == "literal":
        return  # a literal run_cwd is never owned: nothing to remove
    attempts = recovery.interrupted_attempts
    if not attempts:
        return
    recover_interrupted_lanes(manifest, attempts, project_data, main_booley_dir=main_dir)
    for work_item_id, document in attempts.items():
        try:  # one attempt at a time: a bad one never keeps the others' directories
            ((run, identity),) = interrupted_run_directories(
                {work_item_id: document}, project_data
            )
            cleanup_interrupted_run_directory(
                run, identity=identity, wait=False, refuse_links=True
            )
        except LockContentionError:  # another live record's attempt uses this path
            continue
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning("cannot clean run directory of %s: %s", work_item_id, exc)


__all__ = ["remove_dead_invocation", "sweep_dead_run_directories"]
