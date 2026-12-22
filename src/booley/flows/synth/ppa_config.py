"""Boundary handling for generic synthesis profiles and backend overrides."""

from __future__ import annotations

import argparse
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from booley.core.boundary import (
    BoundaryError,
    as_positive_int,
    require_bool,
    require_dict,
    require_finite_number,
    require_opt_str,
)
from booley.flows import flow_inputs
from booley.flows.implementation_profiles import (
    DEFAULT_PPA_PROFILE,
    PPA_PROFILE_CHOICES,
    validate_ppa_profile,
)
from booley.flows.synth.backends.openroad import ppa as openroad_ppa
from booley.flows.synth.backends.yosys import ppa as yosys_ppa
from booley.flows.synth.mode import SynthMode
from booley.flows.synth.request import SynthRequest
from booley.flows.synth.timing import OpenRoadPpaSettings
from booley.targets.recipe_migrations import retired_option_message

_YOSYS_KEYS = {"abc_recipe", "abc_script", "generic_abc_before_mapping", "abc_delay_ps"}
_OPENROAD_KEYS = {
    "utilization_pct",
    "placement_density",
    "repair_setup",
    "repair_hold",
    "gate_cloning",
    "setup_margin_ns",
    "repair_tns_percent",
}


def add_ppa_arguments(parser: argparse.ArgumentParser) -> None:
    """Add generic profile and backend-expert per-call overrides."""
    parser.add_argument(
        "--ppa-profile",
        choices=PPA_PROFILE_CHOICES,
        default=None,
        help=flow_inputs.field_help(flow_inputs.SynthInput, "ppa_profile"),
    )
    parser.add_argument(
        "--abc-recipe",
        choices=("default", "balanced", "fast"),
        default=None,
        help=flow_inputs.field_help(flow_inputs.SynthInput, "abc_recipe"),
    )
    parser.add_argument(
        "--abc-script",
        default=None,
        help=flow_inputs.field_help(flow_inputs.SynthInput, "abc_script"),
    )
    _add_bool_pair(
        parser,
        "generic-abc-before-mapping",
        flow_inputs.field_help(flow_inputs.SynthInput, "generic_abc_before_mapping"),
    )
    parser.add_argument(
        "--abc-delay-ps",
        type=int,
        default=None,
        help=flow_inputs.field_help(flow_inputs.SynthInput, "abc_delay_ps"),
    )
    parser.add_argument(
        "--utilization-pct",
        type=float,
        default=None,
        help=flow_inputs.field_help(flow_inputs.SynthInput, "utilization_pct"),
    )
    parser.add_argument(
        "--placement-density",
        type=float,
        default=None,
        help=flow_inputs.field_help(flow_inputs.SynthInput, "placement_density"),
    )
    _add_bool_pair(
        parser, "repair-setup", flow_inputs.field_help(flow_inputs.SynthInput, "repair_setup")
    )
    _add_bool_pair(
        parser, "repair-hold", flow_inputs.field_help(flow_inputs.SynthInput, "repair_hold")
    )
    _add_bool_pair(
        parser, "gate-cloning", flow_inputs.field_help(flow_inputs.SynthInput, "gate_cloning")
    )
    parser.add_argument(
        "--setup-margin-ns",
        type=float,
        default=None,
        help=flow_inputs.field_help(flow_inputs.SynthInput, "setup_margin_ns"),
    )
    parser.add_argument(
        "--repair-tns-percent",
        type=float,
        default=None,
        help=flow_inputs.field_help(flow_inputs.SynthInput, "repair_tns_percent"),
    )


def _add_bool_pair(parser: argparse.ArgumentParser, option: str, description: str) -> None:
    """Add tri-state ``--foo``/``--no-foo`` arguments; *description* is its help text, describing ``--foo``."""
    dest = option.replace("-", "_")
    parser.add_argument(
        f"--{option}", dest=dest, action="store_true", default=None, help=description
    )
    parser.add_argument(f"--no-{option}", dest=dest, action="store_false")


def resolve_ppa_profile(
    recipe: Mapping[str, Any],
    args: SynthRequest | argparse.Namespace,
    *,
    field_prefix: str = "Target flow_options",
) -> str:
    """Return the profile a run uses: per-call ``--ppa-profile``, else the Target's."""
    return validate_ppa_profile(
        getattr(args, "ppa_profile", None) or recipe.get("ppa_profile", DEFAULT_PPA_PROFILE),
        field=f"{field_prefix}.ppa_profile",
    )


@dataclass(frozen=True)
class PpaOverride:
    """One expert override: the value the backend runs and its recipe text."""

    name: str
    value: str | int | float | bool
    args: tuple[str, ...]


