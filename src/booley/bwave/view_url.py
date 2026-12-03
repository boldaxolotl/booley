"""The view URL: the address of one scoped waveform view.

A view URL is a path and query without an origin. The format is fixed by
``tests/bwave/fixtures/view_urls.json``, which the page tests also read:

    /waveform?worktree=<path>&trace=<path>&row=<NAME%RADIX>...&ticks=<START>:<END>

``row`` repeats in display order and uses the engine's own ``-s`` form, the name
split at its last ``%``. ``ticks`` is a whole, non-empty tick window.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

VIEW_PATH = "/waveform"
RADIXES = ("h", "d", "b")
_PARAMS = frozenset({"worktree", "trace", "row", "ticks"})
_TICKS = re.compile(r"(0|[1-9][0-9]*):(0|[1-9][0-9]*)")


class ViewUrlError(ValueError):
    """A view selection or URL is not valid."""


@dataclass(frozen=True)
class ViewRow:
    """One signal row: an exact signal name and its radix."""

    name: str
    radix: str

    def __post_init__(self) -> None:
        if not self.name:
            raise ViewUrlError("row: the signal name must not be empty")
        if self.radix not in RADIXES:
            raise ViewUrlError(f"row: the radix must be one of {', '.join(RADIXES)}")


@dataclass(frozen=True)
class ViewSelection:
    """What a view shows: a trace in a worktree, its rows, and a tick window."""

    worktree: str
    trace: str
    rows: tuple[ViewRow, ...]
    start: int
    end: int

    def __post_init__(self) -> None:
        if not self.worktree:
            raise ViewUrlError("worktree: must not be empty")
        if not self.trace:
            raise ViewUrlError("trace: must not be empty")
        if not self.rows:
            raise ViewUrlError("row: at least one row is required")
        _require_window(self.start, self.end)


def view_url(selection: ViewSelection) -> str:
    """Return the canonical view URL of ``selection``."""
    pairs = [("worktree", selection.worktree), ("trace", selection.trace)]
    pairs += [("row", f"{row.name}%{row.radix}") for row in selection.rows]
    pairs.append(("ticks", f"{selection.start}:{selection.end}"))
    return f"{VIEW_PATH}?{urlencode(pairs, quote_via=quote, safe='/:')}"


def parse_view_url(url: str) -> ViewSelection:
    """Return the selection ``url`` addresses; the origin, if any, is ignored."""
    parts = urlsplit(url)
    if parts.path != VIEW_PATH:
        raise ViewUrlError(f"path: must be {VIEW_PATH}")
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if unknown := sorted({key for key, _ in pairs} - _PARAMS):
        raise ViewUrlError(f"{unknown[0]}: not a view URL parameter")
    worktree = _single(pairs, "worktree")
    trace = _single(pairs, "trace")
    start, end = parse_ticks(_single(pairs, "ticks"))
    rows = tuple(parse_row(value) for key, value in pairs if key == "row")
    return ViewSelection(worktree, trace, rows, start, end)


def parse_row(value: str) -> ViewRow:
    """The row ``value`` spells as ``NAME%RADIX``; the name ends at its last ``%``."""
    name, sep, radix = value.rpartition("%")
    if not sep:
        raise ViewUrlError("row: must be NAME%RADIX")
    return ViewRow(name, radix)


def parse_ticks(value: str) -> tuple[int, int]:
    """The tick window ``value`` spells as ``START:END``, with START below END."""
    match = _TICKS.fullmatch(value)
    if match is None:
        raise ViewUrlError("ticks: must be START:END in whole ticks")
    try:
        start, end = int(match[1]), int(match[2])
    except ValueError:  # more digits than Python's integer conversion limit
        raise ViewUrlError("ticks: too many digits") from None
    _require_window(start, end)
    return start, end


def _require_window(start: int, end: int) -> None:
    if not 0 <= start < end:
        raise ViewUrlError("ticks: must be START:END with 0 <= START < END")


def _single(pairs: list[tuple[str, str]], key: str) -> str:
    values = [value for name, value in pairs if name == key]
    if len(values) != 1:
        raise ViewUrlError(f"{key}: must appear exactly once")
    return values[0]
