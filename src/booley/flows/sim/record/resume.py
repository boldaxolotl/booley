"""Read-only validation of exact Simulation Record resume manifests."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from booley.core.sandbox_layout import canonical_project_alias_path
from booley.flows.artifact_durability import discard_published_staging
from booley.flows.baseline_worktree import git_full_sha
from booley.flows.sim.record_files import read_json_object
from booley.flows.sim.record_layout import RECORD_DIRECTORY, refuse_older_manifest_path
from booley.flows.sim.record_reports import report_link_ancestor
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TargetHandle

from .checkpoint import checkpoint_manifest, recover_simulation_checkpoint
from .codec import (
    MANIFEST_MAX_BYTES,
    OlderBooleyRecordError,
    SimulationRecordIntegrityError,
    UnsupportedSimulationRecordFormatError,
    raise_if_retired,
)
from .model import SimulationRecordManifest


@dataclass(frozen=True, slots=True)
class ValidatedManifestNode:
    """One canonical decoded manifest."""

    path: Path
    manifest: SimulationRecordManifest
    sha256: str


@dataclass(frozen=True, slots=True)
class ValidatedResumeManifest:
    """Bounded read-only value passed unchanged from authorization to record."""

    candidate: ValidatedManifestNode
    target_handles: tuple[TargetHandle, ...]

    @property
    def path(self) -> Path:
        return self.candidate.path

    @property
    def manifest(self) -> SimulationRecordManifest:
        return self.candidate.manifest

    @property
    def sha256(self) -> str:
        return self.candidate.sha256

    @property
    def record_directory(self) -> Path:
        """The record directory a resume continues in place."""
        return self.path.parent / RECORD_DIRECTORY

    @property
    def origin_invocation(self) -> Path:
        """The invocation directory whose lock a resume of this record holds."""
        return _origin_invocation(self.path)

    @property
    def report_root(self) -> Path:
        """The report root the origin invocation was numbered under."""
        # <root>/sim/<N>
        return self.origin_invocation.parent.parent


def _refuse_legacy_record_manifest(canonical: Path) -> None:
    if canonical.name != "manifest.json" or canonical.parent.name != RECORD_DIRECTORY:
        return
    try:
        doc = read_json_object(
            canonical, limit=MANIFEST_MAX_BYTES, error=SimulationRecordIntegrityError
        )
        raise_if_retired(doc)
    except UnsupportedSimulationRecordFormatError as exc:
        if len(canonical.parents) >= 4 and canonical.parents[2].name == "targets":
            raise exc.located(canonical.parents[3]) from None
        raise
    except (OSError, ValueError):
        pass
    sibling = canonical.parents[1] / "simulation.json"
    if report_link_ancestor(sibling) is None and sibling.is_file():
        try:
            recover_simulation_checkpoint(sibling)
        except (OSError, ValueError):
            pass
        else:
            raise OlderBooleyRecordError(
                "--resume-from no longer accepts record/manifest.json; "
                f"resume from its sibling simulation.json checkpoint instead: {sibling}"
            )
    if len(canonical.parents) >= 4 and canonical.parents[2].name == "targets":
        raise OlderBooleyRecordError(
            "--resume-from no longer accepts record/manifest.json; "
            "pass a Target's simulation.json checkpoint, or delete the Simulation "
            f"invocation directory {canonical.parents[3]} and start a fresh run"
        )
    raise OlderBooleyRecordError(
        "--resume-from no longer accepts record/manifest.json; "
        "pass a Target's simulation.json checkpoint or start a fresh run"
    )


def validate_resume_manifest(
    manifest_path: Path, *, project_root: Path
) -> ValidatedResumeManifest:
    """Decode one simulation.json checkpoint and bind its Target at the recorded revision."""
    try:
        canonical = canonical_project_alias_path(manifest_path.absolute())
    except ValueError as exc:
        raise SimulationRecordIntegrityError(str(exc)) from exc
    refuse_older_manifest_path(canonical)
    _refuse_legacy_record_manifest(canonical)
    if canonical.name != "simulation.json":
        raise SimulationRecordIntegrityError(
            "--resume-from must name one exact targets/<Target>/simulation.json"
        )
    _origin_invocation(canonical)  # refuses a checkpoint outside an invocation Target path
    candidate = _load_node(canonical)
    if candidate.manifest.document["prerequisites"]:
        raise SimulationRecordIntegrityError(
            "this Simulation Record measured Cycle Counts against a baseline revision, "
            "which resume no longer runs; start a new run instead"
        )
    target = cast(Mapping[str, str], candidate.manifest.document["target"])
    root = project_root.resolve()
    _verify_revision(root, target)
    handle = TargetCatalog.build(root).select(target["selector"], for_flow="sim")
    if handle.identity != target["vlnv"] + "#" + target["name"]:
        raise SimulationRecordIntegrityError(
            f"resolved Target identity disagrees with manifest: {target['selector']}"
        )
    return ValidatedResumeManifest(candidate, (handle,))


def _verify_revision(root: Path, target: Mapping[str, str]) -> None:
    actual = git_full_sha("HEAD", root)
    if actual is None:
        raise SimulationRecordIntegrityError(f"cannot verify resume Target revision at {root}")
    if actual != target["revision"]:
        raise SimulationRecordIntegrityError(
            "resume Target checkout revision disagrees with manifest: "
            f"{target['selector']} expected {target['revision']}, got {actual}"
        )


def _origin_invocation(path: Path) -> Path:
    if len(path.parents) < 3 or path.parents[1].name != "targets":
        raise SimulationRecordIntegrityError(
            "--resume-from must name one exact targets/<Target>/simulation.json"
        )
    return path.parents[2]


def _load_node(path: Path) -> ValidatedManifestNode:
    discard_published_staging(path)
    try:
        recovery = recover_simulation_checkpoint(path)
    except UnsupportedSimulationRecordFormatError as exc:
        raise exc.located(_origin_invocation(path)) from None
    manifest = checkpoint_manifest(recovery)
    return ValidatedManifestNode(path, manifest, recovery.manifest_sha256)


__all__ = ["ValidatedManifestNode", "ValidatedResumeManifest", "validate_resume_manifest"]
