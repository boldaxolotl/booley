"""Keep a Target's failed run directories and its last run's, retire the rest (#6425).

Under the ``sim-run-view`` Feature Flag a finished attempt's own run directory stays on
disk. Starting a run of a Target retires what older runs kept: everything older than the
previous run, and the previous run's passed attempts. The last runs of each Target are
listed in a ledger beside the directories, because the previous run may have kept nothing.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from booley.config.feature_flags import feature_enabled, readable_features
from booley.core.atomic_files import atomic_replace_bytes
from booley.flows.sim.record_reports import (
    is_report_link,
    simulation_booley_dir,
    simulation_record_invocation_lock,
)
from booley.runtime.file_lock import LockContentionError
from booley.runtime.filesystem_utils import make_directories

from .codec import SimulationRecordIntegrityError, canonical_json_bytes
from .model import SimulationRecordManifest
from .run_directory import (
    RunDirectory,
    expand_run_directory,
    read_kept_marker,
    remove_kept_run_directory,
    retention_lock,
    stored_run_path,
    target_run_key,
)

logger = logging.getLogger(__name__)

_LEDGER = ".booley-latest-runs.json"
_IDENTITY = ("simulation_record_id", "work_item_id", "attempt_id")
_FAILURES = (OSError, ValueError, SimulationRecordIntegrityError)


def keeps_run_directories(manifest: SimulationRecordManifest, project_root: Path) -> bool:
    """Whether finished attempts of *manifest* keep their run directories.

    The record plans an own run directory for an unset ``run_cwd`` (a literal one is frozen as
    ``cwd`` and keeps nothing) and ``sim-run-view`` is on now: a record planned before the
    flag was turned off keeps nothing.
    """
    workload = cast(Mapping[str, object], manifest.document["workload"])
    run_cwd = cast(Mapping[str, object], workload["run_cwd"])
    if run_cwd["kind"] != "own" or "cwd" in run_cwd:
        return False
    return feature_enabled("sim-run-view", readable_features(project_root))


@dataclass(slots=True)
class KeptRunDirectories:
    """The directories one run kept, so a cancelled run can remove them all."""

    _kept: list[tuple[RunDirectory, dict[str, str]]] = field(default_factory=list)

    def add(self, run: RunDirectory, identity: Mapping[str, str]) -> None:
        self._kept.append((run, dict(identity)))

    def remove_all(self) -> None:
        """Remove every directory listed; a failure is logged and the rest still go."""
        for run, identity in self._kept:
            try:
                remove_kept_run_directory(run, identity)
            except _FAILURES as exc:
                logger.warning("cannot remove the run directory %s: %s", run.path, exc)


def retire_kept_run_directories(manifest: SimulationRecordManifest, project_root: Path) -> None:
    """Retire what earlier runs of the Target of *manifest* kept; best effort.

    One lock spans the ledger update, the scan, and the removals, so a second run's
    retention never advances the ledger between this run's read and its removals.
    """
    record = cast(str, manifest.document["simulation_record_id"])
    selector = cast(Mapping[str, str], manifest.document["target"])["selector"]
    probe = _expand(manifest, project_root, record, "-", "-")
    root = probe.template_root
    if root is None:
        return
    try:
        with retention_lock(probe):
            previous = _advance_ledger(root, selector, record)
            kept = _kept_directories(root, selector, record, previous)
            for directories in kept.values():
                _retire_record(manifest, project_root, directories)
    except _FAILURES as exc:
        logger.warning("cannot retire kept run directories under %s: %s", root, exc)


def _expand(
    manifest: SimulationRecordManifest,
    project_root: Path,
    record: str,
    work_item_key: str,
    attempt_key: str,
) -> RunDirectory:
    workload = cast(Mapping[str, object], manifest.document["workload"])
    configured = cast(str, cast(Mapping[str, object], workload["run_cwd"])["configured"])
    selector = cast(Mapping[str, str], manifest.document["target"])["selector"]
    return expand_run_directory(
        configured,
        project_root=project_root,
        simulation_record_id=record,
        target_key=target_run_key(selector),
        work_item_key=work_item_key,
        attempt_key=attempt_key,
    )


def _advance_ledger(root: Path, selector: str, record: str) -> str | None:
    """Record *record* as the Target's latest run; return the previous run's record id.

    A resume or continuation of the latest record leaves the ledger as it is.
    """
    path = root / _LEDGER
    ledger = _read_ledger(path)
    latest, previous = ledger.get(selector, (None, None))
    if latest != record:
        ledger[selector] = (record, latest)
        make_directories(root)
        atomic_replace_bytes(path, canonical_json_bytes({k: list(v) for k, v in ledger.items()}))
        return latest
    return previous


def _read_ledger(path: Path) -> dict[str, tuple[str | None, str | None]]:
    """The ledger as ``{selector: (latest, previous)}``; an unreadable one is empty."""
    try:
        raw = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return {}
    ledger: dict[str, tuple[str | None, str | None]] = {}
    for selector, pair in raw.items() if isinstance(raw, dict) else ():
        if (
            isinstance(pair, list)
            and len(pair) == 2
            and all(i is None or isinstance(i, str) for i in pair)
        ):
            ledger[str(selector)] = (pair[0], pair[1])
    return ledger


@dataclass(frozen=True, slots=True)
class _Kept:
    path: Path
    document: dict[str, object]


def _kept_directories(
    root: Path, selector: str, record: str, previous: str | None
) -> dict[str, list[_Kept]]:
    """The directories to retire, by record id: kept ones of *selector* from other records.

    The previous run keeps its failed attempts; every older run keeps nothing.
    """
    retire: dict[str, list[_Kept]] = {}
    for directory in sorted(root.glob("*/*/*")):
        if is_report_link(directory) or not directory.is_dir():
            continue
        document = read_kept_marker(directory)
        if document is None or document["target"] != selector:
            continue
        owner = cast(str, document["simulation_record_id"])
        if owner == record or (owner == previous and document["failed"] is True):
            continue
        retire.setdefault(owner, []).append(_Kept(directory, document))
    return retire


def _record_lock(project_root: Path, directories: list[_Kept]) -> AbstractContextManager[None]:
    """The invocation lock of the record that kept *directories*; none when it is gone."""
    invocation = stored_run_path({"resolved": directories[0].document["invocation"]})
    if not invocation.is_dir():
        return nullcontext()
    return simulation_record_invocation_lock(
        invocation, booley_dir=simulation_booley_dir(project_root)
    )


def _retire_record(
    manifest: SimulationRecordManifest, project_root: Path, directories: list[_Kept]
) -> None:
    """Remove *directories* of one record unless a running producer or resume holds it."""
    try:
        with _record_lock(project_root, directories):
            for kept in directories:
                _retire_one(manifest, project_root, kept)
    except LockContentionError:
        return
    except _FAILURES as exc:
        logger.warning("cannot lock the record of %s: %s", directories[0].path, exc)


def _retire_one(manifest: SimulationRecordManifest, project_root: Path, kept: _Kept) -> None:
    try:
        identity = {name: cast(str, kept.document[name]) for name in _IDENTITY}
        run = _expand(
            manifest,
            project_root,
            identity["simulation_record_id"],
            kept.path.parent.name,
            kept.path.name,
        )
        if os.path.normcase(str(run.path)) != os.path.normcase(str(kept.path)):
            return
        remove_kept_run_directory(run, identity)
    except _FAILURES as exc:
        logger.warning("cannot retire the run directory %s: %s", kept.path, exc)


__all__ = ["KeptRunDirectories", "keeps_run_directories", "retire_kept_run_directories"]
