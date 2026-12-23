"""Signal, group, and time selection for the Waveform Viewer helper (`bwave gui`)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import NamedTuple

from booley.bwave import native_query, view_url
from booley.bwave.native_query import exit_usage
from booley.bwave.sessions import MarkerLookup, alias_markers
from booley.bwave.waveform_store import EXIT_USAGE
from booley.core.boundary import is_str_list

# Cap on the glob expansion of `gui --signals`. A selection of hundreds of
# signals is a query bug, so overflow is a hard error, not a silent truncation.
GUI_SIGNAL_CAP = view_url.DEFAULT_SIGNAL_CAP

# Trailing bit range on a bwave signal name: "[7:0]" (vector) or "[3]" (bit).
_BIT_RANGE_RE = re.compile(r"\[(\d+)(?::(\d+))?\]$")

_RADIX_FORMATS = {"b": "binary", "h": "hexadecimal", "d": "decimal"}
# The semantic colors a `@COLOR` suffix may name.
_WAVEFORM_COLORS = frozenset({"red", "blue", "green"})


class _DisplaySelector(NamedTuple):
    """One signal glob plus optional human-presentation metadata."""

    glob: str
    number_format: str | None
    color: str | None


class _OpenSignal(NamedTuple):
    """One requested signal: its bare path plus the bit range split off its name.

    bwave names a vector `tb.dut.state[3:0]` — the VCD/FST bit-range token
    joined onto the leaf. The plan keeps the bare path and the range as
    separate msb/lsb fields, and keeps the raw name as *fallback* for the one
    case the string cannot settle: a 1-bit `foo[3]` may equally be an
    identifier with a bracket in it (an unpacked-array element like `mem[0]`).
    """

    bwave_name: str  # as `bwave list` prints it — what the user recognizes
    instance_path: str  # bare path without the bit range
    msb: int | None
    lsb: int | None
    fallback: str | None  # the whole name, when a 1-bit bracket may be part of it
    number_format: str | None = None
    color: str | None = None


class _OpenGroup(NamedTuple):
    """One requested named group and its resolved signals."""

    name: str
    signals: list[_OpenSignal]


def _split_bit_range(name: str, width: int | None) -> _OpenSignal:
    """Split a bwave signal name into its bare path and bit range."""
    match = _BIT_RANGE_RE.search(name)
    if match is None:
        return _OpenSignal(name, name, None, None, None)
    bare = name[: match.start()]
    msb = int(match.group(1))
    if match.group(2) is not None:  # "[7:0]" — a colon is never an identifier
        return _OpenSignal(name, bare, msb, int(match.group(2)), None)
    # Single index. bwave only ever appends one to a 1-bit var, so anything
    # wider is an identifier that happens to end in a bracket — leave it whole.
    if width is not None and width > 1:
        return _OpenSignal(name, name, None, None, None)
    return _OpenSignal(name, bare, msb, msb, fallback=name)


def _parse_display_selector(spec: str, *, option: str) -> _DisplaySelector:
    """Parse ``GLOB[%RADIX][@COLOR]`` before passing the glob to B-Wave."""
    raw = spec.strip()
    if "@" in raw and "%" in raw and raw.rfind("@") < raw.rfind("%"):
        exit_usage(f"ERROR: radix must precede color in {option} {spec!r}; use GLOB%RADIX@COLOR")
    color: str | None = None
    if "@" in raw:
        raw, _separator, color = raw.rpartition("@")
        color = color.lower()
        if color not in _WAVEFORM_COLORS:
            exit_usage(
                f"ERROR: unknown waveform color '@{color}' in {option} {spec!r}; "
                "valid colors are @red, @blue, @green"
            )
    number_format: str | None = None
    if "%" in raw:
        raw, _separator, radix = raw.rpartition("%")
        number_format = _RADIX_FORMATS.get(radix.lower())
        if number_format is None:
            exit_usage(
                f"ERROR: unknown radix suffix '%{radix}' in {option} {spec!r}; "
                "valid radixes are %b, %h, %d"
            )
    if not raw:
        exit_usage(f"ERROR: {option} needs a non-empty signal glob before its display suffix")
    return _DisplaySelector(raw, number_format, color)


def _with_selector_style(
    signal: _OpenSignal, selector: _DisplaySelector | _OpenSignal
) -> _OpenSignal:
    """Overlay only the presentation properties explicitly requested."""
    return signal._replace(
        number_format=selector.number_format or signal.number_format,
        color=selector.color or signal.color,
    )


def _clock_of(data: dict) -> _OpenSignal | None:
    """The clock the Rust binary detected, from a `list` envelope.

    Reusing its detection (which honors `--clock`) beats re-deriving "1-bit and
    named *clk*" Python-side. None on an async trace with no clock.
    """
    name = data.get("clock")
    if not isinstance(name, str) or not name:
        return None
    return _split_bit_range(name, 1)  # a detected clock is 1-bit by construction


def _resolve_signal_globs(
    trace: str, globs: list[str], cap: int, *, option: str = "--signals"
) -> tuple[list[_OpenSignal], dict]:
    """Resolve each selector through B-Wave, then attach its presentation.

    B-Wave remains the only owner of signal-pattern semantics. In particular,
    trailing Verilog indices such as ``words[56]`` are literals there but
    character classes to Python glob implementations. Resolving one selector
    per query preserves that contract without reimplementing its matcher.
    """
    selectors = [_parse_display_selector(glob, option=option) for glob in globs]
    listing: dict | None = None
    signals: dict[str, _OpenSignal] = {}
    unmatched: list[str] = []
    suggestions: list[str] = []
    for selector in selectors:
        envelope = native_query.list_envelope(trace, [selector.glob])
        data = envelope["data"]
        if listing is None:
            listing = data
        if not data.get("signals"):
            unmatched.append(selector.glob)
            hinted = data.get("suggestions")
            if is_str_list(hinted) and hinted:
                suggestions.append("did you mean " + ", ".join(f"'{s}'" for s in hinted) + "?")
        prefix = data.get("scope_prefix") or ""
        for sig in data.get("signals", []):
            name = sig.get("name")
            if not isinstance(name, str):
                continue
            full = f"{prefix}.{name}" if prefix else name
            width = sig.get("width")
            signal = signals.get(full) or _split_bit_range(
                full, width if isinstance(width, int) else None
            )
            signals[full] = _with_selector_style(signal, selector)
    if not signals:
        # Same wording class and exit code as the native total-miss error.
        pat = ", ".join(f"'{g}'" for g in globs)
        hint = f"; {' '.join(suggestions)}" if suggestions else ""
        exit_usage(f"ERROR: no signals match {option} {pat} in {trace}{hint}")
    for glob in unmatched:
        # Like the Rust partial miss: the other selectors still show.
        print(f"WARNING: no signals match {option} '{glob}'; not shown", file=sys.stderr)
    resolved = list(signals.values())
    if len(resolved) > cap:
        head = "\n".join(f"  {signal.bwave_name}" for signal in resolved[:5])
        exit_usage(
            f"ERROR: {option} matches {len(resolved)} signals (cap {cap}); first matches:\n"
            f"{head}\n"
            "Narrow the glob, or raise the cap with --max-signals if you really "
            "want them all."
        )
    assert listing is not None
    return resolved, listing


def _parse_group_spec(spec: str) -> tuple[str, str]:
    """Parse one ``NAME=GLOB`` group argument at the CLI boundary."""
    name, separator, glob = spec.partition("=")
    name = name.strip()
    glob = glob.strip()
    if not separator or not name or not glob:
        exit_usage(f"ERROR: --group takes NAME=GLOB with both parts non-empty (got {spec!r})")
    if len(name) > 80 or any(ord(char) < 32 or char in "<>&" for char in name):
        exit_usage(
            "ERROR: --group NAME must be at most 80 characters and cannot contain "
            f"control characters or <, >, &: {name!r}"
        )
    return name, glob


def _resolve_signal_groups(
    trace: str, specs: list[str], cap: int
) -> tuple[list[_OpenGroup], dict | None]:
    """Resolve repeatable named groups, merging repeated names in input order."""
    by_name: dict[str, list[_OpenSignal]] = {}
    listing: dict | None = None
    seen: set[str] = set()
    for spec in specs:
        name, glob = _parse_group_spec(spec)
        matches, current_listing = _resolve_signal_globs(
            trace, [glob], cap, option=f"--group {name!r}"
        )
        if listing is None:
            listing = current_listing
        group = by_name.setdefault(name, [])
        for signal in matches:
            if signal.bwave_name in seen:
                continue
            seen.add(signal.bwave_name)
            group.append(signal)
    if len(seen) > cap:
        head = "\n".join(
            f"  {signal.bwave_name}" for group in by_name.values() for signal in group
        )
        exit_usage(
            f"ERROR: --group matches {len(seen)} unique signals (cap {cap}); "
            f"first matches:\n{head[:1000]}\n"
            "Narrow the globs, or raise the cap with --max-signals if you really "
            "want them all."
        )
    return [_OpenGroup(name, signals) for name, signals in by_name.items()], listing


def _merge_gui_signals(
    flat: list[_OpenSignal], groups: list[_OpenGroup], cap: int
) -> tuple[list[_OpenSignal], list[_OpenGroup]]:
    """Deduplicate one view, giving an explicit named group ownership."""
    grouped_names = {signal.bwave_name for group in groups for signal in group.signals}
    merged: dict[str, _OpenSignal] = {}
    ordered = [*flat, *(signal for group in groups for signal in group.signals)]
    for signal in ordered:
        previous = merged.get(signal.bwave_name)
        merged[signal.bwave_name] = (
            signal if previous is None else _with_selector_style(previous, signal)
        )
    flat = [merged[signal.bwave_name] for signal in flat if signal.bwave_name not in grouped_names]
    flat = list({signal.bwave_name: signal for signal in flat}.values())
    groups = [
        _OpenGroup(
            group.name,
            list(
                {signal.bwave_name: merged[signal.bwave_name] for signal in group.signals}.values()
            ),
        )
        for group in groups
    ]
    unique = [*flat, *(signal for group in groups for signal in group.signals)]
    if len(unique) > cap:
        head = "\n".join(f"  {signal.bwave_name}" for signal in unique[:5])
        exit_usage(
            f"ERROR: gui selection matches {len(unique)} signals (cap {cap}); "
            f"first matches:\n{head}\n"
            "Narrow the globs, or raise the cap with --max-signals if you really "
            "want them all."
        )
    return unique, groups


def _reports_past_end(stdout: str) -> bool:
    """Whether a `value` envelope on stdout marks the time as past the trace end."""
    try:
        payload = json.loads(stdout)
    except ValueError:
        return False
    data = payload.get("data") if isinstance(payload, dict) else None
    return isinstance(data, dict) and data.get("past_end") is True


class TickResolver:
    """Convert gui's time tokens (cycles/markers/units) to file-timescale ticks.

    The plan speaks native FST/VCD timescale units; the Rust binary already
    resolves every accepted time token to that unit as `valueData.target_tick`,
    so one tiny `value` query per distinct token is the whole conversion — no
    clock math is duplicated Python-side (and the sync/async + marker grammar
    stays single-sourced in Rust).
    """

    def __init__(self, trace: str, alias: str | None, *, total_ticks: int | None = None):
        self.trace = trace
        self.markers = MarkerLookup(alias, alias_markers(alias)) if alias is not None else None
        self._total_ticks: int | None = total_ticks
        self._resolved_ticks: dict[str, int | None] = {}

    def to_tick(self, token: str, *, option: str) -> int:
        """Resolve *token*; one past the end of the trace is a usage error."""
        tick = self.tick_within_trace(token)
        if tick is None:
            sys.exit(f"ERROR: {option} {token} is past the end of the trace")
        return tick

    def tick_within_trace(self, token: str) -> int | None:
        """Resolve *token* to a tick, or None when it lies past the end of the trace."""
        # Markers are stored as cycle numbers; make the unit explicit so the
        # token survives async traces' bare-integer rejection with a clear
        # error pointing at the cycle grammar rather than a mystery number.
        if self.markers is not None:
            cycle = self.markers.cycle(token)
            if cycle is not None:
                token = f"{cycle}c"
        if token in self._resolved_ticks:
            return self._resolved_ticks[token]
        command = ["value", self.trace]
        # Tick and physical-time tokens are absolute file positions. Resolving
        # them in sync mode first quantizes them to a clock cycle and then maps
        # that cycle back through the effective-start offset. Besides shifting
        # exact ranges, that makes absolute tokens unusable on clockless traces.
        # Async mode asks the native engine for the raw file tick directly.
        if token.endswith(("t", "ps", "ns", "us", "ms")):
            command.append("--async")
        command.extend(["--at", token, "--format", "json", "--limit", "1"])
        result = native_query.run_query(command)
        if result.returncode == EXIT_USAGE and _reports_past_end(result.stdout):
            self._resolved_ticks[token] = None
            return None
        data = native_query.capture_data(result, command)
        tick = data.get("target_tick")
        if not isinstance(tick, int):
            sys.exit(f"ERROR: could not resolve time token '{token}' to a tick")
        self._resolved_ticks[token] = tick
        return tick

    def total_ticks(self) -> int:
        """End of the trace, for open-ended ranges (`--time 100c:`).

        Read off `list`, not `stats`: stats walks every transition of every
        signal, which on a large store runs for minutes and blows the query
        timeout — so an open-ended range used to hang rather than resolve.
        """
        if self._total_ticks is None:
            self._total_ticks = native_query.trace_total_ticks(self.trace)
        return self._total_ticks

    def range_to_ticks(self, spec: str) -> tuple[int, int]:
        """Resolve a START:END --time spec (either end optional)."""
        if ":" not in spec:
            sys.exit(
                f"ERROR: --time takes a range START:END (got '{spec}'). "
                "Either end may be omitted: '500c:' or ':100ns'."
            )
        raw_start, raw_end = spec.split(":", 1)
        start = self.to_tick(raw_start, option="--time start") if raw_start else 0
        end = self.tick_within_trace(raw_end) if raw_end else self.total_ticks()
        # A window cannot end past the trace (its end is the last timestamp plus
        # a margin, never less than `list`'s total_ticks).
        last = self.total_ticks()
        if start >= last:
            sys.exit(
                f"ERROR: --time starts at tick {start}, at or after the end of the trace "
                f"(tick {last})"
            )
        if end is None or end > last:
            print(
                f"NOTE: --time end {raw_end} is past the end of the trace; "
                f"checking up to tick {last}",
                file=sys.stderr,
            )
            end = last
        if start >= end:
            sys.exit(f"ERROR: empty --time range: start tick {start} >= end tick {end}")
        return start, end


def resolve_gui_selection_parts(
    trace_abs: str, args: argparse.Namespace
) -> tuple[list[_OpenSignal], list[_OpenGroup], dict | None]:
    """Resolve ungrouped rows (with optional implicit clock), non-empty groups, and listing."""
    cap = args.max_signals if args.max_signals is not None else GUI_SIGNAL_CAP
    if cap <= 0:
        exit_usage("ERROR: --max-signals must be greater than zero")
    flat_signals: list[_OpenSignal] = []
    listing: dict | None = None
    if args.signals:
        flat_signals, listing = _resolve_signal_globs(trace_abs, args.signals, cap)
    groups, group_listing = _resolve_signal_groups(trace_abs, args.groups, cap)
    listing = listing if listing is not None else group_listing
    signals, groups = _merge_gui_signals(flat_signals, groups, cap)
    grouped_names = {signal.bwave_name for group in groups for signal in group.signals}
    flat = [signal for signal in signals if signal.bwave_name not in grouped_names]
    clock = _clock_of(listing) if listing and not args.no_clock else None
    if clock is not None:
        requested_clock = next(
            (signal for signal in signals if signal.bwave_name == clock.bwave_name), None
        )
        if requested_clock is not None:
            clock = _with_selector_style(clock, requested_clock)
        groups = [
            _OpenGroup(
                group.name,
                [signal for signal in group.signals if signal.bwave_name != clock.bwave_name],
            )
            for group in groups
        ]
        flat = [clock, *(signal for signal in flat if signal.bwave_name != clock.bwave_name)]
    return flat, [group for group in groups if group.signals], listing
