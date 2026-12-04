"""Dashboard Job history and Job handles."""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from booley.core.booley_layout import JOB_LOGS_DIR_NAME
from booley.core.boundary import as_dict, as_float
from booley.harness.standalone_job import standalone_jobs_dir
from booley.runtime import job_records
from booley.runtime.handles import HandleStore, job_handle_expired
from booley.runtime.job_observation import JobObservation, JobObserver
from booley.runtime.timefmt import parse_timestamp
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TARGET_AWARE_FLOWS, FuseSocError

MAX_INTERACTIVE_ROOTS = 64
_TEXT_LIMIT = 180
TERMINAL_JOB_STATES = frozenset({"completed", "failed", "cancelled"})
# An orphaned process is known dead even though its Job record never finalized.
FINISHED_JOB_STATES = TERMINAL_JOB_STATES | {"orphaned"}


def bounded_text(value: str, *, limit: int = _TEXT_LIMIT) -> str:
    """Drop terminal control characters, collapse whitespace, and cap length."""
    if any((ord(char) < 32 and char not in "\n\r\t") or 127 <= ord(char) < 160 for char in value):
        return ""
    value = value.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    return value[:limit] + ("…" if len(value) > limit else "")


@dataclass(frozen=True)
class JobView(JobObservation):
    """A neutral observation enriched for Dashboard display."""

    handle: str = ""
    # The checkout whose Dashboard shows the Job; ``None`` when none does.
    checkout: str | None = None
    cpu_percent: float | None = None
    memory: int | None = None
    peak_memory: int | None = None
    eda_tool: str = ""

    @property
    def recorded_resources(self) -> tuple[float, float] | None:
        """Recorded ``(cpu_seconds, peak_rss_mb)`` from the Flow report, or ``None``."""
        resources = as_dict((self.report or {}).get("resources"))
        if not resources:
            return None
        try:
            vals = [as_float(resources.get(k)) for k in ("cpu_user_s", "cpu_sys_s", "peak_rss_mb")]
        except OverflowError:
            return None
        if any(v is None or v < 0 for v in vals):
            return None
        user, system, peak = vals[0], vals[1], vals[2]
        assert user is not None and system is not None and peak is not None
        return (user + system, peak) if math.isfinite(user + system) else None

    @property
    def recorded_eda_tools(self) -> str:
        """EDA tools recorded in the Flow report, or ``""`` when absent or malformed."""
        report = self.report or {}
        if tools := as_dict(report.get("eda_tools")):
            pairs = sorted(
                (bounded_text(k), bounded_text(v) if isinstance(v, str) else "")
                for k, v in tools.items()
                if isinstance(k, str) and bounded_text(k)
            )
            if any(v for _, v in pairs):
                return ", ".join(f"{k}: {v or 'not recorded'}" for k, v in pairs)
        eda_tool = report.get("eda_tool") or report.get("tool")
        return bounded_text(eda_tool) if isinstance(eda_tool, str) else ""


@dataclass(frozen=True)
class JobSnapshot:
    """Prepared Dashboard rows with isolated observation diagnostics."""

    jobs: tuple[JobView, ...]
    diagnostics: tuple[str, ...] = ()


class RetainedRoots(NamedTuple):
    """Job roots split by what is read from them."""

    # Finished-Job history is read from these: the caller's root, then the newest sessions.
    history: tuple[Path, ...]
    # Every other session root, newest first: only its unfinished Jobs are read.
    older: tuple[Path, ...]


def retained_job_roots(booley_dir: Path, *, interactive_root: Path | None = None) -> RetainedRoots:
    """Interactive roots: the caller's own root and the newest sessions, then the rest.

    Ordered by what a bounded scan must not lose. Every session root is statted once.
    """
    roots = [] if interactive_root is None else [interactive_root]
    sessions = []
    for path in booley_dir.glob(f"{JOB_LOGS_DIR_NAME}/*/.runtime/jobs"):
        try:
            sessions.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    newest_first = [path for _, path in sorted(sessions, key=lambda item: item[0], reverse=True)]
    history = dict.fromkeys((*roots, *newest_first[:MAX_INTERACTIVE_ROOTS]))
    older = (path for path in newest_first[MAX_INTERACTIVE_ROOTS:] if path not in history)
    return RetainedRoots(tuple(history), tuple(older))


