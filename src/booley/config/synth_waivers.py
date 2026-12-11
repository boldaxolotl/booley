"""Synth Waiver list: ``[[synth_waivers]]`` in ``booley.toml`` (ADR 0109).

A Synth Waiver names a module definition and a kind of structural finding the
Project accepts in it. Config parses the declarative list and builds nothing;
the synth and FPGA Flows match findings against it. The list is read only while
the ``synth-waivers`` Feature Flag is on; the Flow-wide counts it replaces are
then refused.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from booley.config.feature_flags import feature_enabled
from booley.core.boundary import BoundaryError, require_dict, require_list

SYNTH_WAIVERS_FLAG = "synth-waivers"
SYNTH_WAIVERS_KEY = "synth_waivers"

_FIELDS = frozenset({"module", "kind", "reason"})

# ``[flows.<flow>]`` counts Synth Waivers replace, and what each one counted.
RETIRED_COUNT_KEYS = {"expected_latches": "latches", "expected_comb_loops": "combinational loops"}


class SynthWaiverKind(StrEnum):
    """The structural findings a Synth Waiver can cover."""

    LATCH = "latch"
    COMB_LOOP = "comb_loop"


@dataclass(frozen=True)
class SynthWaiver:
    """One accepted finding kind in one module definition."""

    module: str
    kind: SynthWaiverKind
    reason: str


class SynthWaiverConfigError(ValueError):
    """``booley.toml`` ``[[synth_waivers]]`` is invalid."""


def parse_synth_waivers(
    data: Mapping[str, Any], enabled: frozenset[str]
) -> tuple[SynthWaiver, ...]:
    """The Synth Waivers in file order; none, unread, while the flag is off."""
    if not feature_enabled(SYNTH_WAIVERS_FLAG, enabled) or SYNTH_WAIVERS_KEY not in data:
        return ()
    try:
        raw = require_list(data[SYNTH_WAIVERS_KEY], field="[[synth_waivers]]")
    except BoundaryError as exc:
        raise SynthWaiverConfigError(str(exc)) from exc
    waivers: list[SynthWaiver] = []
    first_seen: dict[tuple[str, SynthWaiverKind], int] = {}
    for number, entry in enumerate(raw, start=1):
        waiver = _parse_entry(number, entry)
        identity = (waiver.module, waiver.kind)
        if identity in first_seen:
            raise SynthWaiverConfigError(
                f"[[synth_waivers]] entry {number} repeats entry {first_seen[identity]} "
                f"(module {waiver.module!r}, kind {waiver.kind.value!r})"
            )
        first_seen[identity] = number
        waivers.append(waiver)
    return tuple(waivers)


def _entry_name(number: int, entry: Mapping[str, Any]) -> str:
    name = f"[[synth_waivers]] entry {number}"
    module, kind = entry.get("module"), entry.get("kind")
    if isinstance(module, str) and isinstance(kind, str):
        name += f" (module {module!r}, kind {kind!r})"
    return name


def _parse_entry(number: int, entry: object) -> SynthWaiver:
    try:
        fields: dict[str, Any] = require_dict(entry, field=f"[[synth_waivers]] entry {number}")
    except BoundaryError as exc:
        raise SynthWaiverConfigError(str(exc)) from exc
    name = _entry_name(number, fields)
    unknown = sorted(set(fields) - _FIELDS)
    missing = sorted(_FIELDS - set(fields))
    if unknown or missing:
        problems = [f"unknown {key!r}" for key in unknown] + [
            f"missing {key!r}" for key in missing
        ]
        raise SynthWaiverConfigError(
            f"{name}: fields are exactly module, kind and reason ({', '.join(problems)})"
        )
    for key in ("module", "reason"):
        value = fields[key]
        if not isinstance(value, str) or not value.strip():
            raise SynthWaiverConfigError(f"{name}: {key} must be a non-empty string")
    kinds = sorted(kind.value for kind in SynthWaiverKind)
    if fields["kind"] not in kinds:
        raise SynthWaiverConfigError(f"{name}: kind must be one of {', '.join(kinds)}")
    return SynthWaiver(fields["module"], SynthWaiverKind(fields["kind"]), fields["reason"])


def refused_count_keys(section: Mapping[str, object]) -> tuple[str, ...]:
    """The retired counts a ``[flows.<flow>]`` table sets; refused while the flag is on."""
    return tuple(key for key in RETIRED_COUNT_KEYS if key in section)


def refused_count_key_message(flow: str, key: str) -> str:
    """Why ``[flows.<flow>].<key>`` is refused, and the entries that replace it."""
    return (
        f"booley.toml [flows.{flow}].{key} is refused while the {SYNTH_WAIVERS_FLAG} "
        f"Feature Flag is on: delete it and list each module allowed to hold "
        f"{RETIRED_COUNT_KEYS[key]} as a [[synth_waivers]] entry (module, kind, reason)"
    )
