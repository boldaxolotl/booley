"""The Dashboard's waveform routes: view record, open, trace info, window, point, jump, scope, link.

These routes answer only for a trace one of the worktree's own B-Wave sessions, view records, or
finished Simulation Jobs names (a Job names the waveforms its Test Runs recorded), from a store
that is already built; nothing is built and no other trace is read. Their engine processes run
through one ``EngineQueries``, which bounds how many run, for how long, and (for window, point,
and scope queries) how much output they may buffer: at most 256 ``row`` parameters, ``columns`` up
to 8,192, and 16 MiB of serialized stdout (refused with HTTP 413 if exceeded).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO, Any

from starlette.datastructures import QueryParams

from booley.bwave import view_records, view_url, waveform_store
from booley.bwave.sessions import session_store
from booley.bwave.waveform_store import StoreStructure, inspect_store
from booley.core.boundary import (
    BoundaryError,
    require_dict,
    require_int,
    require_list,
    require_str_value,
)
from booley.flows.sim.record_reports import projection_traces, trace_display_name
from booley.harness.dashboard.jobs import JobReader
from booley.harness.dashboard.waveform_worker import ServeWorker, WorkerClosedError, WorkerReply
from booley.harness.dashboard.web_snapshot import finished_sim_runs

# A Target's ``simulation.json`` path to its (mtime, size) and the traces it names.
_Projections = dict[Path, tuple[tuple[int, int], tuple[Path, ...]]]

LIST_TIMEOUT_S: float = 60
WINDOW_TIMEOUT_S: float = 30
# Each engine process holds one of the 40 threads that run the routes.
ENGINE_CAP = 4
# Idle persistent workers kept warm between requests, and when they expire.
MAX_IDLE_WORKERS = 2
IDLE_WORKER_TTL_S: float = 60.0
# How long a superseding persistent request waits before killing a stuck worker.
PERSISTENT_SUPERSEDE_GRACE_S: float = 0.25
# Serve error code returned when a store is not structurally viable.
_SERVE_UNUSABLE_CODE = 3
# How long a newer request waits for the process it stopped to be reaped.
REAP_WAIT_S: float = 5
MAX_WINDOW_ROWS = view_records.MAX_VIEW_ROWS
MAX_WINDOW_COLUMNS = 8192
MAX_WINDOW_OUTPUT_BYTES = 16 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_STDERR_TAIL_BYTES = 64 * 1024
# A listing cut here cannot say a row is absent, so it is refused.
_LIST_LIMIT = 1_000_000
_U64_MAX = (1 << 64) - 1
_MAX_TICK_DIGITS = len(str(_U64_MAX))
_TICK = re.compile(r"0|[1-9][0-9]*")


class WaveformRefusedError(Exception):
    """A request a waveform route refuses, with the HTTP status to answer."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class RecordedTraces:
    """The waveforms the Test Runs of a worktree's finished Simulation Jobs recorded.

    Jobs are read through *reader*, one request at a time under a lock of this object's own.
    A Target's ``simulation.json`` is parsed again when its modification time or size differs
    from the last call's for the same worktree; the traces' symlinks are resolved on every call.
    """

    def __init__(self, reader: JobReader) -> None:
        self._reader = reader
        self._lock = threading.Lock()
        self._projections: dict[Path, _Projections] = {}

    def named(self, worktree: Path) -> frozenset[Path]:
        """The resolved traces the Jobs of *worktree* name; what cannot be read names none."""
        with self._lock:
            seen = _read_projections(self._reader, worktree, self._projections.get(worktree, {}))
            self._projections[worktree] = seen
        return _resolved(worktree, (trace for _key, traces in seen.values() for trace in traces))


def _read_projections(reader: JobReader, worktree: Path, known: _Projections) -> _Projections:
    """The Target projections of *worktree*'s finished Simulation Jobs, reusing *known* ones."""
    seen: _Projections = {}
    for run in finished_sim_runs(reader, worktree):
        try:
            directories = list((run.invocation / "targets").iterdir())
        except OSError:
            continue
        for directory in directories:
            projection = directory / "simulation.json"
            try:
                status = projection.stat()
                if not stat.S_ISREG(status.st_mode):
                    continue
                key = (status.st_mtime_ns, status.st_size)
                entry = known.get(projection)
                if entry is None or entry[0] != key:
                    entry = (key, _projection_traces(projection))
            except (OSError, ValueError):
                continue
            seen[projection] = entry
    return seen


def _projection_traces(projection: Path) -> tuple[Path, ...]:
    """The ``trace`` files the ``tests`` rows of one Target's *projection* name, unresolved."""
    return tuple(entry.path for entry in projection_traces(projection))


def _resolved(worktree: Path, traces: Iterable[Path]) -> frozenset[Path]:
    """*traces* with their symlinks resolved as they point now, plus any built VCD stores."""
    resolved: set[Path] = set()
    for trace in traces:
        try:
            real = trace.resolve()
        except (OSError, RuntimeError, ValueError):  # one bad trace must not refuse the others
            continue
        resolved.add(real)
        if (converted := waveform_store.existing_vcd_store(worktree, real)) is not None:
            resolved.add(converted)
    return frozenset(resolved)


def _resolve_trace_path(trace: str) -> Path | None:
    try:
        return Path(trace).resolve()
    except (OSError, RuntimeError, ValueError):  # a symlink loop or a NUL character
        return None


