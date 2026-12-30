"""Canonical identity for the ASIC synthesis recipe a Target selects."""

from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from booley.core.boundary import BoundaryError, require_bool, require_opt_str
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
from booley.flows.synth.backends.pipeline import Sv2vInputs, SynthSpec
from booley.flows.synth.backends.yosys.core import (
    DEFAULT_FRONTEND,
    resolve_frontend,
    resolve_slang_options,
    synth_timing_config,
)
from booley.flows.synth.backends.yosys.discovery import resolve_liberty, resolve_liberty_lenient
from booley.flows.synth.mode import SYNTH_MODE_CHOICES, SynthMode
from booley.flows.synth.request import SynthRequest
from booley.flows.target_parameters import ParameterValue, vlogdefine_args, vlogparam_specs
from booley.fusesoc.target_setup import ResolvedTarget
from booley.targets.recipe_migrations import retired_option_message
from booley.targets.target_surface import SynthTools

from .ppa_config import PpaRecipe, resolve_ppa_recipe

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
    "effective_synth_mode",
    "resolve_synth_mode",
    "synth_target_tools",
    "synthesis_recipe_changes",
    "synthesis_recipe_fingerprint",
    "synthesis_recipe_snapshot",
    "synthesis_recipe_snapshot_fingerprint",
    "synthesis_spec",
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
        "synth_mode",
    )
    return argparse.Namespace(**dict.fromkeys(names))


@dataclass(frozen=True)
class _TargetRecipe:
    """The recipe a Target and one call select, before it is recorded or run."""

    flatten: bool
    synth_mode: SynthMode
    declared_mode: SynthMode
    ppa: PpaRecipe
    frontend: str
    slang_options: tuple[str, ...]

    def args(self) -> list[str]:
        """Return the recipe tokens the recipe evidence records."""
        return [
            "--flatten" if self.flatten else "--no-flatten",
            *self.ppa.args(),
            "--synth-mode",
            self.synth_mode,
            "--frontend",
            self.frontend,
            *(f"--slang-option={option}" for option in self.slang_options),
        ]


def _refuse_systemverilog(resolved: ResolvedTarget, *, target: str) -> None:
    """Raise :class:`BoundaryError` when a source the ``verilog`` frontend reads is SystemVerilog."""
    names = [
        f.name
        for f in resolved.rtl_hdl_source_files
        if f.file_type.startswith("systemVerilogSource")
    ]
    if names:
        raise BoundaryError(
            f"Target {target!r} has SystemVerilog sources ({', '.join(names[:3])}"
            f"{', ...' if len(names) > 3 else ''}), but frontend 'verilog' reads only plain "
            "Verilog: use frontend 'sv2v' or 'slang' for SystemVerilog"
        )


def _target_recipe(
    resolved: ResolvedTarget, args: SynthRequest | argparse.Namespace, *, target: str
) -> _TargetRecipe:
    """Resolve and validate the effective recipe of one Target."""
    recipe = dict(resolved.flow_options)
    declared = resolve_synth_mode(recipe, target=target)
    synth_mode = effective_synth_mode(declared, getattr(args, "synth_mode", None), target=target)
    cli_flatten = getattr(args, "flatten", None)
    flatten = (
        bool(cli_flatten)
        if cli_flatten is not None
        else require_bool(
            recipe, "flatten", default=True, field=f"Target {target!r} flow_options.flatten"
        )
    )
    field_prefix = f"Target {target!r} flow_options"
    ppa = resolve_ppa_recipe(recipe, args, synth_mode=declared, field_prefix=field_prefix)
    if synth_mode is not declared:
        # Validate the Target as authored, then drop its OpenROAD table: the
        # screening recipe runs no OpenROAD and records none of its settings.
        ppa.settings()
        recipe.pop("advanced_settings_openroad", None)
        ppa = resolve_ppa_recipe(recipe, args, synth_mode=synth_mode, field_prefix=field_prefix)
    frontend = (
        resolve_frontend(
            recipe,
            override=getattr(args, "frontend", None),
            field=f"Target {target!r} flow_options.frontend",
        )
        or DEFAULT_FRONTEND
    )
    if frontend == "verilog":
        _refuse_systemverilog(resolved, target=target)
    slang_options = resolve_slang_options(
        recipe, field=f"Target {target!r} flow_options.slang_options"
    )
    return _TargetRecipe(flatten, synth_mode, declared, ppa, frontend, tuple(slang_options))


