#!/usr/bin/env python3
"""
RTL Debug Helper — trace location and query wrapper.

Absorbs the mechanical parts of waveform-based debugging:
  - Trace file discovery in sim directories (.fst preferred, .vcd fallback)
  - Named trace aliases for multi-trace workflows
  - Subcommand forwarding to the native bwave binary
    (build, signal, wave, find, sample, …)

Usage:
  bwave register SIM_DIR --as ALIAS
  bwave query [@ALIAS | TRACE_PATH] COMMAND [args...]

This script is just plumbing — it captures and formats waveform data; the
debug *strategy* (what to investigate, in what order) lives with the caller.

This wrapper is the only `bwave` on PATH in the sandbox image because it is the
superset: it hands `gui` to the Waveform Viewer helper (`booley.bwave.gui_view`), owns
register/markers, and forwards every query subcommand to
the native Rust binary, which the image installs off PATH so it cannot shadow
the wrapper. The platform-neutral Python wheel does not bundle that binary.
Internal callers that need the binary resolve it with
`booley.runtime.paths.native_bwave_binary()`, never by bare name — going through this
wrapper would apply its query defaults (`--limit`, marker flags) to them.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

from booley.bwave import gui_view, native_query
from booley.bwave.contract import BEYOND_RANGE_MARKER, EXIT_USAGE
from booley.bwave.contract import exit_usage as _exit_usage

# ---------------------------------------------------------------------------
# Trace-session + marker persistence (kept separate from the CLI, principle 8)
# ---------------------------------------------------------------------------
# Names used internally here (dispatch table, marker resolution) have no
# suppression; the rest are re-exported only (F401-suppressed) as part of the
# CLI module's existing Python API.
# Absolute (not relative) import: cli.py can also be run directly as a script
# (`python .../cli.py ...`), where `__package__` is empty and a relative
# import would raise "attempted relative import with no known parent package".
from booley.bwave.sessions import (
    DEFAULT_ALIAS,
    WRAPPER_COMMANDS,
    MarkerLookup,
    _get_markers,
    _load_sessions,
    cmd_markers,
    cmd_register,
    register_trace,  # noqa: F401  # re-exported for the tests and the facade
    resolve_session_trace,
)
from booley.core.host_shell import quote_arg
from booley.runtime import runtime_context


def _marker_cycle_token(token: str, markers: MarkerLookup) -> str:
    """Replace a persisted marker name with an explicit cycle token."""
    cycle = markers.cycle(token)
    return token if cycle is None else f"{cycle}c"


def _resolve_marker_range(value: str, markers: MarkerLookup) -> str:
    """Resolve persisted markers in a typed START:END time range."""
    if ":" not in value:
        return _marker_cycle_token(value, markers)
    start, end = value.split(":", 1)
    return f"{_marker_cycle_token(start, markers)}:{_marker_cycle_token(end, markers)}"


# Value-taking options of `diff` (its own and the global ones) that can precede
# the two time points; their value is never a time point.
_DIFF_VALUE_OPTIONS = frozenset(
    {
        "-s",
        "--signals",
        "--clock",
        "--reset",
        "--sample-mode",
        "--format",
        "--limit",
        "--wrapper-warning",
    }
)
_NON_TIME_VALUE_OPTIONS = _DIFF_VALUE_OPTIONS | frozenset({"--virtual", "--scope", "--grep"})
_TWO_VALUE_OPTIONS = frozenset({"--marker", "--to"})


def _split_option(token: str) -> tuple[str, str | None, str]:
    """Split a token into (option, attached value, joiner): `--a=v`, `-t=v`, `-tv`."""
    if token.startswith("--"):
        name, sep, value = token.partition("=")
        return (name, value, sep) if sep else (token, None, "")
    if token.startswith("-t=") or (token.startswith("-t") and len(token) > 2):
        joiner = "=" if token[2] == "=" else ""
        return "-t", token[2 + len(joiner) :], joiner
    return token, None, ""


def _cycle_grid_options(extra: list[str]) -> list[str]:
    """The options that change how a cycle maps to a tick (clock, reset, reset phase)."""
    options: list[str] = []
    for i, token in enumerate(extra):
        name, attached, _ = _split_option(token)
        if name == "--with-reset":
            options.append(name)
        elif name in ("--clock", "--reset"):
            # Keep `--clock=VALUE` joined: a spaced hyphen-prefixed value is refused.
            options.extend([token] if attached is not None else extra[i : i + 2])
    return options


def _async_marker_tick(trace: str, cycle: int, options: list[str]) -> str:
    """The tick of *cycle* in async mode, where --before/--after take ticks.

    The native async cycle resolver decides, so a clockless trace is refused
    instead of reading the cycle as a raw tick. A cycle past the end gives one
    tick past it: `--before` then keeps every match and `--after` none.
    """
    command = ["value", trace, "--async", *options]
    command += ["--at", f"{cycle}c", "--format", "json", "--limit", "1"]
    result = native_query.run_query(command)
    if result.returncode == EXIT_USAGE and BEYOND_RANGE_MARKER in result.stderr.lower():
        return str(native_query.trace_total_ticks(trace) + 1)
    if result.returncode != 0:
        sys.stderr.write(result.stderr)
        sys.exit(result.returncode)
    return str(native_query.capture_data(result, command)["target_tick"])


def _resolve_diff_points(extra: list[str], markers: MarkerLookup) -> None:
    """Resolve the two time points of `diff [options] T1 T2`, never an option value."""
    points = 0
    i = 1
    while i < len(extra) and points < 2:
        if extra[i].startswith("-"):
            i += 2 if extra[i] in _DIFF_VALUE_OPTIONS else 1
            continue
        extra[i] = _marker_cycle_token(extra[i], markers)
        points += 1
        i += 1


def _resolve_markers_in_args(extra: list[str], alias: str, trace: str) -> None:
    """Resolve persisted marker names in wrapper time arguments, in-place.

    A Marker stands for its cycle: where the native option takes a bare cycle
    (`--before/--after`) it gets the number (the tick of that cycle under
    `--async`), where it takes typed time it gets `Nc`.
    """
    markers = MarkerLookup(alias, _get_markers(_load_sessions(), alias))
    if extra and extra[0] == "diff":
        _resolve_diff_points(extra, markers)
    async_options = _cycle_grid_options(extra) if "--async" in extra else None

    def bound(value: str, known: MarkerLookup) -> str:
        cycle = known.cycle(value)
        if cycle is None:
            return value
        if async_options is None:
            return str(cycle)
        return _async_marker_tick(trace, cycle, async_options)

    resolvers = {
        "-t": _resolve_marker_range,
        "--time": _resolve_marker_range,
        "--at": _marker_cycle_token,
        "--before": bound,
        "--after": bound,
    }
    i = 0
    while i < len(extra):
        token = extra[i]
        if token == "--":
            break
        if token in _TWO_VALUE_OPTIONS:
            i += 3
            continue
        if token in _NON_TIME_VALUE_OPTIONS:
            i += 2
            continue
        name, attached, joiner = _split_option(token)
        if name not in resolvers:
            i += 1
        elif attached is not None:
            extra[i] = name + joiner + resolvers[name](attached, markers)
            i += 1
        elif i + 1 < len(extra):
            extra[i + 1] = resolvers[name](extra[i + 1], markers)
            i += 2
        else:
            i += 1


def _inject_marker_flags(extra: list[str], alias: str) -> None:
    """For `wave` queries, inject `--marker NAME TIME` flags for registered markers
    so the Rust renderer can draw the label row above the cycle header."""
    if not extra or extra[0] != "wave":
        return
    sessions = _load_sessions()
    markers = _get_markers(sessions, alias)
    if not markers:
        return
    for name, cycle in markers.items():
        extra.extend(["--marker", name, f"{cycle}c"])


# ---------------------------------------------------------------------------
# Subcommand: query
# ---------------------------------------------------------------------------
def _query_alias(extra: list[str]) -> str | None:
    """Return the session alias for a query, or None for an explicit trace path."""
    if extra and extra[0].startswith("@"):
        return extra[0][1:]
    if (
        extra
        and extra[0] in native_query.CONSUMER_SUBCOMMANDS
        and len(extra) > 1
        and not extra[1].startswith("-")
        and (Path(extra[1]).exists() or extra[1].endswith((".fst", ".vcd")))
    ):
        return None
    if extra and not extra[0].startswith("-") and Path(extra[0]).exists():
        return None
    return DEFAULT_ALIAS


def _resolve_trace(extra: list[str]) -> str:
    """Pop trace specifier from extra args and return resolved path."""
    trace_path = None
    if extra and extra[0].startswith("@"):
        alias = extra.pop(0)[1:]
        trace_path = resolve_session_trace(alias)
    elif (
        extra
        and extra[0] in native_query.CONSUMER_SUBCOMMANDS
        and len(extra) > 1
        and not extra[1].startswith("-")
        and Path(extra[1]).exists()
    ):
        trace_path = extra.pop(1)
    elif extra and not extra[0].startswith("-") and Path(extra[0]).exists():
        trace_path = extra.pop(0)
    if trace_path is None:
        trace_path = resolve_session_trace()
    if not Path(trace_path).exists():
        sys.exit(f"ERROR: Trace file not found: {trace_path}")
    return trace_path


def cmd_query(args: argparse.Namespace) -> None:
    """Thin wrapper around bwave with sane defaults."""
    extra = list(args.extra)

    # Meta subcommands (`schema`, `docs`, `skill`) inspect bwave itself
    # rather than a trace — forward them verbatim without resolving an
    # alias or running the limit-default machinery. The MCP tool surface
    # makes callers prepend @ALIAS even for meta commands, so peek past
    # an optional leading alias before deciding.
    meta_idx = 1 if (extra and extra[0].startswith("@")) else 0
    if len(extra) > meta_idx and extra[meta_idx] in native_query.DIRECT_SUBCOMMANDS:
        sys.exit(_run([*native_query.bwave_cmd(), *extra[meta_idx:]]))

    _reject_non_subcommand_query(extra)

    # Determine alias for marker lookup (before _resolve_trace consumes it)
    alias = _query_alias(extra)

    trace_path = _resolve_trace(extra)
    if alias is not None:
        _resolve_markers_in_args(extra, alias, trace_path)
        _inject_marker_flags(extra, alias)

    extract = native_query.bwave_cmd()

    # --grep shortcut: list filtered by pattern (the native binary has the same shortcut)
    if extra[0] not in native_query.CONSUMER_SUBCOMMANDS:
        grep_idx = _find_grep_flag_index(extra)
        if grep_idx is not None:
            _handle_grep(extract, trace_path, extra, grep_idx)
            return

    cmd_args = _passthrough_subcommand(extra, trace_path)
    _apply_limit_default(cmd_args)
    # Propagate the binary's exit code so callers / automation can detect
    # soft errors (bad glob, mutex flags, malformed time, etc.).
    sys.exit(_run([*extract, *cmd_args]))


# Retired mode flags mapped to their replacement subcommand (for exit-2 refusal hints only).
_RETIRED_MODE_FLAG_SUBCOMMANDS: dict[str, str] = {
    "--list": "list",
    "--wave": "wave",
    "--find": "find",
    "--sample": "sample",
    "--stats": "stats",
    "--stuck": "stuck",
    "--diff": "diff",
    "--distance": "distance",
    "--at": "value --at",
    "--at-time": "value --at",
    "--at-cycle": "value --at",
    "--log": "signal",
    "--tree": "list --tree",
}

_QUERY_VALUE_OPTIONS = frozenset(
    {
        "--grep",
        "-s",
        "--signals",
        "-t",
        "--time",
        "--clock",
        "--reset",
        "--format",
        "--limit",
        "--sample-mode",
        "--before",
        "--after",
        "--virtual",
        "--wrapper-warning",
    }
)


def _query_command_tokens(extra: list[str]) -> list[str]:
    """Return query tokens after an optional leading @alias or existing trace path."""
    if not extra:
        return []
    first = extra[0]
    if first.startswith("@"):
        return extra[1:]
    if (
        not first.startswith("-")
        and first not in native_query.NATIVE_SUBCOMMANDS
        and Path(first).exists()
    ):
        return extra[1:]
    return extra


def _find_grep_flag_index(tokens: list[str]) -> int | None:
    """Return the index of ``--grep`` as an option token, skipping other option values."""
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token == "--grep":
            return i
        if token in _QUERY_VALUE_OPTIONS:
            i += 2
            continue
        i += 1
    return None


def _find_retired_mode_flag(tokens: list[str]) -> tuple[str, str] | None:
    """Return ``(flag, replacement)`` for the first retired mode flag, skipping option values."""
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token in _QUERY_VALUE_OPTIONS:
            i += 2
            continue
        name = token.partition("=")[0]
        replacement = _RETIRED_MODE_FLAG_SUBCOMMANDS.get(name)
        if replacement is not None:
            return name, replacement
        i += 1
    return None


def _reject_retired_mode_flag(tokens: list[str]) -> None:
    """Exit 2 naming the replacement subcommand when *tokens* contain a retired mode flag."""
    retired = _find_retired_mode_flag(tokens)
    if retired is not None:
        flag, replacement = retired
        _exit_usage(
            f"ERROR: '{flag}' is not a valid bwave query mode; "
            f"use 'bwave [@ALIAS] {replacement} ...'."
        )


def _reject_non_subcommand_query(extra: list[str]) -> None:
    """Exit 2 when *extra* lacks a query subcommand or uses a retired mode flag."""
    rest = _query_command_tokens(extra)
    if rest and rest[0] in native_query.CONSUMER_SUBCOMMANDS:
        return
    _reject_retired_mode_flag(rest)
    if rest and rest[0].startswith("-") and _find_grep_flag_index(rest) is not None:
        return
    valid = ", ".join(sorted(native_query.CONSUMER_SUBCOMMANDS))
    _exit_usage(
        f"ERROR: No query subcommand specified. Pass one of: {valid}\n"
        "  Usage: bwave [@ALIAS | TRACE_PATH] <subcommand> [args...]"
    )


def _passthrough_subcommand(extra: list[str], trace_path: str) -> list[str]:
    """Handle the case where `extra` already starts with a v0.2 subcommand.

    Injects `trace_path` after the subcommand name unless the user already
    supplied one, and quietly rewrites the `value` subcommand's `-t T` to
    `--at T`. Returns the finished v0.2 arg list.
    """
    sub = extra[0]
    rest = extra[1:]
    # The `value` subcommand uniquely uses `--at T` for its single time
    # point — every other subcommand takes `-t START:END`. Users hit
    # this paper cut constantly, so quietly rewrite `-t T` to `--at T`
    # here. (If the user actually wrote a range like `-t 100:200`, we
    # let it pass through; clap will reject it with a clearer error
    # than "unexpected argument -t" while we figure out their intent.)
    if sub == "value":
        for i, tok in enumerate(rest):
            if tok == "-t" and i + 1 < len(rest) and ":" not in rest[i + 1]:
                rest = [*rest[:i], "--at", *rest[i + 1 :]]
                break
    # If the user already passed a trace path / store file, trust them.
    # Otherwise inject ours right after the subcommand name.
    if (
        rest
        and not rest[0].startswith("-")
        and (rest[0].endswith(".fst") or rest[0].endswith(".vcd"))
    ):
        return [sub, *rest]
    return [sub, trace_path, *rest]


def _handle_grep(extract: list[str], trace_path: str, extra: list[str], idx: int) -> None:
    """Handle --grep shortcut: list signals filtered by pattern (v0.2 surface)."""
    if idx + 1 >= len(extra):
        _exit_usage("ERROR: --grep requires a pattern argument")
    pattern = extra[idx + 1]
    remaining = [*extra[:idx], *extra[idx + 2 :]]
    cmd_args = ["list", trace_path, "-s", pattern, *remaining]
    _apply_limit_default(cmd_args)
    # Propagate the inner exit code like every other query path — --grep
    # used to swallow it, so `bwave @dut --grep '[oops'` exited 0 while the
    # inner `list` exited 2 on the bad glob.
    sys.exit(_run([*extract, *cmd_args]))


# `list` prints one line per signal, so 5000 lines is ~150 KB — an order of
# magnitude past the MCP stdout window, which then keeps the *tail* and drops
# the scope header plus the top of the tree. A few hundred names fits the
# window; the binary says how many were withheld and how to raise it.
_LIST_LIMIT_DEFAULT = "400"
_QUERY_LIMIT_DEFAULT = "2000"


def _apply_limit_default(cmd_args: list[str]) -> None:
    """Normalize explicit limits without concealing native input errors."""
    locations = [
        i for i, arg in enumerate(cmd_args) if arg == "--limit" or arg.startswith("--limit=")
    ]
    if not locations:
        default = _LIST_LIMIT_DEFAULT if cmd_args[:1] == ["list"] else _QUERY_LIMIT_DEFAULT
        cmd_args.extend(["--limit", default])
        return
    if len(locations) != 1:
        return
    idx = locations[0]
    equals_form = cmd_args[idx].startswith("--limit=")
    if not equals_form and idx + 1 >= len(cmd_args):
        return
    raw = cmd_args[idx].partition("=")[2] if equals_form else cmd_args[idx + 1]
    if re.fullmatch(r"\+?[0-9]+", raw) is None:
        return
    try:
        value = int(raw)
    except ValueError:
        return
    if value > 10000:
        cmd_args[idx if equals_form else idx + 1] = "--limit=10000" if equals_form else "10000"
        warning = "--limit capped at 10000"
        print(warning, file=sys.stderr)
        cmd_args.extend(["--wrapper-warning", warning])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _run(cmd: list[str]) -> int:
    """Run a command, streaming stdout/stderr."""
    try:
        result = subprocess.run(cmd, timeout=120, check=False)
        return result.returncode
    except subprocess.TimeoutExpired:
        print("ERROR: Command timed out (120s)")
        return 1
    except FileNotFoundError:
        print(f"ERROR: Command not found: {cmd[0]}")
        return 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
_QUERY_HELP_TEXT = """\
usage: bwave [@ALIAS | TRACE_PATH] <subcommand> [args...] [options...]

