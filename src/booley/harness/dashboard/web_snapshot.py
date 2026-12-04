"""One worktree's Jobs, resources and admission as plain JSON values.

HTTP-free: ``web`` routes requests and calls ``read_snapshot``.
Sizes are bytes and durations are seconds; timestamps are the stored RFC 3339 strings.
For display, ``ended_text`` carries a finished Job's end time and an ``owner`` label may
carry its start time, both formatted in the user's timezone.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from time import monotonic
from time import time as wall_clock
from typing import Any
from urllib.parse import urlencode

from booley.harness.dashboard.jobs import (
    FINISHED_JOB_STATES,
    JobReader,
    JobView,
    job_elapsed_seconds,
)
from booley.harness.dashboard.resources import Resources, ResourceSampler
from booley.harness.dashboard.specialist_form import SimRun, sim_runs
from booley.harness.dashboard.thread_titles import ThreadTitles
from booley.presentation.report_results import present_job_report
from booley.runtime import job_records, job_slots
from booley.runtime.booley_dir import resolve_checkout_booley_dir
from booley.runtime.handles import job_prefix
from booley.runtime.memory_budget import compute_memory_budget
from booley.runtime.pid import DEAD_PROCESS_STATES, observe_process
from booley.runtime.timefmt import (
    format_human_datetime,
    format_human_datetime_safe,
    parse_timestamp,
)

# The newest finished Jobs listed under Results.
MAX_RESULTS = 50
_MIB = 2**20
_PASSED = frozenset({"pass", "warn"})
_FAILED = frozenset({"fail", "attention"})


def read_snapshot(
    reader: JobReader,
    sampler: ResourceSampler,
    *,
    slots: Path | None,
    proc_root: Path,
    worktree: Path,
    branch: str | None,
    titles: ThreadTitles,
    worktree_count: int = 1,
    results_limit: int | None = MAX_RESULTS,
) -> dict[str, Any]:
    """Read every retained Job once and project the part that belongs to *worktree*."""
    assert results_limit is None or results_limit >= 1
    now = wall_clock()
    jobs = _read_jobs(reader, worktree, now)
    resources = sampler.sample(worktree, now=monotonic())
    admission = _admission(jobs, slots, proc_root)
    mine = _worktree_jobs(worktree, jobs)
    unfinished, finished = _listed(mine)
    shown = (
        finished
        if results_limit is None or results_limit >= len(finished)
        else finished[:results_limit]
    )
    names = titles.resolve(
        job.record.thread
        for job in (*unfinished, *shown)
        if job.record.client == "claude" and job.record.thread
    )
    return {
        "header": _header(worktree, branch, resources, admission, worktree_count),
        "now": _now_rows(unfinished, now, names),
        "results": _results(finished, worktree, now, names, limit=results_limit),
    }


def find_report(reader: JobReader, worktree: Path, report: str) -> Path | None:
    """The report file a Job of *worktree* links to as *report*; ``None`` for any other path."""
    jobs = _read_jobs(reader, worktree, wall_clock())
    return next(
        (
            job.report_path
            for job in _worktree_jobs(worktree, jobs)
            if job.report_path is not None and str(job.report_path) == report
        ),
        None,
    )


def finished_sim_runs(reader: JobReader, worktree: Path) -> tuple[SimRun, ...]:
    """The finished Simulation Jobs of *worktree*, read now: their directories hold Coverage Records."""
    return sim_runs(_worktree_jobs(worktree, _read_jobs(reader, worktree, wall_clock())))


def _read_jobs(reader: JobReader, worktree: Path, now: float) -> tuple[JobView, ...]:
    # A checkout outside the Main Booley Directory keeps its Standalone Jobs' reports in
    # its own Booley Directory.
    try:
        extra = (resolve_checkout_booley_dir(worktree).resolve(),)
    except (OSError, ValueError, RuntimeError):
        extra = ()
    return reader.read(now=now, artifact_roots=extra).jobs


def _worktree_jobs(worktree: Path, jobs: Sequence[JobView]) -> list[JobView]:
    resolved: dict[str, Path | None] = {}
    mine: list[JobView] = []
    for job in jobs:
        checkout = job.checkout
        if not checkout:
            continue
        if checkout not in resolved:
            try:
                resolved[checkout] = Path(checkout).resolve()
            except (OSError, ValueError, RuntimeError):
                resolved[checkout] = None
        if resolved[checkout] == worktree:
            mine.append(job)
    return mine


def _header(
    worktree: Path,
    branch: str | None,
    resources: Resources,
    admission: dict[str, Any],
    worktree_count: int,
) -> dict[str, Any]:
    return {
        "worktree": str(worktree),
        "branch": branch,
        "worktree_count": worktree_count,
        "resources": {
            "cpu_percent": resources.cpu_percent,
            "memory_bytes": resources.memory,
            "memory_limit_bytes": resources.memory_limit,
            "disk_free_bytes": resources.disk_free,
        },
        "admission": admission,
    }


def _admission(jobs: Sequence[JobView], slots: Path | None, proc_root: Path) -> dict[str, Any]:
    """Sandbox-wide Job admission: the Memory Budget, memory claims and Job counts.

    Every Job record is one Job, so a Job holding several memory claims counts once.
    """
    try:
        budget: int | None = compute_memory_budget(proc_root=proc_root).bytes
        unavailable = None
    except (OSError, ValueError) as exc:
        budget, unavailable = None, str(exc)
    reserved, alone = _memory_claims(slots, proc_root)
    return {
        "memory_budget_bytes": budget,
        "memory_budget_unavailable": unavailable,
        "reserved_bytes": reserved,
        "running_alone": alone,
        "running_jobs": sum(job.state == "running" for job in jobs),
        "queued_jobs": sum(job.state == "queued" for job in jobs),
    }


def _memory_claims(slots: Path | None, proc_root: Path) -> tuple[int, bool]:
    """Bytes reserved by live memory holders, and whether one runs alone.

    Reads without reaping, so a holder whose owner is gone but not yet reaped is skipped.
    """
    holders = (
        [] if slots is None else job_slots.SlotStore(slots).observe(job_slots.CLASS_MEMORY)[0]
    )
    claims = [
        token.memory
        for token in holders
        if token.memory is not None
        and (
            token.owner_identity is None
            or observe_process(token.owner_identity, proc_root=proc_root).state
            not in DEAD_PROCESS_STATES
        )
    ]
    reserved = sum(claim.reservation_mb or 0.0 for claim in claims)
    return round(reserved * _MIB), any(claim.run_alone for claim in claims)


def job_label(handle: str, endpoint: str) -> str:
    """What a Job's row shows: its handle, else ``J-SIM?`` for a live Job whose handle was not reserved."""
    return handle or job_prefix(endpoint) + "?"


