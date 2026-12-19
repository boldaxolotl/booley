"""Validated concurrency settings from ``booley.toml [jobs]``."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from booley.config.eda import SUPPORTED_EDA_KINDS

#: Supported keys in ``booley.toml [jobs]``.
JOBS_KEYS = frozenset({"seats"})

#: The commercial EDA tools Booley provisions: the ones that take a licence seat.
#: Open-source tools have no Seat Cap.
LICENSED_EDA_TOOLS = SUPPORTED_EDA_KINDS


class SeatCapError(ValueError):
    """``[jobs]`` or ``[jobs.seats]`` is malformed, or a licensed tool a Job uses has no Seat Cap."""


def seat_cap_fix(tool: str) -> str:
    """The ``booley.toml`` entry that gives *tool* a Seat Cap (the Flow and Doctor both say it)."""
    return f"[jobs.seats] {tool} = <seats you own>"


def parse_seat_caps(data: Mapping[str, Any]) -> dict[str, int]:
    """Parse ``[jobs.seats]``: how many licence seats the user owns, per licensed tool.

    Absent reads as no Seat Caps. Raises :class:`SeatCapError` naming the key
    for a non-table ``[jobs]``, an unknown ``[jobs]`` key, a ``[jobs.seats]``
    that is not a table, a key that is not a licensed tool, or a count that is
    not a whole number of at least one.
    """
    section = data.get("jobs")
    if section is None:
        return {}
    if not isinstance(section, Mapping):
        raise SeatCapError("[jobs] must be a table")
    unknown = sorted(str(key) for key in section if key not in JOBS_KEYS)
    if unknown:
        raise SeatCapError(f"[jobs] has unknown key(s): {', '.join(unknown)}")
    if "seats" not in section:
        return {}
    table = section["seats"]
    if not isinstance(table, Mapping):
        raise SeatCapError(
            f"[jobs].seats must be a table such as {seat_cap_fix('vivado')}, got {table!r}"
        )
    caps: dict[str, int] = {}
    for tool, count in table.items():
        if tool not in LICENSED_EDA_TOOLS:
            raise SeatCapError(
                f"[jobs.seats].{tool}: not a licensed EDA tool; "
                f"Seat Caps apply to: {', '.join(sorted(LICENSED_EDA_TOOLS))}"
            )
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            raise SeatCapError(
                f"[jobs.seats].{tool} = {count!r} must be a positive whole number of seats"
            )
        caps[tool] = count
    return caps


def required_seats(tools: Iterable[str], data: Mapping[str, Any]) -> tuple[tuple[str, int], ...]:
    """The ``(tool, Seat Cap)`` pairs a Job that runs *tools* must hold a seat of.

    A Job that uses no licensed tool needs nothing and never reads the table, so
    a malformed ``[jobs.seats]`` refuses only Jobs that would use it (the schema
    audit reports the table itself). Raises :class:`SeatCapError` for the first
    tool without a Seat Cap: only the user knows how many licence seats they own.
    """
    used = tuple(tools)
    if not used:
        return ()
    caps = parse_seat_caps(data)
    missing = next((tool for tool in used if tool not in caps), None)
    if missing is not None:
        raise SeatCapError(
            f"{missing} has no Seat Cap; add {seat_cap_fix(missing)} to booley.toml "
            "(only you know how many licence seats you own)"
        )
    return tuple((tool, caps[tool]) for tool in used)