def _spec_inputs(resolved: ResolvedTarget) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Return the Target's RTL sources and include directories, which must exist.

    Exits with an ``ERROR:`` message otherwise.
    """
    sources = tuple(f.absolute(resolved.build_root) for f in resolved.rtl_hdl_source_files)
    if not sources:
        sys.exit("ERROR: --extra-rtl is required (use with -t/--top to name the design).")
    if not resolved.toplevel:
        sys.exit("ERROR: -t/--top is required.")
    for path in sources:
        if not path.exists():
            sys.exit(f"ERROR: Extra RTL file not found: {path}")
    inc_dirs = resolved.rtl_include_dirs
    for path in inc_dirs:
        if not path.exists():
            sys.exit(f"ERROR: Include directory not found: {path}")
    return sources, inc_dirs


def sv2v_inputs(resolved: ResolvedTarget) -> Sv2vInputs:
    """What the sv2v command of *resolved* reads; planning checks no file exists."""
    return Sv2vInputs(
        tuple(f.absolute(resolved.build_root) for f in resolved.rtl_hdl_source_files),
        resolved.rtl_include_dirs,
        tuple(vlogdefine_args(resolved.parameters)),
    )


def _spec_params(parameters: Mapping[str, Any]) -> dict[str, str | ParameterValue]:
    """Keep a string or file value typed and whole; strip any other value."""
    return {
        name: value if value.is_string else value.value.strip()
        for name, value in vlogparam_specs(parameters).items()
    }


def synthesis_spec(
    resolved: ResolvedTarget,
    args: SynthRequest | argparse.Namespace,
    *,
    target: str,
    project_root: Path,
    report_paths: int,
) -> SynthSpec:
    """Return the inputs of the synthesis run of one resolved Target.

    The Flow's planning checks, which require a physical run's SDC, run first.
    *project_root* anchors the booley.toml lookup. Exits with an ``ERROR:``
    message on a missing source, include directory or Liberty file, or a
    refused ``[flows.synth.timing]`` key, and raises :class:`BoundaryError` on
    an invalid recipe; in-process callers catch ``SystemExit``.
    """
    sources, inc_dirs = _spec_inputs(resolved)
    recipe = _target_recipe(resolved, args, target=target)
    yosys, openroad = recipe.ppa.settings()
    sdc_files = resolved.sdc_files if recipe.synth_mode.runs_openroad else ()
    timing = synth_timing_config(
        mode=recipe.synth_mode,
        sdc=[str(f.absolute(resolved.build_root)) for f in sdc_files],
        ppa=openroad,
        report_paths=report_paths,
        legacy_utilization_fallback=False,
        legacy_repair_fallback=False,
        project_root=project_root,
    )
    return SynthSpec(
        design_name=resolved.toplevel,
        sources=sources,
        inc_dirs=inc_dirs,
        defines=tuple(vlogdefine_args(resolved.parameters)),
        params=_spec_params(resolved.parameters),
        liberty=resolve_liberty(None),
        liberty_found=True,
        flatten=recipe.flatten,
        abc_recipe=None if yosys.abc_recipe == "default" else yosys.abc_recipe,
        frontend=recipe.frontend,
        timing=timing,
        slang_options=recipe.slang_options,
        ppa_profile=recipe.ppa.profile,
        generic_abc_before_mapping=yosys.generic_abc_before_mapping,
        abc_script=yosys.abc_script,
        abc_delay_ps=yosys.abc_delay_ps,
        target=target,
    )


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


def effective_synth_mode(declared: SynthMode, requested: str | None, *, target: str) -> SynthMode:
    """Return the mode a run uses: the Target's, or logical when the call lowers it.

    Raises :class:`BoundaryError` when the call asks to raise a logical Target
    to physical, and :class:`ValueError` for an unknown *requested* mode.
    """
    if requested is None:
        return declared
    mode = SynthMode(requested)
    if mode is declared or declared.runs_openroad:
        return mode
    raise BoundaryError(
        f"synth_mode {requested!r} refused for Target {target!r}, which declares "
        f"{declared.value}: a per-call synth mode can only lower a physical Target to logical"
    )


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


def _effective_ppa_settings(recipe: _TargetRecipe) -> dict[str, Any]:
    """Return the settings the backend runs for *recipe*.

    The selected profile with the Target's and the call's overrides applied, so
    editing a profile table changes the fingerprint of every recipe whose
    settings in effect it changes. OpenROAD settings count only when the mode
    runs OpenROAD.
    """
    yosys, openroad = recipe.ppa.settings()
    settings: dict[str, Any] = {"yosys": jsonable(asdict(yosys))}
    if recipe.synth_mode.runs_openroad:
        settings["openroad"] = jsonable(asdict(openroad))
    return settings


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

    recipe = _target_recipe(resolved, args, target=target)
    synth_mode = recipe.synth_mode
    liberty, _found = resolve_liberty_lenient(None)
    override = (
        {
            "synth_mode_override": {
                "declared": recipe.declared_mode.value,
                "effective": synth_mode.value,
            }
        }
        if recipe.declared_mode is not synth_mode
        else {}
    )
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
        "recipe_args": recipe.args(),
        **override,
        "effective_ppa_settings": _effective_ppa_settings(recipe),
        "constraints": constraints,
        "technology": {
            "liberty": liberty.as_posix(),
            "physical_pdk": "nangate45" if synth_mode == SynthMode.PHYSICAL else None,
            **(
                {"physical_fanout_policy": "openroad-defaults-v2"}
                if synth_mode.runs_openroad
                else {}
            ),
        },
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