Query signal values, waveforms, and statistics from a registered trace.

Use the subcommand form for queries. Run `bwave <subcommand> --help` for authoritative
per-command flags, or `bwave docs topics` for the full reference.

Subcommands (pick one):
  list               Signal tree with bit widths
  signal             Cycle-by-cycle trace (default query mode)
  wave               Horizontal waveform (rows=signals, cols=cycles)
  value --at T       Snapshot all signals at one time point
  find PAT VALUE     Find cycles where PAT equals VALUE
  sample PAT VALUE   Snapshot signals each time PAT matches VALUE
  diff T1 T2         Compare values between two time points
  distance PAT VAL [--to PAT VAL]   Time between events (latency)
  overview           Clock-grid verdict and stopped-stretch summary
  stats              Per-signal transition count and time-in-state
  stuck [VALUE]      Find signals stuck at a constant
  schema             Print --format json envelope schema
  docs / skill       Embedded narrative docs and workflow skill

Common filters and options (consumer subcommands accept these):
  -s PATTERN[%RADIX] Signal filter, repeatable. %d / %b / %h (default %h).
  -t START:END       Time *range* on signal/wave/find/sample/distance/
                     stats. Tokens: bare int / Nc / Nt / Nns/us/ms/ps.
                     Bare int is cycle in sync mode, REJECTED in async.
                     Open-ended OK: '5c:' or ':100ns'.
                     The wrapper also accepts `value -t N` and rewrites
                     it to `--at N` for consistency.
  --at T             Single time *point* — **value subcommand only**
                     (not -t). Same time-token grammar as -t. Use
                     negative points precede the physical origin and
                     exit with code 2.
  --tree             list-only: show scopes only (text output).
  --rle              wave-only: run-length-encode the output. Contiguous
                     columns where every signal repeats collapse to
                     `<val>xN`. Marker columns are preserved.
  --async            Raw timescale timestamps instead of cycle numbers.
  --with-reset       Include reset phase (default: skip until deassert).
  --clock SIG        Clock for cycle grid (default: auto *clk*).
  --sample-mode MODE Sync observation: post-edge (default) or pre-edge.
  --reset SIG        Reset for skip detection (default: auto *rst* or *reset*).
  --limit N          Record/column cap (query default 2000; list 400).
  --format text|json JSON: list/value/find/stats/signal/wave/distance/overview.

