"""The Dashboard's trace-info route: a trace's time unit, end tick and signal widths.

Answers only for a trace one of the worktree's own B-Wave sessions names, from a store
that is already built; nothing is built and no other file is read.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from booley.bwave import waveform_store
from booley.bwave.sessions import session_store
from booley.bwave.waveform_store import inspect_store

_LIST_TIMEOUT_S = 60
# A listing cut here cannot say a row is absent, so it is refused.
_LIST_LIMIT = 1_000_000


class TraceInfoRefusedError(Exception):
    """A request the route refuses, with the HTTP status to answer."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _named_store(worktree: Path, trace: str | None) -> Path:
    """The resolved trace *trace* names when a session of *worktree* names it too."""
    if not trace:
        raise TraceInfoRefusedError(400, "trace is required: pass an absolute path as ?trace=")
    if not Path(trace).is_absolute():
        raise TraceInfoRefusedError(400, "trace must be an absolute path")
    try:
        real = Path(trace).resolve()
    except (OSError, RuntimeError):  # a symlink loop
        real = None
    if real is None or real not in session_store(worktree).named_traces():
        raise TraceInfoRefusedError(404, "trace is not named by a B-Wave session of this worktree")
    if not inspect_store(real, probe_reader=False).structurally_usable:
        raise TraceInfoRefusedError(
            409, f"{real} has no built waveform store: run `bwave gui` on it to build one"
        )
    return real


def _listing(binary: str, store: Path) -> str:
    """The engine's JSON listing of the whole hierarchy, or a 500 naming why not."""
    command = [binary, "list", "--format", "json", "--limit", str(_LIST_LIMIT), "--", str(store)]
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=_LIST_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TraceInfoRefusedError(500, f"B-Wave could not list the trace: {exc}") from exc
    if done.returncode != 0:
        lines = done.stderr.strip().splitlines()
        raise TraceInfoRefusedError(
            500, f"B-Wave could not list the trace: {lines[-1] if lines else done.returncode}"
        )
    return done.stdout


def trace_info(worktree: Path, trace: str | None, rows: list[str]) -> dict[str, Any]:
    """The time unit, end tick and width of each of *rows* (null when the trace lacks it).

    Raises ``TraceInfoRefusedError``: 400 for a missing or relative trace or no row, 404 for a
    trace no session of *worktree* names, 409 for an unbuilt store, 503 without the native
    B-Wave binary, 500 when the engine cannot list the trace completely.
    """
    store = _named_store(worktree, trace)
    if not rows:
        raise TraceInfoRefusedError(400, "row is required: name a signal of the trace")
    binary = waveform_store.native_bwave_binary()
    if binary is None:
        raise TraceInfoRefusedError(503, "the native B-Wave binary is not installed")
    try:
        info = waveform_store.decode_trace_info(_listing(binary, store))
    except ValueError as exc:
        raise TraceInfoRefusedError(500, f"B-Wave could not list the trace: {exc}") from exc
    return {
        "time_unit": info.time_unit,
        "end_tick": info.total_ticks,
        "rows": [{"name": row, "width": info.widths.get(row)} for row in rows],
    }
