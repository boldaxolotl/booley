"""Booley Flow configuration helpers and retired-name tables."""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

# Specialists that became Flows, by the Flow that replaced them.
RETIRED_SPECIALIST_TO_FLOW: dict[str, str] = {"mutation_tester": "mutation"}
DEFAULT_TARGET_KEY = "default_target"
RETIRED_TARGET_KEY = "target"


def config_section(flows: Mapping[str, object], name: str) -> dict[str, object]:
    """Return a Flow's config table."""
    raw = flows.get(name)
    if not isinstance(raw, Mapping):
        return {}
    return {
        key: value
        for key, value in cast(Mapping[object, object], raw).items()
        if isinstance(key, str)
    }