def _require_usable_store(real: Path) -> None:
    inspection = inspect_store(real, probe_reader=False)
    if inspection.structure is StoreStructure.UNCHECKED:
        raise WaveformRefusedError(409, f"{real} could not be checked: {inspection.detail}")
    if not inspection.structurally_usable:
        raise _unusable_store_error(real)


def _unusable_store_error(real: Path) -> WaveformRefusedError:
    return WaveformRefusedError(
        409, f"{real} has no built waveform store: run `bwave gui` on it to build one"
    )


def _usable_store(trace: str, *, check_usable: bool = True) -> Path:
    real = _resolve_trace_path(trace)
    if real is None or not Path(trace).is_absolute():
        raise WaveformRefusedError(404, "view record not found")
    if check_usable:
        _require_usable_store(real)
    return real


def _named_store(
    worktree: Path, trace: str | None, recorded: RecordedTraces, *, check_usable: bool = True
) -> Path:
    """The resolved trace *trace* names when a session, view record, or Job of *worktree* names it."""
    if not trace:
        raise WaveformRefusedError(400, "trace is required: pass an absolute path as ?trace=")
    if not Path(trace).is_absolute():
        raise WaveformRefusedError(400, "trace must be an absolute path")
    real = _resolve_trace_path(trace)
    # Sessions and view records first: a trace one of them names reads no Job.
    if real is None or (
        real not in session_store(worktree).named_traces()
        and real not in view_records.named_traces(worktree)
        and real not in recorded.named(worktree)
    ):
        raise WaveformRefusedError(
            404, "trace is not named by a B-Wave session, view record, or Job of this worktree"
        )
    if check_usable:
        _require_usable_store(real)
    return real


def _load_record_param(worktree: Path, params: QueryParams) -> view_records.ViewRecord:
    values = params.getlist("record")
    if len(values) != 1:
        raise WaveformRefusedError(404, "view record not found")
    try:
        return view_records.load_view_record(worktree, values[0])
    except view_records.ViewRecordNotFoundError as exc:
        raise WaveformRefusedError(404, str(exc)) from exc
    except view_records.ViewRecordLimitError as exc:
        raise WaveformRefusedError(400, str(exc)) from exc


def view_record(worktree: Path, params: QueryParams) -> dict[str, Any]:
    """Resolve one stored view record of *worktree* and report whether its trace changed."""
    if "record" not in params:
        raise WaveformRefusedError(400, "record is required: pass a view record id as ?record=")
    record = _load_record_param(worktree, params)
    store = _usable_store(record.selection.trace)
    try:
        changed = view_records.trace_changed(record, store)
    except OSError as exc:
        raise WaveformRefusedError(
            409, f"{store} has no built waveform store: run `bwave gui` on it to build one"
        ) from exc
    return {
        "record": record.record_id,
        "selection": view_records.selection_payload(record.selection),
        "trace_changed": changed,
    }


def _resolve_store_and_rows(
    recorded: RecordedTraces,
    worktree: Path,
    params: QueryParams,
    *,
    with_radix: bool,
    check_usable: bool = True,
) -> tuple[Path, list[str], str]:
    """The store to query, the requested rows, and the trace path as it was requested."""
    if "record" in params:
        if "trace" in params or "row" in params:
            raise WaveformRefusedError(400, "record cannot be combined with trace or row")
        record = _load_record_param(worktree, params)
        store = _usable_store(record.selection.trace, check_usable=check_usable)
        rows = (
            [f"{row.name}%{row.radix}" for row in record.selection.all_rows]
            if with_radix
            else [row.name for row in record.selection.all_rows]
        )
        return store, rows, record.selection.trace
    trace = params.get("trace")
    store = _named_store(worktree, trace, recorded, check_usable=check_usable)
    return store, params.getlist("row"), trace or ""


def _is_serve_unsupported(returncode: int | None, stderr: str) -> bool:
    """Whether *returncode* and *stderr* show the binary lacks the ``serve`` subcommand."""
    if returncode == 2 and ("serve" in stderr or "unrecognized subcommand" in stderr):
        return True
    return returncode == 127 and "no answer for serve" in stderr


class _Query:
    """One request for an engine process, from its arrival to the end of that process."""

    def __init__(self, view: str | None, *, is_persistent: bool = False) -> None:
        self.view = view
        self.is_persistent = is_persistent
        self.process: subprocess.Popen[bytes] | None = None
        self.superseded = False
        self.superseded_at: float | None = None


def _superseded() -> WaveformRefusedError:
    return WaveformRefusedError(409, "superseded by a newer request for this view")