find / sample modifiers:
  --include-stopped  Include stopped grid points in literal trigger matches.
  --first            Return only the earliest match.
  --last             Return only the last match.
  --before N         Implies --last, sets -t :N (bare int — cycle/tick).
  --after N          Implies --first, sets -t N: (bare int — cycle/tick).
  --count            Print only match count.

Time tokens (v0.2 phase 4):
  Bare int (sync only) — cycles.   Nc — cycles.   Nt — simulation ticks.
  Nns / Nus / Nms / Nps — physical time, converted via VCD timescale.
  Async mode REQUIRES a suffix. Run `bwave docs show reference/time-tokens`.

Radix display:
  -s "data_out%d" → decimal output.    -s "sig%b" → binary.
  Values in find/sample/distance use Verilog literals: 'd255, 'hFF,
  'b1010, 8'd255. Bare hex like "FF" is rejected.

JSON envelope (--format json):
  Implemented for list, value, find, stats, signal, wave, distance, overview.
  Shape: {"$schema", "command", "data", "warnings"} — see
  `bwave schema` for the full grammar. Inspect clock_regularity and the
  overlapping clock_stopped ranges before relying on cycle observations.
  - `value` fields on signalValue/findMatch are raw cache
    values (no Verilog prefix).
  - `stats.signals[*].value_hist` keys ARE Verilog literals
    ('hFF, 'd255, ...) matching text-mode radix.
  - `stats.signals[*].time_in_state_ticks` / `_ns` make the
    duration unit explicit (older `time_in_state` field was
    in ticks but the name didn't say so).

Virtual signals (Verilog-subset, on wave/find/sample/distance/value):
  --virtual "name = expr"   1-bit boolean over existing signals.
    Bitwise & | ^ ~ ; logical && || ! ; compare == != > >= < <= .
    Bit slicing: sig[7:4] (MSB:LSB) or sig[7] (single bit / unpacked).
    Values: Verilog literals only ('d255 / 'hFF / 'b1010 / 8'd255).
    Signal-to-signal comparisons require matching widths.
    Parens required to mix operators: (*a & *b) | *c.
    Examples:
      --virtual "hsk = *valid & *ready"
      --virtual "hi = *counter > 'd127"
      --virtual "msb = *data[15]"

Named markers (set via 'bwave markers'):
  Marker names resolve anywhere a cycle number is accepted in the
  wrapper layer: -t error_start:dma_done, --before checkpoint,
  diff A B. In wave mode they appear as labels above the cycle header.
  The native --marker annotation option itself is wave-only.

Sync vs async:
  Default sync mode samples at the rising clock edge and reports
  post-edge state (what FFs drive after capturing). Matches GTKWave /
  Vivado convention. Async mode reports every transition with raw
  VCD timestamps; bare-int time arguments are rejected — use a suffix.

Examples:
  # signal tree by pattern
  bwave @dut list -s "axi*valid"
  # waveform with decimal radix
  bwave @dut wave -s "top.dut.state" -s "top.dut.data_*%d" -t 100:200
  # cycle-by-cycle trace
  bwave @dut signal -s "*fsm*" -t 0:50
  # first cycle where error asserts
  bwave @dut find top.dut.error 'd1 --first
  # find a decimal value (Verilog literal)
  bwave @dut find top.dut.data 'd255 --first
  # search backwards for the rising edge before cycle 1000
  bwave @dut find top.dut.req_fire rising -t :1000
  # snapshot data signals each time valid fires
  bwave @dut sample top.dut.valid 'd1 -s "top.dut.data_*"
  # waveform between two named markers
  bwave @dut wave -s "*err*" -t error_start:dma_done
  # how long was a block active?
  bwave @dut stats -s "top.dut.active"
  # snapshot in async mode (suffix required)
  bwave @dut value --at 500ns --async
  # JSON envelope
  bwave @dut find top.dut.error rising --format json
"""


def _show_query_help() -> None:
    """Print query subcommand help and exit."""
    _safe_print(_QUERY_HELP_TEXT)
    sys.exit(0)


_TOP_HELP_TEXT = """\
usage:
  bwave register PATH --as ALIAS
  bwave gui [@ALIAS | TRACE_PATH]
  bwave [@ALIAS | TRACE_PATH] COMMAND [ARGS...] [OPTIONS...]

RTL debug helper for simulation traces.
Works with .fst waveform stores and raw .vcd traces. Registering a sim
directory auto-builds an .fst store; a .vcd passed directly must be
converted with `bwave build` before querying (`register --build` does
both in one step).

Setup:
  register           Register a trace file or sim directory as @ALIAS

Viewing:
  gui                Build a scoped Waveform Viewer URL for T3 Code's preview panel

Trace commands:
  list               Signal tree with bit widths
  signal             Cycle-by-cycle trace
  wave               Horizontal waveform table
  value --at T       Snapshot signals at one time point
  find PAT VALUE     Find cycles where PAT equals VALUE
  sample PAT VALUE   Snapshot signals each time PAT matches VALUE
  diff T1 T2         Compare values between two time points
  distance PAT VAL   Measure time between events
  overview           Clock-grid verdict and stopped-stretch summary
  stats              Per-signal transitions and time-in-state
  stuck [VALUE]      Find signals stuck at a constant

Meta/direct subcommands:
  build              Build an .fst waveform store from VCD input
  markers            Manage named cycle markers on a registered trace
  schema             Print the --format json schema
  docs               Browse embedded docs: topics, search, show
  skill              Print the workflow skill markdown

Common options:
  -s PATTERN[%RADIX] Repeatable signal filter; radix suffix %h/%d/%b
  -t START:END       Time range for signal/wave/find/sample/distance/stats
  --at T             Single time point; value subcommand only
  --async            Use raw VCD timestamps; suffix time tokens required
  --with-reset       Include reset phase
  --clock PAT        Override clock detection
  --sample-mode MODE Sync observation: post-edge (default) or pre-edge
  --include-stopped  find/sample literal matches include stopped cycles
  --format text|json JSON: list, value, find, stats, signal, wave, distance, overview

Help:
  bwave skill                  How to use these commands (workflows, pitfalls)
  bwave <subcommand> --help    Authoritative Rust/clap flags
  bwave --version              Booley version this wrapper ships with

Examples:
  bwave register util/sim/work/my_config --as dut
  bwave @dut list -s "*state*"
  bwave @dut wave -s "top.dut.state" -t 100:200
  bwave @dut value --at 500 -s "top.dut.*"
"""


def version_line() -> str:
    """The one line `bwave --version` prints.

    Names the *wrapper's* provenance (the Booley distribution), since the whole
    point of asking is to tell the Python wrapper apart from a Rust `bwave`
    binary that may be shadowing it on PATH.
    """
    from booley import __version__

    return f"bwave (booley {__version__})"


def _show_top_help() -> None:
    """Print the real wrapper entrypoints instead of argparse's stale subset."""
    _safe_print(_TOP_HELP_TEXT)
    sys.exit(0)


def _safe_print(text: str) -> None:
    """Print help text even on legacy Windows code pages."""
    try:
        print(text)
    except UnicodeEncodeError:
        encoded = text.encode(sys.stdout.encoding or "utf-8", errors="replace")
        if hasattr(sys.stdout, "buffer"):
            sys.stdout.buffer.write(encoded + os.linesep.encode())
        else:
            print(encoded.decode(sys.stdout.encoding or "utf-8", errors="replace"))


def _build_parser() -> argparse.ArgumentParser:
    """Build the bwave CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="bwave",
        description="RTL debug helper: query waveform stores (.fst format)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Wrapper commands:
  register   Register a trace file/dir under an alias (for use as @ALIAS)
  markers    Manage named markers (cycles) on a registered trace
  gui        {gui_view.GUI_SUMMARY}
  query      Query a trace (default if first arg isn't a wrapper command)

Query subcommands (forwarded to the bwave binary — see `bwave query --help`):
  Trace-consuming:  list  signal  wave  value  find  sample  diff
                    distance  overview  stats  stuck  build
  Meta (no trace):  schema  docs  skill

Run 'bwave query --help' for the full query reference, or
'bwave <subcommand> --help' for per-subcommand flag lists (forwarded
to the Rust binary — gives the authoritative flag surface).

Quick start:
  bwave register util/sim/work/my_config --as dut
  bwave @dut wave -s "top.dut.state" -t 100:200
  bwave @dut value --at 500 -s "top.dut.*"
""",
    )

    parser.add_argument(
        "--version",
        "-V",
        action="version",
        version=version_line(),
        help="Print the Booley version this bwave wrapper ships with",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_reg = sub.add_parser(
        "register",
        help="Register a trace file or sim directory under an alias",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_REGISTER_EPILOG,
    )
    p_reg.add_argument(
        "sim_dir", metavar="PATH", help="Trace file (.fst/.vcd) or sim output directory"
    )
    p_reg.add_argument(
        "--as", dest="alias", required=True, help="Alias name for use with @ALIAS in query"
    )
    p_reg.add_argument(
        "--build",
        action="store_true",
        help="If PATH resolves to a raw .vcd, build the .fst store beside it "
        "and register that (otherwise a raw .vcd is refused)",
    )

    p_markers = sub.add_parser(
        "markers",
        help="Manage named timepoints for a trace alias",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_MARKERS_EPILOG,
    )
    p_markers.add_argument(
        "extra", nargs=argparse.REMAINDER, help="[@ALIAS] set|list|delete [NAME] [CYCLE]"
    )

    # `main` hands every `gui` invocation to the Waveform Viewer helper before parsing;
    # this entry keeps `gui` in the top-level usage and help.
    sub.add_parser("gui", help=gui_view.GUI_SUMMARY)

    p_query = sub.add_parser(
        "query", help="Query signals, waveforms, statistics (default if omitted)"
    )
    p_query.add_argument(
        "extra",
        nargs=argparse.REMAINDER,
        help="[@ALIAS | TRACE_PATH] [bwave args...]. "
        "Pass a query subcommand (run 'bwave query --help' for the list). "
        "Omit to use last registered trace.",
    )
    return parser


_REGISTER_EPILOG = """
Accepts a .fst/.vcd file directly, or a sim directory
(finds .fst preferred, .vcd fallback). A sim directory with only a trace.vcd
is auto-converted to .fst. A raw .vcd that stays a raw .vcd is REFUSED
(non-zero exit): queries need a built store, so an alias bound to a VCD
could never answer one. Build it first with `bwave build <vcd> -o <out>.fst`,
or pass --build to have register do it for you.

Examples:
  bwave register trace.fst --as dut
  bwave register util/sim/work/my_config --as dut
  bwave build waveform.vcd -o waveform.fst   # convert a raw VCD first
  bwave register waveform.fst --as dut
  bwave register waveform.vcd --as dut --build   # ... or in one step
  bwave @dut wave -s "*state*" -t 0:100
"""

_MARKERS_EPILOG = """
Actions:
  set NAME CYCLE     Create or update a named timepoint
  list               Show all markers sorted by cycle
  delete NAME        Remove a marker

Marker names need a non-digit character and cannot be a time token (5c, 10ns)
or contain ':'.
Markers persist across queries in the session file.

Once set, markers resolve anywhere a cycle number is accepted:
  -t error_start:dma_done    --before checkpoint    diff A B
In wave mode, markers appear as labels above the cycle header.

Examples:
  bwave markers @dut set error_start 1042
  bwave markers @dut set dma_done 5678
  bwave markers @dut list
  bwave @dut wave -s "*err*" -t error_start:dma_done
  bwave markers @dut delete error_start
"""

_KNOWN_COMMANDS = (*WRAPPER_COMMANDS, "-h", "--help", "--version", "-V")
_HELP_FLAGS = ("-h", "--help")
#: `bwave --version` used to fall through the "not a wrapper command" branch
#: and get forwarded to the Rust binary as a *query*, which answered with the
#: session usage block (SETUP-F-29c). Handled in main() before that branch —
#: and declared on the parser too, so `--help` lists it.
_VERSION_FLAGS = ("--version", "-V")


def _forward_subcommand_help(extra: list[str]) -> None:
    """If `extra` is `<v0.2-subcommand> [tokens...] --help`, run the Rust
    binary directly so the user gets the *subcommand-specific* help text
    (clap output) instead of the wrapper's generic banner. Exits on success;
    returns silently otherwise so the normal query path takes over."""
    if not extra or extra[0] not in native_query.NATIVE_SUBCOMMANDS:
        return
    if not any(h in extra for h in _HELP_FLAGS):
        return
    # Forward verbatim — no trace path injection (clap prints help and exits
    # before touching the BWAVE_FILE positional).
    sys.exit(_run([*native_query.bwave_cmd(), *extra]))


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "gui":
        gui_view.main(sys.argv[2:])
        return

    # Runtime-location guard: bwave works on trace artifacts inside the Sandbox;
    # host-side paths/caches would diverge.
    location_error = runtime_context.container_only_error("bwave")
    if location_error is not None:
        print(location_error, file=sys.stderr)
        raise SystemExit(2)

    if len(sys.argv) == 1 or sys.argv[1] in _HELP_FLAGS:
        _show_top_help()

    if sys.argv[1] in _VERSION_FLAGS:
        _safe_print(version_line())
        raise SystemExit(0)

    # `open` was renamed to `gui`. Say so — otherwise the unknown subcommand
    # falls through to `cmd_query` and fails as an unknown query subcommand.
    if len(sys.argv) > 1 and sys.argv[1] == "open":
        sys.exit(
            "ERROR: `bwave open` is now `bwave gui`.\n"
            f"  Retry as: bwave gui {' '.join(quote_arg(arg) for arg in sys.argv[2:])}".rstrip()
        )

    # Default to query if first arg isn't a known subcommand
    if len(sys.argv) > 1 and sys.argv[1] not in _KNOWN_COMMANDS:
        extra = sys.argv[2:] if sys.argv[1] == "query" else sys.argv[1:]
        # `bwave query --help` (or `-h`) shows the wrapper-level query help
        # banner. Bare `--help` after a v0.2 subcommand name forwards to the
        # Rust binary so callers see the real per-subcommand flag list. Peek
        # past an optional leading @alias — the MCP tool surface always
        # prepends one, but clap doesn't care about aliases.
        tokens = _query_command_tokens(extra)
        if tokens and tokens[0] in native_query.NATIVE_SUBCOMMANDS:
            _forward_subcommand_help(tokens)
        elif sys.argv[1] == "query" and any(h in extra for h in _HELP_FLAGS):
            _reject_retired_mode_flag(tokens)
            _show_query_help()
        ns = argparse.Namespace(command="query", extra=extra)
        cmd_query(ns)
        return

    parser = _build_parser()
    args = parser.parse_args()
    {"register": cmd_register, "markers": cmd_markers, "query": cmd_query}[args.command](args)


if __name__ == "__main__":
    main()
