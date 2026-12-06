"""The view URL: the address of one scoped waveform view.

A view URL is a path and query without an origin. The format is fixed by
``tests/bwave/fixtures/view_urls.json``, which the page tests also read. It has
two mutually exclusive forms — an inline selection or a stored view record:

    /waveform?worktree=<path>&trace=<path>&row=<NAME%RADIX>...&ticks=<START>:<END>
    /waveform?worktree=<path>&record=<32-hex-id>

``row`` repeats in display order and uses the engine's own ``-s`` form, the name
split at its last ``%`` (with optional ``@COLOR``). Optional ``group``, ``marker``,
``bracket``, and ``cursor`` parameters extend the view. ``ticks`` is a whole, non-empty tick window.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from booley.core.boundary import BoundaryError, as_str, require_dict, require_int, require_list

VIEW_PATH = "/waveform"
VIEW_OPEN_PATH = "/waveform/open"
MAX_VIEW_ROWS = 256
MAX_INLINE_URL_LENGTH = 2000
DEFAULT_SIGNAL_CAP = 64
RADIXES = ("h", "d", "b")
COLORS = ("red", "blue", "green")
_INLINE_ONLY_PARAMS = frozenset({"trace", "row", "group", "ticks", "marker", "bracket", "cursor"})
_PARAMS = frozenset({"worktree", "record", *_INLINE_ONLY_PARAMS})
_RECORD_ID = re.compile(r"[0-9a-f]{32}")
_TICK = re.compile(r"(0|[1-9][0-9]*)")
_TICKS = re.compile(r"(0|[1-9][0-9]*):(0|[1-9][0-9]*)")


class ViewUrlError(ValueError):
    """A view selection or URL is not valid."""


def is_valid_record_id(value: str) -> bool:
    """Whether *value* is a 32-character lowercase hexadecimal view-record id."""
    return _RECORD_ID.fullmatch(value) is not None


@dataclass(frozen=True)
class ViewRecordRef:
    """A short URL reference to one stored view record of a worktree."""

    worktree: str
    record: str

    def __post_init__(self) -> None:
        if not self.worktree:
            raise ViewUrlError("worktree: must not be empty")
        if not is_valid_record_id(self.record):
            raise ViewUrlError("record: must be 32 lowercase hexadecimal characters")


@dataclass(frozen=True)
class ViewRow:
    """One signal row: an exact signal name, its radix, and optional color."""

    name: str
    radix: str
    color: str | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ViewUrlError("row: the signal name must not be empty")
        if self.radix not in RADIXES:
            raise ViewUrlError(f"row: the radix must be one of {', '.join(RADIXES)}")
        if self.color is not None and self.color not in COLORS:
            raise ViewUrlError(f"row: the color must be one of {', '.join(COLORS)}")


@dataclass(frozen=True)
class ViewGroup:
    """One named group of rows in display order."""

    name: str
    rows: tuple[ViewRow, ...]

    def __post_init__(self) -> None:
        if not self.name or not self.rows:
            raise ViewUrlError("group: name and at least one row are required")


@dataclass(frozen=True)
class ViewMarker:
    """One registered Marker at a whole tick."""

    name: str
    tick: int

    def __post_init__(self) -> None:
        if not self.name:
            raise ViewUrlError("marker: the marker name must not be empty")
        _require_tick(self.tick, "marker")


@dataclass(frozen=True)
class ViewBracket:
    """One highlighted tick interval."""

    start: int
    end: int

    def __post_init__(self) -> None:
        _require_window(self.start, self.end, "bracket")


@dataclass(frozen=True)
class ViewSelection:
    """What a view shows: a trace in a worktree, its rows, and a tick window."""

    worktree: str
    trace: str
    rows: tuple[ViewRow, ...]
    start: int
    end: int
    groups: tuple[ViewGroup, ...] = ()
    markers: tuple[ViewMarker, ...] = ()
    bracket: ViewBracket | None = None
    cursor: int | None = None

    def __post_init__(self) -> None:
        if not self.worktree:
            raise ViewUrlError("worktree: must not be empty")
        if not self.trace:
            raise ViewUrlError("trace: must not be empty")
        if not self.rows and not self.groups:
            raise ViewUrlError("row: at least one row is required")
        _require_window(self.start, self.end)
        if self.cursor is not None:
            _require_tick(self.cursor, "cursor")

    @property
    def all_rows(self) -> tuple[ViewRow, ...]:
        return (*self.rows, *(row for group in self.groups for row in group.rows))


def _row_str(row: ViewRow) -> str:
    return f"{row.name}%{row.radix}" + (f"@{row.color}" if row.color is not None else "")


def waveform_open_url(worktree: str, trace: str) -> str:
    """Return the Dashboard redirect URL that opens *trace* of *worktree* with default rows."""
    if not worktree:
        raise ViewUrlError("worktree: must not be empty")
    if not trace:
        raise ViewUrlError("trace: must not be empty")
    pairs = [("worktree", worktree), ("trace", trace)]
    return f"{VIEW_OPEN_PATH}?{urlencode(pairs, quote_via=quote, safe='/:')}"


def view_url(selection: ViewSelection | ViewRecordRef) -> str:
    """Return the canonical view URL of ``selection``."""
    if isinstance(selection, ViewRecordRef):
        pairs = [("worktree", selection.worktree), ("record", selection.record)]
        return f"{VIEW_PATH}?{urlencode(pairs, quote_via=quote, safe='/:')}"
    pairs = [("worktree", selection.worktree), ("trace", selection.trace)]
    pairs += [("row", _row_str(row)) for row in selection.rows]
    for group in selection.groups:
        pairs += [("group", group.name), *(("row", _row_str(r)) for r in group.rows)]
    pairs.append(("ticks", f"{selection.start}:{selection.end}"))
    pairs += [("marker", f"{m.name}:{m.tick}") for m in selection.markers]
    if selection.bracket is not None:
        pairs.append(("bracket", f"{selection.bracket.start}:{selection.bracket.end}"))
    if selection.cursor is not None:
        pairs.append(("cursor", str(selection.cursor)))
    return f"{VIEW_PATH}?{urlencode(pairs, quote_via=quote, safe='/:')}"


def parse_view_url(url: str) -> ViewSelection | ViewRecordRef:
    """Return the selection or record reference ``url`` addresses; any origin is ignored."""
    parts = urlsplit(url)
    if parts.path != VIEW_PATH:
        raise ViewUrlError(f"path: must be {VIEW_PATH}")
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    keys = {key for key, _ in pairs}
    if unknown := sorted(keys - _PARAMS):
        raise ViewUrlError(f"{unknown[0]}: not a view URL parameter")
    if "record" in keys:
        if keys & _INLINE_ONLY_PARAMS:
            raise ViewUrlError("record: cannot be combined with inline selection parameters")
        return ViewRecordRef(_single(pairs, "worktree"), _single(pairs, "record"))
    worktree = _single(pairs, "worktree")
    trace = _single(pairs, "trace")
    start, end = parse_ticks(_single(pairs, "ticks"))
    rows, groups = _parse_rows_and_groups(pairs)
    markers = tuple(parse_marker(v) for k, v in pairs if k == "marker")
    bracket = parse_bracket(v) if (v := _opt(pairs, "bracket")) is not None else None
    cursor = parse_cursor(v) if (v := _opt(pairs, "cursor")) is not None else None
    return ViewSelection(worktree, trace, rows, start, end, groups, markers, bracket, cursor)


def parse_row(value: str) -> ViewRow:
    """The row ``value`` spells as ``NAME%RADIX[@COLOR]``; the name ends at its last ``%``."""
    name, sep, suffix = value.rpartition("%")
    if not sep:
        raise ViewUrlError("row: must be NAME%RADIX[@COLOR]")
    radix, has_at, color = suffix.partition("@")
    return ViewRow(name, radix, color if has_at else None)


def parse_ticks(value: str, label: str = "ticks") -> tuple[int, int]:
    """The tick window ``value`` spells as ``START:END``, with START below END."""
    match = _TICKS.fullmatch(value)
    if match is None:
        raise ViewUrlError(f"{label}: must be START:END in whole ticks")
    try:
        start, end = int(match[1]), int(match[2])
    except ValueError:  # more digits than Python's integer conversion limit
        raise ViewUrlError(f"{label}: too many digits") from None
    _require_window(start, end, label)
    return start, end


def parse_bracket(value: str) -> ViewBracket:
    return ViewBracket(*parse_ticks(value, "bracket"))


def parse_marker(value: str) -> ViewMarker:
    name, sep, raw_tick = value.rpartition(":")
    if not sep:
        raise ViewUrlError("marker: must be NAME:TICK")
    return ViewMarker(name, _parse_tick(raw_tick, "marker"))


def parse_cursor(value: str, label: str = "cursor") -> int:
    return _parse_tick(value, label)


def _parse_rows_and_groups(
    pairs: list[tuple[str, str]],
) -> tuple[tuple[ViewRow, ...], tuple[ViewGroup, ...]]:
    rows: list[ViewRow] = []
    groups: list[ViewGroup] = []
    cur: str | None = None
    g_rows: list[ViewRow] = []
    for key, value in pairs:
        if key == "group":
            if cur is not None:
                groups.append(ViewGroup(cur, tuple(g_rows)))
                g_rows = []
            cur = value
        elif key == "row":
            (rows if cur is None else g_rows).append(parse_row(value))
    if cur is not None:
        groups.append(ViewGroup(cur, tuple(g_rows)))
    return tuple(rows), tuple(groups)


def _parse_tick(value: str, label: str) -> int:
    if _TICK.fullmatch(value) is None:
        raise ViewUrlError(f"{label}: must be a whole tick >= 0")
    try:
        return int(value)
    except ValueError:  # more digits than Python's integer conversion limit
        raise ViewUrlError(f"{label}: too many digits") from None


def _require_tick(tick: int, label: str) -> None:
    try:
        if require_int(tick, field=label) < 0:
            raise ViewUrlError(f"{label}: must be a whole tick >= 0")
    except BoundaryError:
        raise ViewUrlError(f"{label}: must be a whole tick >= 0") from None


def _require_window(start: int, end: int, label: str = "ticks") -> None:
    try:
        start_int = require_int(start, field=label)
        end_int = require_int(end, field=label)
    except BoundaryError:
        raise ViewUrlError(f"{label}: must be START:END with 0 <= START < END") from None
    if not 0 <= start_int < end_int:
        raise ViewUrlError(f"{label}: must be START:END with 0 <= START < END")


def _single(pairs: list[tuple[str, str]], key: str) -> str:
    values = [value for name, value in pairs if name == key]
    if len(values) != 1:
        raise ViewUrlError(f"{key}: must appear exactly once")
    return values[0]


def _opt(pairs: list[tuple[str, str]], key: str) -> str | None:
    values = [value for name, value in pairs if name == key]
    if len(values) > 1:
        raise ViewUrlError(f"{key}: must appear at most once")
    return values[0] if values else None


def default_view_rows(
    signal_names: Sequence[str],
    *,
    scope_prefix: str = "",
    clock: str | None = None,
    cap: int = DEFAULT_SIGNAL_CAP,
    include_clock: bool = True,
) -> tuple[ViewRow, ...]:
    """Select the default rows: optional clock, then sorted shallowest-scope signals up to *cap*."""
    try:
        cap_int = require_int(cap, field="cap")
    except BoundaryError as exc:
        raise ViewUrlError("cap: must be a positive integer") from exc
    if cap_int <= 0:
        raise ViewUrlError("cap: must be a positive integer")
    prefix = f"{scope_prefix}." if scope_prefix else ""
    rel_names = [n for n in signal_names if n]
    if not rel_names:
        raise ViewUrlError("signals: at least one signal is required")
    min_depth = min(n.count(".") for n in rel_names)
    top = sorted({f"{prefix}{n}" for n in rel_names if n.count(".") == min_depth})
    ordered = [clock, *(n for n in top if n != clock)] if include_clock and clock else top
    return tuple(ViewRow(name, "h") for name in ordered[:cap_int])


def default_view_selection(
    worktree: str,
    trace: str,
    listing: Mapping[str, Any],
    *,
    cap: int = DEFAULT_SIGNAL_CAP,
    include_clock: bool = True,
) -> ViewSelection:
    """Build the default ``ViewSelection`` from a complete ``bwave list --format json`` ``data``."""
    try:
        data = require_dict(listing, field="listing")
        raw_signals = require_list(data.get("signals"), field="signals")
        if (raw_count := data.get("signal_count")) is not None and (
            signal_count := require_int(raw_count, field="signal_count")
        ) > len(raw_signals):
            raise ViewUrlError(
                f"listing: truncated ({len(raw_signals)} of {signal_count} signals)"
            )
        names = [
            n for s in raw_signals if (n := as_str(require_dict(s, field="signal").get("name")))
        ]
        total_ticks = require_int(data.get("total_ticks"), field="total_ticks")
    except BoundaryError as exc:
        raise ViewUrlError(str(exc)) from exc
    if total_ticks < 0:
        raise ViewUrlError("total_ticks: must be >= 0")
    rows = default_view_rows(
        names,
        scope_prefix=as_str(data.get("scope_prefix")) or "",
        clock=as_str(data.get("clock")) or None,
        cap=cap,
        include_clock=include_clock,
    )
    return ViewSelection(worktree, trace, rows, 0, max(1, total_ticks))