class EngineQueries:
    """The engine processes of one application's waveform routes.

    At most ``ENGINE_CAP`` run at once, and a request over that cap is refused rather
    than queued. A newer query of a view supersedes the older one (stopping its process
    immediately in one-shot mode, or after ``PERSISTENT_SUPERSEDE_GRACE_S`` in persistent
    mode so a fast warm worker keeps its cache). When *persistent* is enabled on POSIX,
    up to ``MAX_IDLE_WORKERS`` idle ``bwave serve`` workers stay warm between requests
    until ``IDLE_WORKER_TTL_S`` elapses.
    """

    def __init__(self, *, persistent: bool = False) -> None:
        # Guards the queries, and wakes one waiting for its view's older process to be reaped.
        self._changed = threading.Condition()
        self._live: set[_Query] = set()
        self._latest: dict[str, _Query] = {}
        self.persistent = persistent
        self._closed = False
        self._idle_workers: list[ServeWorker] = []
        self._reap_timer: threading.Timer | None = None
        self._serve_unsupported: set[str] = set()

    def can_serve(self, binary: str) -> bool:
        return (
            os.name == "posix"
            and self.persistent
            and not self._closed
            and binary not in self._serve_unsupported
        )

    def close(self) -> None:
        """Stop and reap all idle persistent workers; active ones close on release."""
        with self._changed:
            self._closed = True
            if self._reap_timer is not None:
                self._reap_timer.cancel()
                self._reap_timer = None
            workers = list(self._idle_workers)
            self._idle_workers.clear()
        for worker in workers:
            worker.close()

    def _schedule_reap_locked(self) -> None:
        """Schedule a single daemon timer for the soonest idle-worker expiry."""
        if self._reap_timer is not None:
            self._reap_timer.cancel()
            self._reap_timer = None
        if self._closed or not self._idle_workers:
            return
        earliest_expiry = min(w.last_used for w in self._idle_workers) + IDLE_WORKER_TTL_S
        delay = max(0.01, earliest_expiry - time.monotonic())
        timer = threading.Timer(delay, self._reap_expired_idle)
        timer.daemon = True
        self._reap_timer = timer
        timer.start()

    def _reap_expired_idle(self) -> None:
        to_close: list[ServeWorker] = []
        now = time.monotonic()
        with self._changed:
            self._reap_timer = None
            still_fresh: list[ServeWorker] = []
            for idle in self._idle_workers:
                if now - idle.last_used >= IDLE_WORKER_TTL_S or not idle.is_alive():
                    to_close.append(idle)
                else:
                    still_fresh.append(idle)
            self._idle_workers = still_fresh
            self._schedule_reap_locked()
        for dead in to_close:
            dead.close()

    def serve_request(
        self,
        binary: str,
        payload: Mapping[str, Any],
        *,
        timeout_s: float,
        view: str | None = None,
        max_output_bytes: int | None = None,
    ) -> WorkerReply | None:
        """Run one framed request on a persistent ``bwave serve`` worker under the same cap.

        Returns ``None`` if *binary* does not speak the ``serve`` protocol so callers can
        fall back to the one-shot subcommand path.
        """
        if not self.can_serve(binary):
            return None
        query = _Query(view, is_persistent=True)
        worker: ServeWorker | None = None
        keep = False
        try:
            self._supersede(query)
            worker, reused = self._acquire_worker(binary, query)
            worker, reply = self._exchange(
                worker,
                binary,
                query,
                payload,
                reused=reused,
                timeout_s=timeout_s,
                max_output_bytes=max_output_bytes,
            )
            if reply is None:
                return None
            # Framing completed cleanly, so a live warm worker stays reusable even if superseded.
            if not reply.exceeded and not reply.timed_out:
                keep = worker.is_alive()
            if query.superseded:
                raise _superseded()
            if reply.exceeded:
                assert max_output_bytes is not None
                raise WaveformRefusedError(
                    413, f"B-Wave output exceeded {_format_bytes(max_output_bytes)}"
                )
            if reply.timed_out:
                raise WaveformRefusedError(503, f"B-Wave took longer than {timeout_s:g} s")
            return reply
        finally:
            self._release_worker(query, worker, keep=keep)

    def _exchange(
        self,
        worker: ServeWorker,
        binary: str,
        query: _Query,
        payload: Mapping[str, Any],
        *,
        reused: bool,
        timeout_s: float,
        max_output_bytes: int | None,
    ) -> tuple[ServeWorker, WorkerReply | None]:
        try:
            return worker, worker.request(
                payload, timeout_s=timeout_s, max_output_bytes=max_output_bytes
            )
        except WorkerClosedError as exc:
            if query.superseded:
                raise _superseded() from exc
            if not reused and _is_serve_unsupported(exc.returncode, exc.stderr):
                with self._changed:
                    self._serve_unsupported.add(binary)
                return worker, None
            worker.close()
            fresh = self._spawn_worker(binary, query)
            try:
                return fresh, fresh.request(
                    payload, timeout_s=timeout_s, max_output_bytes=max_output_bytes
                )
            except WorkerClosedError as retry_exc:
                fresh.close()
                if query.superseded:
                    raise _superseded() from retry_exc
                raise WaveformRefusedError(
                    500, f"B-Wave worker failed: {retry_exc}"
                ) from retry_exc

    def _spawn_worker(self, binary: str, query: _Query) -> ServeWorker:
        with self._changed:
            if query.superseded:
                raise _superseded()
        try:
            fresh = ServeWorker(binary)
        except OSError as exc:
            raise WaveformRefusedError(500, f"B-Wave could not start: {exc}") from exc
        with self._changed:
            if query.superseded:
                fresh.kill()
                fresh.close()
                raise _superseded()
            query.process = fresh.process
        return fresh

    def _pop_idle_worker(
        self, binary: str, now: float, stale: list[ServeWorker]
    ) -> ServeWorker | None:
        """Pop one live, non-expired idle worker for *binary* (caller holds ``_changed``)."""
        while self._idle_workers:
            candidate = self._idle_workers.pop()
            expired = now - candidate.last_used > IDLE_WORKER_TTL_S
            if not expired and candidate.binary == binary and candidate.is_alive():
                return candidate
            stale.append(candidate)
        return None

    def _kill_past_grace_locked(self, view: str | None, now: float) -> None:
        if view is None:
            return
        for running in self._live:
            if (
                running.view == view
                and running.superseded_at is not None
                and now - running.superseded_at >= PERSISTENT_SUPERSEDE_GRACE_S
                and running.process is not None
            ):
                _kill(running.process)

    def _wait_view_slot(self, query: _Query) -> None:
        """Wait for an older query of *query.view* to finish, killing once its grace expires."""
        if not self._may_start(query):
            now = time.monotonic()
            deadlines = [
                running.superseded_at + PERSISTENT_SUPERSEDE_GRACE_S
                for running in self._live
                if running.view == query.view and running.superseded_at is not None
            ]
            remaining = (
                max(0.0, min(deadlines) - now) if deadlines else PERSISTENT_SUPERSEDE_GRACE_S
            )
            if remaining > 0:
                self._changed.wait_for(lambda: self._may_start(query), remaining)
        self._kill_past_grace_locked(query.view, time.monotonic())
        if not self._may_start(query):
            self._changed.wait_for(lambda: self._may_start(query), REAP_WAIT_S)

    def _acquire_worker(self, binary: str, query: _Query) -> tuple[ServeWorker, bool]:
        stale: list[ServeWorker] = []
        now = time.monotonic()
        with self._changed:
            self._wait_view_slot(query)
            if query.superseded:
                raise _superseded()
            if self._closed:
                raise WaveformRefusedError(503, "waveform engine is shutting down")
            if len(self._live) >= ENGINE_CAP:
                raise WaveformRefusedError(
                    429, "too many waveform engine queries are running: retry shortly"
                )
            reused_worker = self._pop_idle_worker(binary, now, stale)
            if reused_worker is None:
                try:
                    reused_worker = ServeWorker(binary)
                except OSError as exc:
                    raise WaveformRefusedError(500, f"B-Wave could not start: {exc}") from exc
                reused = False
            else:
                reused = True
            query.process = reused_worker.process
            self._live.add(query)
        for dead in stale:
            dead.close()
        return reused_worker, reused

    def _release_worker(self, query: _Query, worker: ServeWorker | None, *, keep: bool) -> None:
        to_close: list[ServeWorker] = []
        now = time.monotonic()
        with self._changed:
            self._live.discard(query)
            if query.view is not None and self._latest.get(query.view) is query:
                del self._latest[query.view]
            if worker is not None:
                if keep and not self._closed and len(self._idle_workers) < MAX_IDLE_WORKERS:
                    self._idle_workers.append(worker)
                else:
                    to_close.append(worker)
            # Evict any idle workers that have aged past the TTL.
            still_fresh: list[ServeWorker] = []
            for idle in self._idle_workers:
                if now - idle.last_used >= IDLE_WORKER_TTL_S or not idle.is_alive():
                    to_close.append(idle)
                else:
                    still_fresh.append(idle)
            self._idle_workers = still_fresh
            self._schedule_reap_locked()
            self._changed.notify_all()
        for dead in to_close:
            dead.close()

    def run(
        self,
        command: list[str],
        *,
        timeout_s: float,
        view: str | None = None,
        max_output_bytes: int | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        """Run *command*, first stopping the older query of *view* when one is given.

        Raises ``WaveformRefusedError``: 409 when a newer query of the view superseded this
        one, 413 when stdout exceeds *max_output_bytes* (the process is killed), 429 when
        the cap is full, 503 when the process outlives *timeout_s* (it is killed), 500 when
        it cannot start.
        """
        query = _Query(view)
        try:
            self._supersede(query)
            process = self._start(command, query)
            done = _finish(process, timeout_s, max_output_bytes=max_output_bytes)
            if query.superseded:
                raise _superseded()
            if done.exceeded:
                assert max_output_bytes is not None
                raise WaveformRefusedError(
                    413, f"B-Wave output exceeded {_format_bytes(max_output_bytes)}"
                )
            if done.completed is None:
                raise WaveformRefusedError(503, f"B-Wave took longer than {timeout_s:g} s")
            return done.completed
        finally:
            self._release(query)

    def _supersede(self, query: _Query) -> None:
        """Make *query* its view's latest, stopping the older one when it is one-shot."""
        if query.view is None:
            return
        now = time.monotonic()
        with self._changed:
            older = self._latest.get(query.view)
            self._latest[query.view] = query
            if older is not None:
                older.superseded = True
                if older.superseded_at is None:
                    older.superseded_at = now
                if not older.is_persistent and older.process is not None:
                    older.process.kill()
                else:
                    self._kill_past_grace_locked(query.view, now)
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


@dataclass(frozen=True)
class _Finished:
    """Outcome of waiting on one engine subprocess with bounded output capture."""

    completed: subprocess.CompletedProcess[bytes] | None = None
    exceeded: bool = False


def _format_bytes(limit: int) -> str:
    mib = 1024 * 1024
    return f"{limit // mib} MiB" if limit % mib == 0 else f"{limit} bytes"


def _kill(process: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(OSError):
        process.kill()


def _read_stdout(
    stream: IO[bytes],
    limit: int | None,
    on_exceeded: Callable[[], None],
    out: list[bytes],
    exceeded: list[bool],
) -> None:
    total = 0
    try:
        while True:
            size = (
                _READ_CHUNK_BYTES if limit is None else min(_READ_CHUNK_BYTES, limit - total + 1)
            )
            chunk = stream.read(size)
            if not chunk:
                return
            total += len(chunk)
            if limit is not None and total > limit:
                out.clear()
                exceeded.append(True)
                on_exceeded()
                return
            out.append(chunk)
    finally:
        stream.close()


def _read_stderr(stream: IO[bytes], out: bytearray) -> None:
    try:
        while chunk := stream.read(_READ_CHUNK_BYTES):
            out.extend(chunk)
            del out[:-_STDERR_TAIL_BYTES]
    finally:
        stream.close()


def _wait_within_deadline(
    process: subprocess.Popen[bytes],
    stdout_thread: threading.Thread,
    stderr_thread: threading.Thread,
    exceeded: list[bool],
    deadline: float,
) -> bool:
    stdout_thread.join(max(0.0, deadline - time.monotonic()))
    if stdout_thread.is_alive():
        return True
    if exceeded:
        return False
    stderr_thread.join(max(0.0, deadline - time.monotonic()))
    if stderr_thread.is_alive():
        return True
    try:
        process.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return True
    return False


def _drain_readers(
    process: subprocess.Popen[bytes],
    stdout_thread: threading.Thread,
    stderr_thread: threading.Thread,
) -> None:
    """Join started reader threads up to ``REAP_WAIT_S``; close only pipes without a reader."""
    drain_deadline = time.monotonic() + REAP_WAIT_S
    for thread, pipe in ((stdout_thread, process.stdout), (stderr_thread, process.stderr)):
        if thread.ident is not None:
            thread.join(max(0.0, drain_deadline - time.monotonic()))
        elif pipe is not None:
            pipe.close()


def _finish(
    process: subprocess.Popen[bytes], timeout_s: float, *, max_output_bytes: int | None = None
) -> _Finished:
    """The finished *process* with bounded output, or timed-out / exceeded; reaped either way."""
    assert process.stdout is not None and process.stderr is not None
    stdout_chunks: list[bytes] = []
    stderr_tail = bytearray()
    exceeded: list[bool] = []
    stdout_thread = threading.Thread(
        target=_read_stdout,
        args=(process.stdout, max_output_bytes, lambda: _kill(process), stdout_chunks, exceeded),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=_read_stderr, args=(process.stderr, stderr_tail), daemon=True
    )
    deadline = time.monotonic() + timeout_s
    timed_out = False
    try:
        stdout_thread.start()
        stderr_thread.start()
        timed_out = _wait_within_deadline(
            process, stdout_thread, stderr_thread, exceeded, deadline
        )
    finally:
        if process.poll() is None:
            _kill(process)
        process.wait()
        _drain_readers(process, stdout_thread, stderr_thread)
    if timed_out:
        return _Finished()
    if exceeded:
        return _Finished(exceeded=True)
    return _Finished(
        subprocess.CompletedProcess(
            process.args, process.returncode, b"".join(stdout_chunks), bytes(stderr_tail)
        )
    )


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


def _listing(queries: EngineQueries, binary: str, store: Path, *, limit: int = _LIST_LIMIT) -> str:
    """The engine's JSON listing of the whole hierarchy.

    Raises ``WaveformRefusedError``: 500 for a listing the engine fails, and what
    ``EngineQueries.run`` raises.
    """
    command = [binary, "list", "--format", "json", "--limit", str(limit), "--", str(store)]
    done = queries.run(command, timeout_s=LIST_TIMEOUT_S)
    if done.returncode != 0:
        raise WaveformRefusedError(500, f"B-Wave could not list the trace: {_engine_error(done)}")
    return done.stdout.decode()


def _full_listing(
    queries: EngineQueries, binary: str, store: Path
) -> tuple[dict[str, object], waveform_store.BWaveListMetadata]:
    """Decode a complete hierarchy listing once, re-asking only if ``_LIST_LIMIT`` cut it."""
    raw = _listing(queries, binary, store)
    data, metadata = waveform_store.decode_list_data(raw)
    if metadata.signal_count > _LIST_LIMIT:
        raw = _listing(queries, binary, store, limit=metadata.signal_count)
        data, metadata = waveform_store.decode_list_data(raw)
    return data, metadata


def default_view_target(
    queries: EngineQueries,
    recorded: RecordedTraces,
    worktree: Path,
    params: QueryParams,
    *,
    origin: str,
) -> str:
    """Return the ``/waveform?...`` URL for *trace*'s default selection (or a view record if long)."""
    store = _named_store(worktree, params.get("trace"), recorded)
    binary = _native_binary()
    try:
        data, _metadata = _full_listing(queries, binary, store)
    except ValueError as exc:
        raise WaveformRefusedError(500, f"B-Wave could not list the trace: {exc}") from exc
    try:
        selection = view_url.default_view_selection(str(worktree), str(store), data)
    except view_url.ViewUrlError as exc:
        raise WaveformRefusedError(409, f"cannot open default waveform view: {exc}") from exc
    try:
        return view_records.build_view_link(worktree, selection, origin=origin).url
    except (view_records.ViewRecordError, OSError) as exc:
        raise WaveformRefusedError(500, f"cannot store waveform view record: {exc}") from exc


def _warm_error(error: str) -> str:
    return error if error.startswith("ERROR:") else f"ERROR: {error}"


def _defer_usable_check(queries: EngineQueries) -> bool:
    binary = waveform_store.native_bwave_binary()
    return binary is not None and queries.can_serve(binary)


def _decode_serve_reply(
    reply: WorkerReply, store: Path, *, refusal_prefix: str, classify_caller_input: bool = True
) -> bytes:
    """Turn a warm ``bwave serve`` reply into raw payload bytes or raise ``WaveformRefusedError``."""
    if reply.returncode == _SERVE_UNUSABLE_CODE:
        raise _unusable_store_error(store)
    if reply.returncode != 0:
        status = (
            400
            if classify_caller_input and waveform_store.rejected_caller_input(reply.returncode)
            else 500
        )
        raise WaveformRefusedError(status, f"{refusal_prefix}: {_warm_error(reply.error)}")
    return reply.stdout


def _run_waveform_query(
    queries: EngineQueries,
    binary: str,
    store: Path,
    *,
    serve_payload: Mapping[str, Any],
    command: list[str],
    refusal_prefix: str,
    deferred_usable: bool,
    timeout_s: float | None = None,
    view: str | None = None,
    max_output_bytes: int | None = None,
    classify_caller_input: bool = True,
) -> bytes:
    """Run one waveform query on a warm worker when supported, else one-shot CLI."""
    effective_timeout = WINDOW_TIMEOUT_S if timeout_s is None else timeout_s
    effective_limit = MAX_WINDOW_OUTPUT_BYTES if max_output_bytes is None else max_output_bytes
    if queries.can_serve(binary):
        reply = queries.serve_request(
            binary,
            serve_payload,
            timeout_s=effective_timeout,
            view=view,
            max_output_bytes=effective_limit,
        )
        if reply is not None:
            return _decode_serve_reply(
                reply,
                store,
                refusal_prefix=refusal_prefix,
                classify_caller_input=classify_caller_input,
            )
    if deferred_usable:
        _require_usable_store(store)
    done = queries.run(
        command, timeout_s=effective_timeout, view=view, max_output_bytes=effective_limit
    )
    if done.returncode != 0:
        status = (
            400
            if classify_caller_input and waveform_store.rejected_caller_input(done.returncode)
            else 500
        )
        raise WaveformRefusedError(status, f"{refusal_prefix}: {_engine_error(done)}")
    return done.stdout


def trace_info(
    queries: EngineQueries, recorded: RecordedTraces, worktree: Path, params: QueryParams
) -> dict[str, Any]:
    """The time unit, end tick and width of each requested row (null when the trace lacks it),
    and the trace's short display name.

    Accepts either inline ``trace`` + ``row`` parameters or ``record=<id>``.
    """
    defer = _defer_usable_check(queries)
    store, raw_rows, trace = _resolve_store_and_rows(
        recorded, worktree, params, with_radix=False, check_usable=not defer
    )
    rows = _validate_rows(raw_rows, empty_message="row is required: name a signal of the trace")
    binary = _native_binary()
    if queries.can_serve(binary):
        reply = queries.serve_request(
            binary, {"op": "info", "store": str(store), "rows": rows}, timeout_s=LIST_TIMEOUT_S
        )
        if reply is not None:
            raw = _decode_serve_reply(
                reply,
                store,
                refusal_prefix="B-Wave could not list the trace",
                classify_caller_input=False,
            )
            try:
                body = require_dict(json.loads(raw.decode("utf-8")), field="info")
            except (ValueError, UnicodeDecodeError) as exc:
                raise WaveformRefusedError(500, f"B-Wave could not list the trace: {exc}") from exc
            return {
                "time_unit": body.get("time_unit"),
                "end_tick": body.get("end_tick"),
                "trace_name": trace_display_name(Path(trace)),
                "rows": body.get("rows"),
            }
    if defer:
        _require_usable_store(store)
    try:
        data, metadata = _full_listing(queries, binary, store)
        info = waveform_store.decode_trace_info_from_data(data, metadata)
    except ValueError as exc:
        raise WaveformRefusedError(500, f"B-Wave could not list the trace: {exc}") from exc
    return {
        "time_unit": info.time_unit,
        "end_tick": info.total_ticks,
        "trace_name": trace_display_name(Path(trace)),
        "rows": [{"name": row, "width": info.widths.get(row)} for row in rows],
    }


@dataclass(frozen=True)
class WindowQuery:
    """One window request: the view it belongs to and the engine options it asks for."""

    view: str
    options: tuple[str, ...]
    signals: tuple[str, ...] = ()
    time: str = ""
    columns: int = 0


def _require_view(params: QueryParams) -> str:
    view = params.get("view")
    if not view:
        raise WaveformRefusedError(400, "view is required: name the view the request is for")
    return view


def _validate_rows(values: list[str], *, empty_message: str) -> list[str]:
    if not values:
        raise WaveformRefusedError(400, empty_message)
    if len(values) > MAX_WINDOW_ROWS:
        raise WaveformRefusedError(400, f"row: at most {MAX_WINDOW_ROWS} rows per request")
    if any("\0" in value for value in values):  # no process argument can carry it
        raise WaveformRefusedError(400, "row: must not contain a NUL character")
    return values


def _window_query(params: QueryParams, rows: list[str]) -> WindowQuery:
    """The window request *params* and *rows* spell; a 400 naming the parameter that is wrong."""
    view = _require_view(params)
    values = _validate_rows(rows, empty_message="row is required: name a signal as NAME%RADIX")
    ticks_text = params.get("ticks", "")
    columns_text = params.get("columns", "")
    try:
        options = waveform_store.window_options(
            values, ticks_text, columns_text, max_columns=MAX_WINDOW_COLUMNS
        )
        start, end = waveform_store.parse_ticks(ticks_text)
        signals = tuple(
            f"{row.name}%{row.radix}" for row in (view_url.parse_row(v) for v in values)
        )
    except (ValueError, view_url.ViewUrlError) as exc:
        raise WaveformRefusedError(400, str(exc)) from exc
    return WindowQuery(
        view, options, signals=signals, time=f"{start}t:{end}t", columns=int(columns_text)
    )


def window_command(binary: str, store: Path, query: WindowQuery) -> list[str]:
    """The engine's window command; the store follows ``--``."""
    return [binary, "window", *query.options, "--", str(store)]


def window(
    queries: EngineQueries, recorded: RecordedTraces, worktree: Path, params: QueryParams
) -> bytes:
    """The engine window mode's output for the window *params* ask of a trace or view record.

    Accepts at most 256 ``row`` parameters, ``columns`` up to 8,192, and 16 MiB of stdout.
    """
    defer = _defer_usable_check(queries)
    store, rows, _ = _resolve_store_and_rows(
        recorded, worktree, params, with_radix=True, check_usable=not defer
    )
    query = _window_query(params, rows)
    binary = _native_binary()
    return _run_waveform_query(
        queries,
        binary,
        store,
        serve_payload={
            "op": "window",
            "store": str(store),
            "signals": list(query.signals),
            "time": query.time,
            "columns": query.columns,
        },
        command=window_command(binary, store, query),
        refusal_prefix="B-Wave refused the window",
        deferred_usable=defer,
        view=f"window:{query.view}",
    )


@dataclass(frozen=True)
class PointQuery:
    """One point request: the view, tick, engine options, and whether *tick* is ``u64::MAX``."""

    view: str
    tick: int
    options: tuple[str, ...]
    at_end: bool = False
    signals: tuple[str, ...] = ()
    time: str = ""


def _parse_tick(value: str | None) -> int:
    """One whole non-negative 64-bit tick, else a 400 naming ``tick``."""
    if value is None or not _TICK.fullmatch(value):
        raise WaveformRefusedError(400, "tick: must be a whole non-negative tick")
    if len(value) > _MAX_TICK_DIGITS or int(value) > _U64_MAX:
        raise WaveformRefusedError(400, f"tick: must be between 0 and {_U64_MAX}")
    return int(value)


def _point_query(params: QueryParams, rows: list[str]) -> PointQuery:
    """The point request *params* and *rows* spell; a 400 naming the parameter that is wrong."""
    view = _require_view(params)
    values = _validate_rows(rows, empty_message="row is required: name a signal as NAME%RADIX")
    tick = _parse_tick(params.get("tick"))
    at_end = tick == _U64_MAX
    start, end = (_U64_MAX - 1, _U64_MAX) if at_end else (tick, tick + 1)
    try:
        options = waveform_store.window_options(values, f"{start}:{end}", "1")
        signals = tuple(
            f"{row.name}%{row.radix}" for row in (view_url.parse_row(v) for v in values)
        )
    except (ValueError, view_url.ViewUrlError) as exc:
        raise WaveformRefusedError(400, str(exc)) from exc
    return PointQuery(view, tick, options, at_end=at_end, signals=signals, time=f"{start}t:{end}t")


def point_command(binary: str, store: Path, query: PointQuery) -> list[str]:
    """The engine's 1-tick window command for a point query; the store follows ``--``."""
    return [binary, "window", *query.options, "--", str(store)]


def _decode_point_row(raw_row: Any, *, at_end: bool) -> dict[str, Any]:
    row = require_dict(raw_row, field="row")
    name = require_str_value(row.get("name"), field="row.name")
    width = require_int(row.get("width"), field="row.width")
    sample = require_dict(row.get("initial"), field="row.initial")
    if at_end:
        changes = require_list(row.get("changes"), field="row.changes")
        if changes:
            sample = require_dict(changes[-1], field="row.changes[-1]")
    raw_bits = sample.get("bits")
    bits = (
        None if raw_bits is None else require_str_value(raw_bits, field="bits", allow_empty=True)
    )
    value = require_str_value(sample.get("value"), field="value", allow_empty=True)
    return {"name": name, "width": width, "bits": bits, "value": value}


def _decode_point(raw: bytes, tick: int, *, at_end: bool = False) -> dict[str, Any]:
    """Extract each row's exact value at *tick* from the engine's 1-tick window JSON."""
    try:
        payload: object = json.loads(raw.decode("utf-8"))
        document = require_dict(payload, field="window")
        rows = require_list(document.get("rows"), field="window.rows")
        decoded = [_decode_point_row(item, at_end=at_end) for item in rows]
    except (ValueError, UnicodeDecodeError) as exc:
        raise WaveformRefusedError(500, f"B-Wave returned an unreadable point: {exc}") from exc
    return {"tick": tick, "rows": decoded}


def point(
    queries: EngineQueries, recorded: RecordedTraces, worktree: Path, params: QueryParams
) -> dict[str, Any]:
    """Each requested row's exact value at one tick of a trace or view record.

    Accepts at most 256 ``row`` parameters and 16 MiB of stdout.
    """
    defer = _defer_usable_check(queries)
    store, rows, _ = _resolve_store_and_rows(
        recorded, worktree, params, with_radix=True, check_usable=not defer
    )
    query = _point_query(params, rows)
    binary = _native_binary()
    raw = _run_waveform_query(
        queries,
        binary,
        store,
        serve_payload={
            "op": "window",
            "store": str(store),
            "signals": list(query.signals),
            "time": query.time,
            "columns": 1,
        },
        command=point_command(binary, store, query),
        refusal_prefix="B-Wave refused the point",
        deferred_usable=defer,
        view=f"point:{query.view}",
    )
    return _decode_point(raw, query.tick, at_end=query.at_end)


@dataclass(frozen=True)
class JumpQuery:
    """One jump request: the view it belongs to and the engine seek options it asks for."""

    view: str
    options: tuple[str, ...]
    signal: str = ""
    from_tick: str = ""
    direction: str = ""
    match: str = "change"


def _jump_query(params: QueryParams, rows: list[str]) -> JumpQuery:
    """The jump request *params* and *rows* spell; a 400 naming the parameter that is wrong."""
    view = _require_view(params)
    values = _validate_rows(rows, empty_message="row is required: name a signal as NAME%RADIX")
    if len(values) != 1:
        raise WaveformRefusedError(400, "row: a jump takes exactly one row")
    try:
        row = view_url.parse_row(values[0])
    except view_url.ViewUrlError as exc:
        raise WaveformRefusedError(400, str(exc)) from exc
    tick = _parse_tick(params.get("tick"))
    direction = params.get("direction")
    if direction not in ("next", "previous"):
        raise WaveformRefusedError(400, "direction: must be next or previous")
    match = params.get("match", "change")
    if "\0" in match:  # no process argument can carry it
        raise WaveformRefusedError(400, "match: must not contain a NUL character")
    signal = f"{row.name}%{row.radix}"
    from_tick = f"{tick}t"
    options = (
        f"--signal={signal}",
        f"--from={from_tick}",
        f"--direction={direction}",
        f"--match={match}",
    )
    return JumpQuery(
        view, options, signal=signal, from_tick=from_tick, direction=direction, match=match
    )


def jump(
    queries: EngineQueries, recorded: RecordedTraces, worktree: Path, params: QueryParams
) -> bytes:
    """The engine seek's output: the next or previous change of one row of a named trace.

    Accepts one ``row``, a ``tick`` to start from, a ``direction``, and a ``match`` (``change`` by
    default, or a literal the engine judges); 16 MiB of stdout at most.
    """
    defer = _defer_usable_check(queries)
    store = _named_store(worktree, params.get("trace"), recorded, check_usable=not defer)
    query = _jump_query(params, params.getlist("row"))
    binary = _native_binary()
    return _run_waveform_query(
        queries,
        binary,
        store,
        serve_payload={
            "op": "seek",
            "store": str(store),
            "signal": query.signal,
            "from": query.from_tick,
            "direction": query.direction,
            "match": query.match,
        },
        command=[binary, "seek", *query.options, "--", str(store)],
        refusal_prefix="B-Wave refused the jump",
        deferred_usable=defer,
        view=f"jump:{query.view}",
    )


def _scope_request(params: QueryParams) -> tuple[str | None, tuple[str, ...]]:
    values = params.getlist("scope")
    if len(values) > 1:
        raise WaveformRefusedError(400, "scope: must appear at most once")
    scope_path = values[0] if values else None
    try:
        return scope_path, waveform_store.scope_options(scope_path)
    except ValueError as exc:
        raise WaveformRefusedError(400, str(exc)) from exc


def scope_command(binary: str, store: Path, options: tuple[str, ...]) -> list[str]:
    """The engine's direct-children scope listing command; the store follows ``--``."""
    return [binary, "list", *options, "--", str(store)]


def scope(
    queries: EngineQueries, recorded: RecordedTraces, worktree: Path, params: QueryParams
) -> bytes:
    """List one scope's direct child scopes and signals as JSON using the window route's bounds."""
    defer = _defer_usable_check(queries)
    store = _named_store(worktree, params.get("trace"), recorded, check_usable=not defer)
    scope_path, options = _scope_request(params)
    binary = _native_binary()
    return _run_waveform_query(
        queries,
        binary,
        store,
        serve_payload={"op": "scope", "store": str(store), "scope": scope_path},
        command=scope_command(binary, store, options),
        refusal_prefix="B-Wave refused the scope listing",
        deferred_usable=defer,
        view=None,
    )


def _matches_worktree(worktree: Path, raw_worktree: str) -> bool:
    try:
        candidate = Path(raw_worktree)
        return candidate.is_absolute() and candidate.resolve() == worktree.resolve()
    except (OSError, RuntimeError, ValueError):
        return False


def view_link(
    recorded: RecordedTraces, worktree: Path, body: Mapping[str, Any], *, origin: str
) -> dict[str, Any]:
    """Validate a JSON view selection for a named trace and return an inline or view-record URL."""
    try:
        selection = view_records.parse_selection(body)
    except (BoundaryError, view_url.ViewUrlError) as exc:
        raise WaveformRefusedError(400, str(exc)) from exc
    if selection.end > _U64_MAX:
        raise WaveformRefusedError(400, f"ticks: must be between 0 and {_U64_MAX}")
    if len(selection.all_rows) > view_records.MAX_VIEW_ROWS:
        raise WaveformRefusedError(400, f"row: at most {view_records.MAX_VIEW_ROWS} rows per view")
    if any("\0" in row.name for row in selection.all_rows):
        raise WaveformRefusedError(400, "row: must not contain a NUL character")
    if not _matches_worktree(worktree, selection.worktree):
        raise WaveformRefusedError(400, "selection worktree must match the target worktree")
    store = _named_store(worktree, selection.trace, recorded)
    canonical = replace(selection, worktree=str(worktree), trace=str(store))
    try:
        built = view_records.build_view_link(worktree, canonical, origin=origin)
    except (view_records.ViewRecordError, OSError) as exc:
        raise WaveformRefusedError(500, f"cannot store waveform view record: {exc}") from exc
    return {"url": built.url, "record": built.record_id}