@dataclass(frozen=True)
class PpaRecipe:
    """A PPA profile plus its overrides, in order; a later override wins."""

    profile: str
    overrides: tuple[PpaOverride, ...]

    def args(self) -> list[str]:
        """Return the recipe tokens the recipe evidence records."""
        tokens = [token for override in self.overrides for token in override.args]
        return ["--ppa-profile", self.profile, *tokens]

    def settings(self) -> tuple[yosys_ppa.YosysPpaSettings, OpenRoadPpaSettings]:
        """Return the Yosys and OpenROAD settings the backend runs.

        Raises :class:`BoundaryError` for a value the backend rejects.
        """
        values: dict[str, Any] = {override.name: override.value for override in self.overrides}
        yosys = yosys_ppa.with_yosys_overrides(
            yosys_ppa.yosys_profile(self.profile),
            **{name: value for name, value in values.items() if name in _YOSYS_KEYS},
        )
        openroad = openroad_ppa.with_openroad_overrides(
            openroad_ppa.openroad_profile(self.profile),
            **{name: value for name, value in values.items() if name in _OPENROAD_KEYS},
        )
        _validate_settings(yosys, openroad)
        return yosys, openroad


def _validate_settings(yosys: yosys_ppa.YosysPpaSettings, openroad: OpenRoadPpaSettings) -> None:
    """Range-check resolved PPA values before rendering backend commands."""
    if yosys.abc_delay_ps is not None and yosys.abc_delay_ps <= 0:
        raise BoundaryError("abc_delay_ps must be greater than zero")
    numeric = {
        "utilization_pct": openroad.utilization_pct,
        "placement_density": openroad.placement_density,
        "setup_margin_ns": openroad.setup_margin_ns,
        "repair_tns_percent": openroad.repair_tns_percent,
    }
    for name, value in numeric.items():
        if value is not None and not math.isfinite(value):
            raise BoundaryError(f"{name} must be a finite number")
    if not 0 < openroad.utilization_pct < 100:
        raise BoundaryError("utilization_pct must be between 0 and 100")
    if not 0 < openroad.placement_density <= 1:
        raise BoundaryError("placement_density must be in the range (0, 1]")
    if openroad.setup_margin_ns < 0:
        raise BoundaryError("setup_margin_ns must be non-negative")
    if openroad.repair_tns_percent is not None and not 0 <= openroad.repair_tns_percent <= 100:
        raise BoundaryError("repair_tns_percent must be between 0 and 100")


def resolve_ppa_recipe(
    recipe: Mapping[str, Any],
    args: SynthRequest | argparse.Namespace,
    *,
    synth_mode: SynthMode,
    field_prefix: str = "Target flow_options",
) -> PpaRecipe:
    """Resolve the profile and the config and call overrides of one recipe.

    A per-call profile selects a clean built-in profile, deliberately skipping
    project backend overrides. Per-call expert flags still apply afterward.
    """
    _reject_retired_subtables(recipe, field_prefix)
    yosys_cfg = _subtable(recipe, "advanced_settings_yosys", field_prefix=field_prefix)
    openroad_cfg = _subtable(recipe, "advanced_settings_openroad", field_prefix=field_prefix)
    _reject_unknown_keys(yosys_cfg, _YOSYS_KEYS, f"{field_prefix}.advanced_settings_yosys")
    _reject_unknown_keys(
        openroad_cfg, _OPENROAD_KEYS, f"{field_prefix}.advanced_settings_openroad"
    )
    if not synth_mode.runs_openroad and openroad_cfg:
        raise BoundaryError(
            f"{field_prefix}.advanced_settings_openroad cannot be set when synth_mode is logical"
        )

    profile = resolve_ppa_profile(recipe, args, field_prefix=field_prefix)
    overrides: list[PpaOverride] = []
    if getattr(args, "ppa_profile", None) is None:
        overrides += _yosys_config(
            yosys_cfg, args, section=f"{field_prefix}.advanced_settings_yosys"
        )
        overrides += _openroad_config(
            openroad_cfg, section=f"{field_prefix}.advanced_settings_openroad"
        )
    overrides += _cli_overrides(args)
    return PpaRecipe(profile, tuple(overrides))


def _reject_retired_subtables(recipe: Mapping[str, Any], field_prefix: str) -> None:
    """Hard-fail old expert table names with their exact replacements."""
    for key in ("yosys", "openroad"):
        if key in recipe:
            raise BoundaryError(retired_option_message(key, field_prefix))


def _subtable(
    cfg: Mapping[str, Any], key: str, *, field_prefix: str = "Target flow_options"
) -> dict[str, Any]:
    """Read an optional backend table strictly."""
    if key not in cfg:
        return {}
    return require_dict(cfg[key], field=f"{field_prefix}.{key}")


