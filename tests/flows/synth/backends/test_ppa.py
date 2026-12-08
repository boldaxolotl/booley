"""Profile translations and expert-override validation."""

from __future__ import annotations

import argparse
import re

import pytest

from booley.core.boundary import BoundaryError
from booley.flows.implementation_profiles import validate_ppa_profile
from booley.flows.synth import ppa_config
from booley.flows.synth.backends.openroad import ppa as openroad_ppa
from booley.flows.synth.backends.yosys import ppa
from booley.flows.synth.mode import SynthMode
from booley.flows.synth.recipe import default_recipe_args


@pytest.mark.parametrize(
    ("profile", "abc", "util", "density"),
    [
        ("compact", "default", 40.0, 0.65),
        ("balanced", "balanced", 50.0, 0.80),
        ("max_frequency", "balanced", 40.0, 0.70),
    ],
)
def test_profile_backend_translations(profile, abc, util, density):
    assert ppa.yosys_profile(profile).abc_recipe == abc
    openroad = openroad_ppa.openroad_profile(profile)
    assert openroad.utilization_pct == util
    assert openroad.placement_density == density


def test_invalid_profile_rejected():
    with pytest.raises(BoundaryError, match="must be one of"):
        validate_ppa_profile("small")


def test_raw_abc_script_must_not_be_empty():
    with pytest.raises(BoundaryError, match="non-empty"):
        ppa.validate_abc_script("+")


@pytest.mark.parametrize("profile", [None, "balanced"])
def test_target_fanout_is_unknown_with_or_without_profile_override(profile):
    with pytest.raises(BoundaryError, match=r"unknown setting.*max_fanout"):
        ppa_config.resolve_ppa_recipe(
            {"advanced_settings_openroad": {"max_fanout": 50}},
            argparse.Namespace(ppa_profile=profile),
            synth_mode=SynthMode.PHYSICAL,
        )


@pytest.mark.parametrize("value", [True, 1.5, 0, -1])
def test_abc_delay_must_be_a_positive_integer(value):
    message = f"abc_delay_ps must be a positive integer, got {value!r}"
    with pytest.raises(BoundaryError, match=re.escape(message)):
        ppa_config.resolve_ppa_recipe(
            {"advanced_settings_yosys": {"abc_delay_ps": value}},
            argparse.Namespace(ppa_profile=None),
            synth_mode=SynthMode.LOGICAL,
        )


@pytest.mark.parametrize(
    ("call", "message"),
    [
        ({"utilization_pct": float("nan")}, "utilization_pct must be a finite number"),
        ({"placement_density": float("inf")}, "placement_density must be a finite number"),
        ({"setup_margin_ns": float("nan")}, "setup_margin_ns must be a finite number"),
        ({"repair_tns_percent": float("-inf")}, "repair_tns_percent must be a finite number"),
        ({"abc_recipe": "fast", "abc_script": "+strash"}, "mutually exclusive"),
    ],
    ids=["utilization", "density", "margin", "tns", "abc-controls"],
)
def test_invalid_cli_overrides_are_rejected(call, message):
    args = default_recipe_args()
    vars(args).update(call)

    with pytest.raises(BoundaryError, match=message):
        ppa_config.resolve_ppa_recipe({}, args, synth_mode=SynthMode.PHYSICAL).settings()
