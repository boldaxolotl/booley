"""Canonical identity for the FPGA implementation recipe a Target selects."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.evidence.recipe import constraint_recipe_entry, jsonable, recipe_snapshot_fingerprint

from ..edam import EdamFile
from ..run_evidence import FlowSourceEvidence
from .profiles import VivadoProfile, resolve_fpga_profile


@dataclass(frozen=True)
class ResolvedFpgaRecipe:
    """Validated Target recipe shared by dry-run and real materialization."""

    target: str
    resolved: Any
    part: str
    top: str
    xdc_files: tuple[Path, ...]
    # HDL sources in Target order, each with the file_type its .core declares.
    sources: tuple[EdamFile, ...]
    include_dirs: tuple[Path, ...]
    defines: tuple[str, ...]
    vlogparams: dict[str, Any]
    out_of_context: bool
    ppa_profile: VivadoProfile
    recipe_snapshot: dict[str, Any]
    recipe_fingerprint: str
    source_evidence: FlowSourceEvidence
    # Folders Vivado resolves relative includes in; set only in Stealth
    # Projects, where they widen the cache key (see cache.input_fingerprint).
    reachable_dirs: tuple[Path, ...] = ()
    rtl_source_digest: str = ""


def normalized_fpga_flow_options(flow_options: Mapping[str, Any]) -> dict[str, Any]:
    """Return Target flow options with the profile represented only by recipe evidence."""
    normalized = dict(flow_options)
    normalized.pop("ppa_profile", None)
    return normalized


def fpga_recipe_snapshot(
    resolved: Any, *, target: str, profile: VivadoProfile | None = None
) -> dict[str, Any]:
    """Return normalized FPGA implementation intent and design constraints."""
    constraints = []
    for xdc_file in resolved.xdc_files:
        path = xdc_file.absolute(resolved.build_root)
        try:
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError:
            digest = None
        constraints.append(
            constraint_recipe_entry(xdc_file.core, digest, fallback_vlnv=resolved.vlnv)
        )

    selected_profile = profile or resolve_fpga_profile(resolved.flow_options, target=target)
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
        "ppa_profile": selected_profile.as_dict(),
        "parameters": jsonable(resolved.parameters),
        "constraints": constraints,
    }


def fpga_recipe_snapshot_fingerprint(snapshot: Mapping[str, Any]) -> str:
    """Hash one normalized FPGA-recipe snapshot."""
    return recipe_snapshot_fingerprint(snapshot)
