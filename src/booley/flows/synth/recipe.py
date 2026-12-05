"""Canonical identity for the ASIC synthesis recipe a Target selects."""

from __future__ import annotations

import argparse
import hashlib
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any

from booley.core.boundary import BoundaryError, require_bool, require_opt_str
from booley.core.file_hash import file_sha256_or_none
from booley.evidence.fields import (
    BASELINE_RECIPE_FINGERPRINT_DETAIL,
    BASELINE_RECIPE_SNAPSHOT_DETAIL,
    BASELINE_REF_DETAIL,
    BASELINE_REF_PARAM,
    RECIPE_FINGERPRINT_DETAIL,
    RECIPE_FINGERPRINT_PARAM,
    RECIPE_SNAPSHOT_DETAIL,
    RECIPE_SNAPSHOT_PARAM,
)
from booley.evidence.recipe import (
    constraint_recipe_entry,
    jsonable,
    recipe_changes,
    recipe_snapshot_fingerprint,
)
from booley.flows.constraint_grammar import tcl_decline_reason
from booley.flows.synth.backends.openroad.timing import openroad_pdk_paths
from booley.flows.synth.backends.yosys.core import (
    DEFAULT_FRONTEND,
    resolve_frontend,
    resolve_slang_options,
)
from booley.flows.synth.backends.yosys.discovery import resolve_liberty_lenient
from booley.flows.synth.mode import SYNTH_MODE_CHOICES, SynthMode
from booley.flows.synth.request import SynthRequest
from booley.targets.target_surface import SynthTools

from .backends.configure import recipe_ppa_settings
from .ppa_config import append_ppa_args
from .recipe_migrations import retired_option_message

__all__ = [
    "BASELINE_RECIPE_FINGERPRINT_DETAIL",
    "BASELINE_RECIPE_SNAPSHOT_DETAIL",
    "BASELINE_REF_DETAIL",
    "BASELINE_REF_PARAM",
    "RECIPE_FINGERPRINT_DETAIL",
    "RECIPE_FINGERPRINT_PARAM",
    "RECIPE_SNAPSHOT_DETAIL",
    "RECIPE_SNAPSHOT_PARAM",
    "default_recipe_args",
    "effective_ppa_settings",
    "resolve_synth_mode",
    "synth_target_tools",
    "synth_technology_snapshot",
    "synthesis_recipe_args",
    "synthesis_recipe_changes",
    "synthesis_recipe_fingerprint",
    "synthesis_recipe_snapshot",
    "synthesis_recipe_snapshot_fingerprint",
]

_DEFAULT_SYNTH_MODE = SynthMode.PHYSICAL


def default_recipe_args() -> argparse.Namespace:
    """Return the no-CLI-override namespace used when ticket intake freezes intent."""
    names = (
        "flatten",
        "ppa_profile",
        "abc_recipe",
        "abc_script",
        "generic_abc_before_mapping",
        "abc_delay_ps",
        "utilization_pct",
        "placement_density",
        "repair_setup",
        "repair_hold",
        "gate_cloning",
        "setup_margin_ns",
        "repair_tns_percent",
        "frontend",
    )
    return argparse.Namespace(**dict.fromkeys(names))


def synthesis_recipe_args(
    flow_options: Mapping[str, Any], args: SynthRequest | argparse.Namespace, *, target: str
) -> list[str]:
    """Return normalized effective recipe argv for one resolved Target."""
    recipe = dict(flow_options)
    cli_flatten = getattr(args, "flatten", None)
    flatten = (
        bool(cli_flatten)
        if cli_flatten is not None
        else require_bool(
            recipe, "flatten", default=True, field=f"Target {target!r} flow_options.flatten"
        )
    )
    out = ["--flatten" if flatten else "--no-flatten"]
    synth_mode = resolve_synth_mode(recipe, target=target)
    append_ppa_args(
        out, recipe, args, synth_mode=synth_mode, field_prefix=f"Target {target!r} flow_options"
    )
    out.extend(["--synth-mode", synth_mode])

    frontend = (
        resolve_frontend(
            recipe,
            override=getattr(args, "frontend", None),
            field=f"Target {target!r} flow_options.frontend",
        )
        or DEFAULT_FRONTEND
    )
    out.extend(["--frontend", frontend])
    for option in resolve_slang_options(
        recipe, field=f"Target {target!r} flow_options.slang_options"
    ):
        out.append(f"--slang-option={option}")
    return out


def resolve_synth_mode(flow_options: Mapping[str, Any], *, target: str) -> SynthMode:
    """Resolve the Target's synthesis intent at the public configuration seam."""
    if "timing_engine" in flow_options:
        raise BoundaryError(
            retired_option_message("timing_engine", f"Target {target!r} flow_options")
        )
    mode = (
        require_opt_str(
            flow_options, "synth_mode", field=f"Target {target!r} flow_options.synth_mode"
        )
        or _DEFAULT_SYNTH_MODE.value
    )
    if mode not in SYNTH_MODE_CHOICES:
        raise BoundaryError(
            f"Target {target!r} flow_options.synth_mode must be one of "
            f"{', '.join(SYNTH_MODE_CHOICES)}; got {mode!r}"
        )
    return SynthMode(mode)


