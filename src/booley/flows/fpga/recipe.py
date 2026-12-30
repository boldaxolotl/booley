"""Canonical identity for the FPGA implementation recipe a Target selects."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from booley.core.boundary import as_str
from booley.evidence.recipe import constraint_recipe_entry, jsonable, recipe_snapshot_fingerprint

from ..edam import EdamFile
from ..implementation_profiles import DEFAULT_PPA_PROFILE, validate_ppa_profile
from ..run_evidence import FlowSourceEvidence


class PpaProfile(Protocol):
    """One tool's mapping of a portable ``ppa_profile``."""

    @property
    def name(self) -> str: ...

    def as_dict(self) -> dict[str, Any]: ...


@dataclass(frozen=True)
class ResolvedFpgaRecipe:
    """Validated Target recipe shared by dry-run and real materialization."""

    target: str
    resolved: Any
    part: str
    top: str
    constraint_files: tuple[Path, ...]
    # HDL sources in Target order, each with the file_type its .core declares.
    sources: tuple[EdamFile, ...]
    include_dirs: tuple[Path, ...]
    defines: tuple[str, ...]
    vlogparams: dict[str, Any]
    out_of_context: bool
    ppa_profile: PpaProfile
    recipe_snapshot: dict[str, Any]
    recipe_fingerprint: str
    source_evidence: FlowSourceEvidence
    # Folders the tool resolves relative includes in; they widen the cache key
    # (see cache.input_fingerprint).
    reachable_dirs: tuple[Path, ...] = ()


def normalized_fpga_flow_options(flow_options: Mapping[str, Any]) -> dict[str, Any]:
    """Return Target flow options with the profile represented only by recipe evidence."""
    normalized = dict(flow_options)
    normalized.pop("ppa_profile", None)
    return normalized


def require_part(flow_options: Mapping[str, Any]) -> str:
    """Return the FPGA part a Target's ``flow_options`` must name."""
    part = as_str(flow_options.get("part"))
    if not part:
        raise ValueError(
            "fpga: FPGA part must be a non-empty string (set flow_options.part on the Target)"
        )
    return part


def requested_ppa_profile(flow_options: Mapping[str, Any], *, override: Any, target: str) -> str:
    """Resolve call override, Target setting, then the portable default."""
    configured = flow_options.get("ppa_profile", DEFAULT_PPA_PROFILE)
    value = override if override is not None else configured
    field = (
        "ppa_profile" if override is not None else f"Target {target!r} flow_options.ppa_profile"
    )
    return validate_ppa_profile(value, field=field)


def fpga_recipe_snapshot(
    resolved: Any, *, target: str, profile: PpaProfile, constraints: Sequence[Any]
) -> dict[str, Any]:
    """Return normalized FPGA implementation intent and design constraints."""
    entries = []
    for constraint in constraints:
        path = constraint.absolute(resolved.build_root)
        try:
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError:
            digest = None
        entries.append(
            constraint_recipe_entry(constraint.core, digest, fallback_vlnv=resolved.vlnv)
        )

    # Store the effective profile exactly once so omitted-default and explicit
    # ``balanced`` Targets have the same semantic recipe identity.
    flow_options = normalized_fpga_flow_options(resolved.flow_options)
    return {
        "schema": 3,
        "flow": "fpga",
        "target": target,
        "vlnv": resolved.vlnv,
        "toplevel": resolved.toplevel,
        "eda_tool": resolved.eda_tool,
        "flow_options": jsonable(flow_options),
        "ppa_profile": profile.as_dict(),
        "parameters": jsonable(resolved.parameters),
        "constraints": entries,
    }


def fpga_recipe_snapshot_fingerprint(snapshot: Mapping[str, Any]) -> str:
    """Hash one normalized FPGA-recipe snapshot."""
    return recipe_snapshot_fingerprint(snapshot)