def _yosys_config(
    cfg: Mapping[str, Any], args: SynthRequest | argparse.Namespace, *, section: str
) -> list[PpaOverride]:
    """Validate the Target's Yosys expert overrides."""
    recipe = require_opt_str(cfg, "abc_recipe", field=f"{section}.abc_recipe")
    script = require_opt_str(cfg, "abc_script", field=f"{section}.abc_script")
    if recipe is not None and script is not None:
        raise BoundaryError(f"{section} cannot set both abc_recipe and abc_script")
    # Either per-call mapping control replaces the configured mapping control
    # as one semantic setting. Keeping both recipe and script would make the
    # backend reject the invocation instead of honoring CLI-last precedence.
    if (
        getattr(args, "abc_recipe", None) is not None
        or getattr(args, "abc_script", None) is not None
    ):
        recipe = None
        script = None
    overrides: list[PpaOverride] = []
    if recipe is not None:
        overrides.append(_value_override("abc_recipe", yosys_ppa.validate_abc_recipe(recipe)))
    if script is not None:
        overrides.append(_value_override("abc_script", yosys_ppa.validate_abc_script(script)))
    overrides += _bool_config(
        cfg, "generic_abc_before_mapping", field="generic_abc_before_mapping"
    )
    overrides += _positive_int_config(cfg, "abc_delay_ps", field="abc_delay_ps")
    return overrides


def _openroad_config(cfg: Mapping[str, Any], *, section: str) -> list[PpaOverride]:
    """Validate the Target's OpenROAD expert overrides."""
    return [
        *_number_config(cfg, "utilization_pct", positive=True, field=f"{section}.utilization_pct"),
        *_number_config(
            cfg, "placement_density", positive=True, field=f"{section}.placement_density"
        ),
        *_bool_config(cfg, "repair_setup", field=f"{section}.repair_setup"),
        *_bool_config(cfg, "repair_hold", field=f"{section}.repair_hold"),
        *_bool_config(cfg, "gate_cloning", field=f"{section}.gate_cloning"),
        *_number_config(cfg, "setup_margin_ns", field=f"{section}.setup_margin_ns"),
        *_number_config(cfg, "repair_tns_percent", field=f"{section}.repair_tns_percent"),
    ]


def _reject_unknown_keys(cfg: Mapping[str, Any], allowed: set[str], section: str) -> None:
    """Reject misspelled expert settings instead of silently ignoring them."""
    unknown = sorted(set(cfg) - allowed)
    if unknown:
        choices = ", ".join(sorted(allowed))
        raise BoundaryError(
            f"{section} unknown setting(s): {', '.join(unknown)}; valid settings: {choices}"
        )


def _value_override(name: str, value: str | int | float, text: str | None = None) -> PpaOverride:
    """An override recorded as ``--name text`` (by default, the value itself)."""
    option = f"--{name.replace('_', '-')}"
    return PpaOverride(name, value, (option, str(value) if text is None else text))


def _bool_override(name: str, value: bool) -> PpaOverride:
    """An override recorded as a positive or negative flag."""
    option = name.replace("_", "-")
    return PpaOverride(name, value, (f"--{option}" if value else f"--no-{option}",))


def _bool_config(cfg: Mapping[str, Any], key: str, *, field: str) -> list[PpaOverride]:
    """Read a strict boolean backend config."""
    if key not in cfg:
        return []
    return [_bool_override(key, require_bool(cfg, key, field=field))]


def _number_config(
    cfg: Mapping[str, Any], key: str, *, field: str, positive: bool = False
) -> list[PpaOverride]:
    """Read one strict finite backend numeric config."""
    if key not in cfg:
        return []
    value = require_finite_number(cfg[key], field=field)
    if positive and value <= 0:
        raise BoundaryError(f"{field} must be greater than zero")
    # The recipe evidence records the ``:g`` text, so that rounded number is what runs.
    text = f"{value:g}"
    return [_value_override(key, float(text), text)]


def _positive_int_config(cfg: Mapping[str, Any], key: str, *, field: str) -> list[PpaOverride]:
    """Read one strictly positive integer backend config."""
    if key not in cfg:
        return []
    value = cfg[key]
    if as_positive_int(value, 0) == 0:
        raise BoundaryError(f"{field} must be a positive integer, got {value!r}")
    return [_value_override(key, int(value), str(value))]


def _cli_overrides(args: SynthRequest | argparse.Namespace) -> list[PpaOverride]:
    """Collect explicit per-call expert overrides, which follow the config ones."""
    overrides: list[PpaOverride] = []
    for name in ("abc_recipe", "abc_script", "abc_delay_ps"):
        value = getattr(args, name, None)
        if value is not None:
            overrides.append(_value_override(name, value))
    for name in ("generic_abc_before_mapping", "repair_setup", "repair_hold", "gate_cloning"):
        value = getattr(args, name, None)
        if value is not None:
            overrides.append(_bool_override(name, bool(value)))
    for name in ("utilization_pct", "placement_density", "setup_margin_ns", "repair_tns_percent"):
        value = getattr(args, name, None)
        if value is not None:
            overrides.append(_value_override(name, float(value), str(value)))
    return overrides
