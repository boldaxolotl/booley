"""Synth Waiver list: ``[[synth_waivers]]`` in ``booley.toml`` (ADR 0109).

A Synth Waiver names a module definition and a kind of structural finding the
Project accepts in it. Config parses the declarative list and builds nothing;
the synth and FPGA Flows match findings against it. The list is read only while
the ``synth-waivers`` Feature Flag is on.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from booley.config.feature_flags import feature_enabled

SYNTH_WAIVERS_FLAG = "synth-waivers"
SYNTH_WAIVERS_KEY = "synth_waivers"

_FIELDS = frozenset({"module", "kind", "reason"})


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
    raw = data[SYNTH_WAIVERS_KEY]
    if not isinstance(raw, list):
        raise SynthWaiverConfigError("[[synth_waivers]] must be an array of tables")
    waivers: list[SynthWaiver] = []
    first_seen: dict[tuple[str, SynthWaiverKind], int] = {}
    for number, entry in enumerate(raw, start=1):  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        waiver = _parse_entry(number, entry)  # pyright: ignore[reportUnknownArgumentType]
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
    if not isinstance(entry, dict):
        raise SynthWaiverConfigError(f"[[synth_waivers]] entry {number} must be a table")
    fields: dict[str, Any] = dict(entry)  # pyright: ignore[reportUnknownArgumentType]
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
