"""The Dashboard's waveform routes: a trace's time unit and signal widths, and a window of it.

Both answer only for a trace one of the worktree's own B-Wave sessions names, from a store
that is already built; nothing is built and no other trace is read. Their engine processes
run through one ``EngineQueries``, which bounds how many run and for how long.
"""

from __future__ import annotations

import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from starlette.datastructures import QueryParams

from booley.bwave import waveform_store
from booley.bwave.contract import EXIT_OK, EXIT_USAGE
from booley.bwave.sessions import session_store
from booley.bwave.view_url import ViewRow, ViewUrlError, parse_row, parse_ticks
from booley.bwave.waveform_store import inspect_store

LIST_TIMEOUT_S: float = 60
WINDOW_TIMEOUT_S: float = 30
# Each engine process holds one of the 40 threads that run the routes.
ENGINE_CAP = 4
# How long a newer request waits for the process it stopped to be reaped.
REAP_WAIT_S: float = 5
# A listing cut here cannot say a row is absent, so it is refused.
_LIST_LIMIT = 1_000_000
_COLUMNS = re.compile(r"[1-9][0-9]{0,8}")


class WaveformRefusedError(Exception):
    """A request a waveform route refuses, with the HTTP status to answer."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _named_store(worktree: Path, trace: str | None) -> Path:
    """The resolved trace *trace* names when a session of *worktree* names it too."""
    if not trace:
        raise WaveformRefusedError(400, "trace is required: pass an absolute path as ?trace=")
    if not Path(trace).is_absolute():
        raise WaveformRefusedError(400, "trace must be an absolute path")
    try:
        real = Path(trace).resolve()
    except (OSError, RuntimeError, ValueError):  # a symlink loop or a NUL character
        real = None
    if real is None or real not in session_store(worktree).named_traces():
        raise WaveformRefusedError(404, "trace is not named by a B-Wave session of this worktree")
    if not inspect_store(real, probe_reader=False).structurally_usable:
        raise WaveformRefusedError(
            409, f"{real} has no built waveform store: run `bwave gui` on it to build one"
        )
    return real


class _Query:
    """One request for an engine process, from its arrival to the end of that process."""

    def __init__(self, view: str | None) -> None:
        self.view = view
        self.process: subprocess.Popen[bytes] | None = None
        self.superseded = False


def _superseded() -> WaveformRefusedError:
    return WaveformRefusedError(409, "superseded by a newer window request for this view")


class EngineQueries:
    """The engine processes of one application's waveform routes.

    At most ``ENGINE_CAP`` run at once, and a request over that cap is refused rather
    than queued. A newer query of a view kills the older one's process.
    """

    def __init__(self) -> None:
        # Guards the queries, and wakes one waiting for its view's older process to be reaped.
        self._changed = threading.Condition()
        self._live: set[_Query] = set()
        self._latest: dict[str, _Query] = {}

    def run(
        self, command: list[str], *, timeout_s: float, view: str | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        """Run *command*, first stopping the older query of *view* when one is given.

        Raises ``WaveformRefusedError``: 409 when a newer query of the view superseded this
        one, 429 when the cap is full, 503 when the process outlives *timeout_s* (it is
        killed), 500 when it cannot start.
        """
        query = _Query(view)
        try:
            self._supersede(query)
            process = self._start(command, query)
            done = _finish(process, timeout_s)
            if query.superseded:
                raise _superseded()
            if done is None:
                raise WaveformRefusedError(503, f"B-Wave took longer than {timeout_s:g} s")
            return done
        finally:
            self._release(query)

    def _supersede(self, query: _Query) -> None:
        """Make *query* its view's latest, killing the process of the one it replaces."""
        if query.view is None:
            return
        with self._changed:
            older = self._latest.get(query.view)
            self._latest[query.view] = query
            if older is not None:
                older.superseded = True
                if older.process is not None:
                    older.process.kill()
                self._changed.notify_all()

    def _may_start(self, query: _Query) -> bool:
        """Whether *query* has nothing to wait for: superseded, or its view has no process."""
        return (
            query.superseded
            or query.view is None
            or all(running.view != query.view for running in self._live)
        )

    def _start(self, command: list[str], query: _Query) -> subprocess.Popen[bytes]:
        # Started under the lock, so a newer query of the view finds the process to stop.
        with self._changed:
            # A superseded query stops waiting, so a view holds at most one waiting thread.
            self._changed.wait_for(lambda: self._may_start(query), REAP_WAIT_S)
            if query.superseded:
                raise _superseded()
            if len(self._live) >= ENGINE_CAP:
                raise WaveformRefusedError(
                    429, "too many waveform engine queries are running: retry shortly"
                )
            try:
                query.process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            except OSError as exc:
                raise WaveformRefusedError(500, f"B-Wave could not start: {exc}") from exc
            self._live.add(query)
            return query.process

    def _release(self, query: _Query) -> None:
        with self._changed:
            self._live.discard(query)
            if query.view is not None and self._latest.get(query.view) is query:
                del self._latest[query.view]
            self._changed.notify_all()