class JobReader:
    """Compose retained history and display policy over one persistent observer."""

    def __init__(
        self,
        booley_dir: Path,
        *,
        main: Path | None = None,
        slots_root: Path | None = None,
        proc_root: Path = Path("/proc"),
    ) -> None:
        self._booley_dir = booley_dir
        self._main = main
        self._observer = JobObserver(booley_dir, slots_root=slots_root, proc_root=proc_root)

    def read(
        self,
        *,
        interactive_root: Path | None = None,
        now: float | None = None,
        artifact_roots: Sequence[Path] = (),
    ) -> JobSnapshot:
        """Read the retained Job history and every unfinished Job into one display snapshot.

        Reports are also found under *artifact_roots* (a checkout's own Booley
        Directory outside the Main Booley Directory).
        """
        roots = retained_job_roots(self._booley_dir, interactive_root=interactive_root)
        observed = self._observer.read(
            roots.history, unfinished_roots=roots.older, artifact_roots=artifact_roots
        )
        handles, diagnostics = HandleStore(self._booley_dir).snapshot()
        when = time.time() if now is None else now
        standalone = standalone_jobs_dir(self._booley_dir)
        catalogs: dict[str, TargetCatalog | None] = {}
        rows = tuple(
            _job_view(job, handles, when, standalone, self._main, catalogs)
            for job in observed.jobs
        )
        return JobSnapshot(rows, (*observed.diagnostics, *diagnostics))


def _configured_eda_tool(
    rec: job_records.JobRecord,
    state: str,
    checkout: str | None,
    catalogs: dict[str, TargetCatalog | None],
) -> str:
    target, in_flow = job_records.target_arg(rec.argv), rec.endpoint in TARGET_AWARE_FLOWS
    if state in FINISHED_JOB_STATES or not checkout or (target is None and not in_flow):
        return ""
    if checkout not in catalogs:
        try:
            catalogs[checkout] = TargetCatalog.build(checkout)
        except (OSError, ValueError, FuseSocError):
            catalogs[checkout] = None
    catalog = catalogs[checkout]
    if catalog is None:
        return ""
    try:
        if target is not None:
            handles = catalog.select_many(target, for_flow=rec.endpoint if in_flow else None)
        else:
            eligible = catalog.list(for_flow=rec.endpoint)
            handles = eligible if len(eligible) == 1 else ()
    except (OSError, ValueError, FuseSocError):
        return ""
    return ", ".join(dict.fromkeys(h.eda_tool for h in handles if h.eda_tool))


def _job_view(
    job: JobObservation,
    handles: dict[str, str],
    now: float,
    standalone: Path,
    main: Path | None,
    catalogs: dict[str, TargetCatalog | None],
) -> JobView:
    record = job.record
    state = job.state
    checkout = record.work_dir
    if not checkout and main is not None and job.root != standalone:
        # An MCP server can leave ``work_dir`` out (older ones did for a Job run in
        # their cwd), and a Developer Agent's server cwd is the main checkout.
        checkout = str(main)
    if job.root == standalone:
        # A Standalone Job has no supervisor: its dead process is a failed run.
        state = "failed" if state == "orphaned" else state
    handle = handles.get(record.run_id, "")
    if not handle and job_handle_expired(record, now):
        # A pruned Job is history, not an unallocated live one: name it by run ID
        # so it does not show the live-only "?".
        handle = record.run_id
    return JobView(
        root=job.root,
        record=job.record,
        state=state,
        report=job.report,
        report_path=job.report_path,
        stage=job.stage,
        diagnostic=job.diagnostic,
        artifacts=job.artifacts,
        queue=job.queue,
        queue_position=job.queue_position,
        handle=handle,
        checkout=checkout,
        eda_tool=_configured_eda_tool(record, state, checkout, catalogs),
    )


def job_elapsed_seconds(job: JobView, now: float | None = None) -> float | None:
    """Extract an interval, freezing terminal Jobs even without an end stamp."""
    if job.state in TERMINAL_JOB_STATES and not job.record.ended_at:
        reported = as_float((job.report or {}).get("elapsed_s"))
        return reported if reported is not None and reported >= 0 else None
    try:
        start = parse_timestamp(job.record.run_started_at or job.record.started_at).timestamp()
        end = (
            parse_timestamp(job.record.ended_at).timestamp()
            if job.record.ended_at
            else (time.time() if now is None else now)
        )
        return max(0, end - start)
    except ValueError:
        return None
