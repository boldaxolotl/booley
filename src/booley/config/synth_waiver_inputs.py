"""Declarative configuration for Synth Waivers (ADR 0106)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from booley.config.coverage_waiver_inputs import WaiverAnchor, parse_waiver_directory_table
from booley.config.feature_flags import feature_enabled

SYNTH_WAIVERS_FLAG = "synth-waivers"


@dataclass(frozen=True)
class SynthWaiverConfig:
    """Explicit repository anchor and safe relative Synth Waiver directory."""

    anchor: WaiverAnchor
    directory: str


def parse_synth_waiver_config(
    config: Mapping[str, object], features: frozenset[str]
) -> SynthWaiverConfig | None:
    """Parse the optional ``[synth_waivers]`` table; None while the Feature Flag is off."""
    if not feature_enabled(SYNTH_WAIVERS_FLAG, features) or "synth_waivers" not in config:
        return None
    return SynthWaiverConfig(
        *parse_waiver_directory_table(config["synth_waivers"], "synth_waivers")
    )