def _finish(
    process: subprocess.Popen[bytes], timeout_s: float
) -> subprocess.CompletedProcess[bytes] | None:
    """The finished *process* with its output, or None past *timeout_s*; reaped either way."""
    with process:
        try:
            stdout, stderr = process.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return None
        finally:
            process.kill()  # does nothing once the process has been reaped
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def _engine_error(done: subprocess.CompletedProcess[bytes]) -> str:
    """The engine's last ``ERROR:`` line, else its last line, else its exit status."""
    lines = done.stderr.decode(errors="replace").strip().splitlines()
    errors = [line for line in lines if line.startswith("ERROR:")]
    return (errors or lines or [f"exit status {done.returncode}"])[-1]


def _native_binary() -> str:
    binary = waveform_store.native_bwave_binary()
    if binary is None:
        raise WaveformRefusedError(503, "the native B-Wave binary is not installed")
    return binary


def _listing(queries: EngineQueries, binary: str, store: Path) -> str:
    """The engine's JSON listing of the whole hierarchy.

    Raises ``WaveformRefusedError``: 500 for a listing the engine fails, and what
    ``EngineQueries.run`` raises.
    """
    command = [binary, "list", "--format", "json", "--limit", str(_LIST_LIMIT), "--", str(store)]
    done = queries.run(command, timeout_s=LIST_TIMEOUT_S)
    if done.returncode != EXIT_OK:
        raise WaveformRefusedError(500, f"B-Wave could not list the trace: {_engine_error(done)}")
    return done.stdout.decode()


def trace_info(
    queries: EngineQueries, worktree: Path, trace: str | None, rows: list[str]
) -> dict[str, Any]:
    """The time unit, end tick and width of each of *rows* (null when the trace lacks it).

    Raises ``WaveformRefusedError``: 400 for a missing or relative trace or no row, 404 for a
    trace no session of *worktree* names, 409 for an unbuilt store, 503 without the native
    B-Wave binary, 500 when the engine cannot list the trace completely, and what
    ``EngineQueries.run`` raises.
    """
    store = _named_store(worktree, trace)
    if not rows:
        raise WaveformRefusedError(400, "row is required: name a signal of the trace")
    binary = _native_binary()
    try:
        info = waveform_store.decode_trace_info(_listing(queries, binary, store))
    except ValueError as exc:
        raise WaveformRefusedError(500, f"B-Wave could not list the trace: {exc}") from exc
    return {
        "time_unit": info.time_unit,
        "end_tick": info.total_ticks,
        "rows": [{"name": row, "width": info.widths.get(row)} for row in rows],
    }


@dataclass(frozen=True)
class WindowQuery:
    """One window request: the view it belongs to, its rows, tick window and column count."""

    view: str
    rows: tuple[ViewRow, ...]
    start: int
    end: int
    columns: int


def _window_query(params: QueryParams) -> WindowQuery:
    """The window request *params* spell; a 400 naming the parameter that is wrong."""
    view = params.get("view")
    if not view:
        raise WaveformRefusedError(400, "view is required: name the view the window is for")
    values = params.getlist("row")
    if not values:
        raise WaveformRefusedError(400, "row is required: name a signal as NAME%RADIX")
    if any("\0" in value for value in values):  # no process argument can carry it
        raise WaveformRefusedError(400, "row: must not contain a NUL character")
    try:
        rows = tuple(parse_row(value) for value in values)
        start, end = parse_ticks(params.get("ticks", ""))
    except ViewUrlError as exc:
        raise WaveformRefusedError(400, str(exc)) from exc
    columns = params.get("columns", "")
    if not _COLUMNS.fullmatch(columns):
        raise WaveformRefusedError(400, "columns: must be a whole number from 1 to 999999999")
    return WindowQuery(view, rows, start, end, int(columns))


def window_command(binary: str, store: Path, query: WindowQuery) -> list[str]:
    """The engine's window command; each value is glued to its option, the store follows ``--``."""
    return [
        binary,
        "window",
        *(f"--signals={row.name}%{row.radix}" for row in query.rows),
        f"--time={query.start}t:{query.end}t",
        f"--columns={query.columns}",
        "--",
        str(store),
    ]


def window(
    queries: EngineQueries, worktree: Path, trace: str | None, params: QueryParams
) -> bytes:
    """The engine window mode's output for the window *params* ask of *trace*.

    Raises ``WaveformRefusedError``: the trace refusals of ``trace_info``, 400 for a wrong
    parameter or a request the engine rejects (such as an unknown row), 503 without the
    native B-Wave binary, 500 when the engine fails otherwise, and what
    ``EngineQueries.run`` raises.
    """
    store = _named_store(worktree, trace)
    query = _window_query(params)
    command = window_command(_native_binary(), store, query)
    done = queries.run(command, timeout_s=WINDOW_TIMEOUT_S, view=query.view)
    if done.returncode != EXIT_OK:
        status = 400 if done.returncode == EXIT_USAGE else 500
        raise WaveformRefusedError(status, f"B-Wave refused the window: {_engine_error(done)}")
    return done.stdout