def synth_target_tools(flow_options: Mapping[str, Any], target: str) -> SynthTools:
    """Resolve the synth mode, frontend, and EDA programs the Flow runs for a Target.

    Raises :class:`BoundaryError` (a :class:`ValueError`) for invalid options.
    """
    mode = resolve_synth_mode(flow_options, target=target)
    frontend = (
        resolve_frontend(dict(flow_options), field=f"Target {target!r} flow_options.frontend")
        or DEFAULT_FRONTEND
    )
    tools = ["sv2v"] if frontend == "sv2v" else []
    tools.append("yosys")
    if mode.runs_openroad:
        tools.append("openroad")
    return SynthTools(synth_mode=mode.value, frontend=frontend, eda_tools=tuple(tools))


def effective_ppa_settings(recipe_args: list[str], synth_mode: SynthMode) -> dict[str, Any]:
    """Return the settings the backend resolves from *recipe_args*.

    The selected profile with the Target's and the call's overrides applied, so
    editing a profile table changes the fingerprint of every recipe whose
    settings in effect it changes. OpenROAD settings count only when the mode
    runs OpenROAD.
    """
    yosys, openroad = recipe_ppa_settings(recipe_args)
    settings: dict[str, Any] = {"yosys": jsonable(asdict(yosys))}
    if synth_mode.runs_openroad:
        settings["openroad"] = jsonable(asdict(openroad))
    return settings


def _liberty_is_hashable(liberty: Path) -> bool:
    if not liberty.is_absolute():
        return False
    try:
        content = liberty.read_bytes()
    except OSError:
        return False
    return not (content.startswith(b"\x1f\x8b") or b"include_file" in content)


def _layer_rc_is_hashable(layer_rc: Path) -> bool:
    if not layer_rc.is_absolute():
        return False
    try:
        content = layer_rc.read_bytes()
    except OSError:
        return False
    return tcl_decline_reason(content) is None


def synth_technology_snapshot(synth_mode: SynthMode) -> dict[str, Any]:
    """Return the normalized technology path and content identities for *synth_mode*."""
    liberty, _found = resolve_liberty_lenient(None)
    tech: dict[str, Any] = {
        "liberty": liberty.as_posix(),
        "liberty_sha256": file_sha256_or_none(liberty) if _liberty_is_hashable(liberty) else None,
        "physical_pdk": "nangate45" if synth_mode == SynthMode.PHYSICAL else None,
    }
    if synth_mode.runs_openroad:
        pdk = openroad_pdk_paths()
        tech["physical_fanout_policy"] = "openroad-defaults-v2"
        tech["tech_lef_sha256"] = (
            file_sha256_or_none(pdk.tech_lef) if pdk.tech_lef.is_absolute() else None
        )
        tech["stdcell_lef_sha256"] = (
            file_sha256_or_none(pdk.stdcell_lef) if pdk.stdcell_lef.is_absolute() else None
        )
        tech["layer_rc_sha256"] = (
            file_sha256_or_none(pdk.layer_rc) if _layer_rc_is_hashable(pdk.layer_rc) else None
        )
    return tech


def synthesis_recipe_snapshot(
    resolved: Any, args: SynthRequest | argparse.Namespace, *, target: str
) -> dict[str, Any]:
    """Return the normalized recipe and design constraints for a Target."""
    constraints = []
    for sdc_file in resolved.sdc_files:
        path = sdc_file.absolute(resolved.build_root)
        try:
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError:
            # Target resolution normally stages every file. Keeping the stable
            # identity when a synthetic/test resolver omits the staged bytes
            # still produces a deterministic fingerprint; the real synth path
            # will report the missing constraint as an infrastructure error.
            digest = None
        constraints.append(
            constraint_recipe_entry(sdc_file.core, digest, fallback_vlnv=resolved.vlnv)
        )

    synth_mode = resolve_synth_mode(resolved.flow_options, target=target)
    recipe_args = synthesis_recipe_args(resolved.flow_options, args, target=target)
    return {
        "schema": 5 if synth_mode.runs_openroad else 4,
        "flow": "synth",
        **(
            {"parameter_transport_revision": 1}
            if any(
                isinstance(metadata, Mapping)
                and metadata.get("paramtype") == "vlogparam"
                and metadata.get("datatype") in ("str", "file")
                and "default" in metadata
                for metadata in resolved.parameters.values()
            )
            else {}
        ),
        "target": target,
        "vlnv": resolved.vlnv,
        "toplevel": resolved.toplevel,
        "parameters": jsonable(resolved.parameters),
        "recipe_args": recipe_args,
        "effective_ppa_settings": effective_ppa_settings(recipe_args, synth_mode),
        "constraints": constraints,
        "technology": synth_technology_snapshot(synth_mode),
    }


def synthesis_recipe_snapshot_fingerprint(snapshot: Mapping[str, Any]) -> str:
    """Hash one normalized synthesis-recipe snapshot."""
    return recipe_snapshot_fingerprint(snapshot)


def synthesis_recipe_fingerprint(
    resolved: Any, args: SynthRequest | argparse.Namespace, *, target: str
) -> str:
    """Hash the normalized complete recipe and design constraints for a Target."""
    snapshot = synthesis_recipe_snapshot(resolved, args, target=target)
    return synthesis_recipe_snapshot_fingerprint(snapshot)


def synthesis_recipe_changes(
    baseline: Mapping[str, Any], current: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Return deterministic leaf-level changes between two recipe snapshots."""
    return recipe_changes(baseline, current)
