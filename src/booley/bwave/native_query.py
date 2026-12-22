"""Calls into the native bwave binary: resolution, internal queries, and command tables.

Shared by the CLI wrapper (`booley.bwave.cli`), the session store
(`booley.bwave.sessions`), and the Waveform Viewer helper (`booley.bwave.gui_view`),
so none of them reaches into another's private names. Resolution lives in
`booley.runtime.paths`; never resolve the binary by bare name, because on PATH
`bwave` may be the wrapper.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

from booley.bwave.contract import EXIT_USAGE
from booley.bwave.contract import exit_usage as _exit_usage
from booley.runtime.paths import native_bwave_binary
from booley.runtime.platform_paths import cargo_bin

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[3]
BWAVE_CARGO_TOML = _REPO_ROOT / "crates" / "bwave" / "Cargo.toml"


def bwave_cmd() -> list[str]:
    """Return the command prefix for the native bwave binary.

    Resolution lives in booley.runtime.paths so its callers and the FIFO streamer
    find the same binary. Never resolve it by bare name: on PATH, `bwave` may be
    the Booley wrapper.
    """
    found = native_bwave_binary()
    if found:
        return [str(found)]
    # Dev host with a checkout but no build yet — build it once. (The sandbox
    # image ships the binary pre-built, so this path never runs in-container,
    # where the network is off and the bwave sources aren't present.)
    cargo = cargo_bin()
    print(f"bwave not found -- building from {BWAVE_CARGO_TOML} ...", file=sys.stderr)
    result = subprocess.run(
        [cargo, "build", "--release", "--manifest-path", str(BWAVE_CARGO_TOML)],
        capture_output=True,
        text=True,
        check=False,
    )
    built = native_bwave_binary()
    if result.returncode == 0 and built:
        print("bwave built successfully.", file=sys.stderr)
        return [str(built)]
    sys.exit(f"ERROR: bwave build failed (rc={result.returncode})\n{result.stderr[-500:]}")


# v0.2 subcommand names — passed verbatim if user already uses them.
# Split into "consumer" subcommands (need a BWAVE_FILE positional arg, the
# wrapper auto-injects the registered trace) and "meta" subcommands (don't
# touch traces, just inspect bwave itself — forwarded as-is).
CONSUMER_SUBCOMMANDS = frozenset(
    {
        "list",
        "signal",
        "wave",
        "value",
        "find",
        "sample",
        "diff",
        "distance",
        "stats",
        "overview",
        "stuck",
    }
)
META_SUBCOMMANDS = frozenset({"schema", "docs", "skill"})
DIRECT_SUBCOMMANDS = frozenset({"build"}) | META_SUBCOMMANDS
NATIVE_SUBCOMMANDS = CONSUMER_SUBCOMMANDS | DIRECT_SUBCOMMANDS


# Cap on how much of the inner binary's output rides along in a wrapper error.
# Its diagnostics are a handful of lines; anything longer is a dump we tail.
_INNER_OUTPUT_TAIL_CHARS = 4000


def _inner_message(result: subprocess.CompletedProcess[str]) -> str:
    """The inner binary's own message, tail-capped — stderr first, then stdout.

    Diagnostics go to stderr (`--format json` owns stdout), so stderr is the
    message; stdout is the fallback for the rare plain-text failure.
    """
    text = (result.stderr or "").strip() or (result.stdout or "").strip()
    if len(text) > _INNER_OUTPUT_TAIL_CHARS:
        text = "[...truncated...]\n" + text[-_INNER_OUTPUT_TAIL_CHARS:]
    return text


def _exit_with_inner_error(
    result: subprocess.CompletedProcess[str], cmd_args: list[str], plumbing: str
) -> NoReturn:
    """Exit surfacing the inner binary's message verbatim, never the plumbing.

    The Rust binary writes genuinely useful diagnostics — e.g. an ERROR line
    plus a did-you-mean HINT — and some failures exit with no JSON on stdout,
    some even with status 0. The
    wrapper used to answer that with "bwave returned non-JSON output for: value
    <argv>", which hides the hint the user needed and leaks internal plumbing.
    So: the inner text is the error; *plumbing* (which internal query broke, and
    how) goes to the debug channel only.
    """
    logger.debug("%s: %s", plumbing, " ".join(cmd_args))
    detail = _inner_message(result)
    if not detail:
        # Truly silent failure — the plumbing detail is all we have.
        sys.exit(f"ERROR: {plumbing}: {' '.join(cmd_args)}")
    # The binary already prefixes its hard errors with "ERROR:"; don't stutter.
    sys.exit(detail if detail.startswith("ERROR") else f"ERROR: {detail}")


def run_query(cmd_args: list[str]) -> subprocess.CompletedProcess[str]:
    """Run one internal Rust query, exiting only on a timeout."""
    cmd = [*bwave_cmd(), *cmd_args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    except subprocess.TimeoutExpired:
        sys.exit(f"ERROR: bwave query timed out (120s): {' '.join(cmd_args)}")


def _capture_envelope(result: subprocess.CompletedProcess[str], cmd_args: list[str]) -> dict:
    """Return the JSON envelope, surfacing the binary's own error on failure."""
    if result.returncode != 0:
        _exit_with_inner_error(result, cmd_args, "bwave query failed")
    try:
        envelope = json.loads(result.stdout)
    except json.JSONDecodeError:
        _exit_with_inner_error(result, cmd_args, "bwave returned non-JSON output for")
    if not isinstance(envelope.get("data"), dict):
        _exit_with_inner_error(result, cmd_args, "bwave JSON envelope has no data object for")
    return envelope


def capture_data(result: subprocess.CompletedProcess[str], cmd_args: list[str]) -> dict:
    """Return the JSON envelope `data`, surfacing the binary's own error on failure."""
    return _capture_envelope(result, cmd_args)["data"]


def list_envelope(trace: str, globs: list[str], *, limit: int = 10000) -> dict:
    """One `bwave list` envelope — the trace header plus the matched signals.

    This is the cheap query: `list` reads the hierarchy only (~100 ms on a
    440 MB store) where `stats` walks every transition of every signal and can
    run for minutes. Everything `gui` needs to resolve a selection — the
    signal set, the clock, the end of the trace — rides on this one call.
    """
    flags = [flag for glob in globs for flag in ("-s", glob)]
    cmd_args = [
        "list",
        trace,
        *flags,
        "--no-bit-slices",
        "--format",
        "json",
        "--limit",
        str(limit),
    ]
    result = run_query(cmd_args)
    if result.returncode == EXIT_USAGE:
        # `gui` takes whole signals: a bit-slice selector is refused.
        _exit_usage(_inner_message(result))
    return _capture_envelope(result, cmd_args)


def list_query(trace: str, globs: list[str], *, limit: int = 10000) -> dict:
    """The `data` object of one `bwave list` envelope (see `list_envelope`)."""
    return list_envelope(trace, globs, limit=limit)["data"]


def trace_total_ticks(trace: str) -> int:
    """The end tick `bwave list` reports for *trace*."""
    total = list_query(trace, []).get("total_ticks")
    if not isinstance(total, int):
        sys.exit("ERROR: bwave list did not report total_ticks")
    return total