def _owner(job: JobView, titles: Mapping[str, str]) -> str:
    """The title of the thread that started the Job, else what a user can match to the thread.

    A Claude thread id is T3 Code's own and appears in the thread's link. T3 Code does not
    show a Codex thread id, so a Codex Job names its start time instead (#5934).
    A Job without a recorded thread is its client when one is recorded, else ``you``.
    """
    record = job.record
    if not record.thread:
        return record.client or "you"
    if title := titles.get(record.thread):
        return title
    if record.client == "claude":
        return f"claude · {record.thread[-8:]}"
    return f"{record.client} · started {format_human_datetime_safe(record.started_at)}"


def _owner_key(job: JobView) -> str:
    """Stable owner identity across thread title resolution and refresh."""
    record = job.record
    if record.thread:
        return f"{record.client or 'thread'}:{record.thread}"
    return record.client or "you"


def _result_headline(word: str, flow_result: str) -> str | None:
    prefix = f"{word} · "
    return flow_result.removeprefix(prefix) if flow_result.startswith(prefix) else None


def _started(job: JobView) -> float:
    return parse_timestamp(job.record.started_at).timestamp()


def _finished_at(job: JobView) -> float:
    return parse_timestamp(job.record.ended_at or job.record.started_at).timestamp()


def _listed(jobs: Sequence[JobView]) -> tuple[list[JobView], list[JobView]]:
    """The unfinished Jobs, newest first, and all retained finished Jobs, newest first."""
    unfinished = sorted(
        (job for job in jobs if job.state not in FINISHED_JOB_STATES), key=_started, reverse=True
    )
    finished = sorted(
        (job for job in jobs if job.state in FINISHED_JOB_STATES), key=_finished_at, reverse=True
    )
    return unfinished, finished


def _now_rows(
    unfinished: Sequence[JobView], now: float, titles: Mapping[str, str]
) -> list[dict[str, Any]]:
    return [
        {
            "handle": job_label(job.handle, job.record.endpoint),
            "flow": job.record.endpoint,
            "target": job_records.target_arg(job.record.argv),
            "owner": _owner(job, titles),
            "state": job.state,
            "stage": job.stage,
            "elapsed_s": job_elapsed_seconds(job, now),
            "queue_position": job.queue_position,
        }
        for job in unfinished
    ]


def _result_row(
    job: JobView,
    word: str,
    headline: str | None,
    worktree: Path,
    now: float,
    titles: Mapping[str, str],
) -> dict[str, Any]:
    return {
        "handle": job_label(job.handle, job.record.endpoint),
        "flow": job.record.endpoint,
        "target": job_records.target_arg(job.record.argv),
        "owner": _owner(job, titles),
        "owner_key": _owner_key(job),
        "result": word,
        "headline": headline,
        "ended_at": job.record.ended_at,
        "ended_text": (
            format_human_datetime(job.record.ended_at) if job.record.ended_at else None
        ),
        "duration_s": job_elapsed_seconds(job, now),
        "report_url": report_url(worktree, job),
    }


def _results(
    finished: Sequence[JobView],
    worktree: Path,
    now: float,
    titles: Mapping[str, str],
    *,
    limit: int | None = MAX_RESULTS,
) -> dict[str, Any]:
    """The listed finished Jobs, with pass/fail counts and totals over all retained Jobs."""
    rows: list[dict[str, Any]] = []
    passed = failed = 0
    for index, job in enumerate(finished):
        presentation = present_job_report(
            job.report or {},
            endpoint=job.record.endpoint,
            exit_code=job.record.exit_code,
            argv=job.record.argv,
        )
        semantic = presentation.flow_word.semantic
        passed += semantic in _PASSED
        failed += semantic in _FAILED
        if limit is None or index < limit:
            word = presentation.flow_word.value
            headline = _result_headline(word, presentation.flow_result.value)
            rows.append(_result_row(job, word, headline, worktree, now, titles))
    return {
        "jobs": rows,
        "total": len(finished),
        "passed": passed,
        "failed": failed,
        "truncated": len(rows) < len(finished),
    }


def report_url(worktree: Path, job: JobView) -> str | None:
    """Where the Job's report is served, or ``None`` when it has none."""
    if job.report_path is None:
        return None
    query = urlencode({"worktree": str(worktree), "report": str(job.report_path)})
    return f"/api/report?{query}"
