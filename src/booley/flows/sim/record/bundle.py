"""Checks of a ready Simulator Bundle record and of the pinned image it describes."""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from booley.core.path_links import is_link_or_junction
from booley.flows.sim.record_files import stream_digest

from .codec import SimulationRecordIntegrityError, validate_relative_path
from .model import BundleBuildResult, SimulatorBundle

_BUNDLE_ARTIFACT_KINDS = frozenset(
    {"simulator_executable", "shared_library", "runtime_data", "runtime_input"}
)


def require_bundle_inventory(bundle: SimulatorBundle) -> None:
    """Refuse an inventory with an unknown kind, a repeated path or no executable.

    The decoder checks no nested member (#1743); the image check relies on these.
    """
    artifacts = cast(tuple[Mapping[str, object], ...], bundle.document["artifacts"])
    paths = [artifact["path"] for artifact in artifacts]
    if len(set(paths)) != len(paths):
        raise SimulationRecordIntegrityError("bundle artifact paths must be unique")
    if any(artifact["kind"] not in _BUNDLE_ARTIFACT_KINDS for artifact in artifacts):
        raise SimulationRecordIntegrityError("bundle artifact kind is invalid")
    if not any(artifact["kind"] == "simulator_executable" for artifact in artifacts):
        raise SimulationRecordIntegrityError("ready bundle requires a simulator executable")


def verify_build_record(build_result: BundleBuildResult, directory: Path) -> None:
    """Check the bundle manifest and build evidence in *directory* against their recorded digests.

    The record keeps only these documents, and the bundle manifest digest is checked nowhere else.
    """
    described = cast(Mapping[str, object], build_result.document["bundle"])
    manifest = {
        "path": described["manifest_path"],
        "bytes": described["manifest_bytes"],
        "sha256": described["manifest_sha256"],
    }
    _verify_file(directory, manifest, "bundle manifest")
    for reference in cast(tuple[Mapping[str, object], ...], build_result.document["evidence"]):
        _verify_file(directory, reference, "bundle evidence")


def verify_pinned_image(bundle: SimulatorBundle, root: Path) -> None:
    """Check every launch artifact and runtime input under the pinned build *root*."""
    require_bundle_inventory(bundle)
    for artifact in cast(tuple[Mapping[str, object], ...], bundle.document["artifacts"]):
        _verify_file(root, artifact, "pinned build artifact")


def recorded_generation(document: Mapping[str, object]) -> tuple[str, str] | None:
    """The pinned generation and build identity key *document* records, if it records them."""
    recorded = document.get("build_generation")
    if not isinstance(recorded, Mapping):
        return None
    generation, key = recorded.get("generation"), recorded.get("build_identity_key")
    if isinstance(generation, str) and isinstance(key, str):
        return generation, key
    return None


def _verify_file(root: Path, declared: Mapping[str, object], label: str) -> None:
    path, _ = _regular_child(root, cast(str, declared["path"]))
    try:
        size, digest = stream_digest(path)
    except OSError as exc:
        raise SimulationRecordIntegrityError(f"bundle artifact is unreadable: {path}") from exc
    if size != declared["bytes"] or digest != declared["sha256"]:
        raise SimulationRecordIntegrityError(f"{label} changed: {path}")


def _regular_child(root: Path, relative: str) -> tuple[Path, os.stat_result]:
    path = root / validate_relative_path(relative)
    try:
        path.absolute().relative_to(root.absolute())
    except ValueError as exc:
        raise SimulationRecordIntegrityError("bundle artifact escapes its root") from exc
    try:
        info = path.lstat()
    except OSError as exc:
        raise SimulationRecordIntegrityError(f"bundle artifact is unavailable: {path}") from exc
    if is_link_or_junction(info) or not stat.S_ISREG(info.st_mode):
        raise SimulationRecordIntegrityError(f"bundle artifact is not regular: {path}")
    current = root
    for part in Path(relative).parts[:-1]:
        current /= part
        if is_link_or_junction(current):
            raise SimulationRecordIntegrityError(f"bundle path contains a link: {current}")
    return path, info


__all__ = [
    "recorded_generation",
    "require_bundle_inventory",
    "verify_build_record",
    "verify_pinned_image",
]
