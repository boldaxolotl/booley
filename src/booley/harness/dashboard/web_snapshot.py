"""One worktree's Jobs, resources and admission as plain JSON values.

HTTP-free: ``web`` routes requests and calls ``read_snapshot``.
Sizes are bytes and durations are seconds; timestamps are the stored RFC 3339 strings.
For display, ``ended_text`` carries a finished Job's end time and an ``owner`` label may
carry its start time, both formatted in the user's timezone.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from time import monotonic
from time import time as wall_clock
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from booley.core.booley_dir import resolve_checkout_booley_dir
from booley.core.timefmt import (
    format_duration,
    format_human_datetime,
    format_human_datetime_safe,
    parse_timestamp,
)
from booley.harness.dashboard.card_links import (
    CardLinkContext,
    FlowLinkContributor,
    build_job_card_links,
)
from booley.harness.dashboard.git_worktrees import Registration
from booley.harness.dashboard.jobs import (
    FINISHED_JOB_STATES,
    JobReader,
    JobView,
    bounded_text,
    job_elapsed_seconds,
)
from booley.harness.dashboard.launch import builtin_flow_class
from booley.harness.dashboard.measurement import MeasurementStatus, read_measurement_status
from booley.harness.dashboard.resources import ProcessSampler, Resources, ResourceSampler
from booley.harness.dashboard.reviewed_commit import ReviewStatus, read_review_status
from booley.harness.dashboard.specialist_form import SimRun, sim_runs
from booley.harness.dashboard.thread_titles import ThreadTitles
from booley.harness.dashboard.web_files import card_key
from booley.harness.dashboard.web_report import report_viewer_url
from booley.presentation.report_results import present_job_report
from booley.runtime import job_records, job_slots
from booley.runtime.handles import job_prefix
from booley.runtime.memory_budget import compute_memory_budget
from booley.runtime.pid import DEAD_PROCESS_STATES, ProcessIdentity, observe_process

if TYPE_CHECKING:
    from booley.flows.base import BuiltinFlow

# The newest finished Jobs listed under Results.
MAX_RESULTS = 50
_MIB = 2**20
_QUEUE_DETAIL_LIMIT = 400
_PASSED = frozenset({"pass", "warn"})
_FAILED = frozenset({"fail", "attention"})


def _resolve_thread_titles(
    titles: ThreadTitles,
    unfinished: Sequence[JobView],
    finished: Sequence[JobView],
    limit: int | None,
) -> Mapping[str, str]:
    shown = finished if limit is None or limit >= len(finished) else finished[:limit]
    return titles.resolve(
        job.record.thread
        for job in (*unfinished, *shown)
        if job.record.client == "claude" and job.record.thread
    )


def read_snapshot(
    reader: JobReader,
    sampler: ResourceSampler,
    *,
    processes: ProcessSampler,
    slots: Path | None,
    proc_root: Path,
    worktree: Path,
    branch: str | None,
    titles: ThreadTitles,
    worktree_count: int = 1,
    results_limit: int | None = MAX_RESULTS,
    registrations: Sequence[Registration] = (),
    booley_dir: Path | None = None,
    features: frozenset[str] = frozenset(),
    flow_classes: Mapping[str, type[BuiltinFlow[Any]]] | None = None,
    link_contributors: Mapping[str, Sequence[FlowLinkContributor]] | None = None,
) -> dict[str, Any]:
    """Read every retained Job once and project the part that belongs to *worktree*."""
    assert results_limit is None or results_limit >= 1
    now = wall_clock()
    jobs = _read_jobs(reader, worktree, now)
    sample_now = monotonic()
    resources = sampler.sample(worktree, now=sample_now)
    admission = _admission(jobs, slots, proc_root)
    mine = _worktree_jobs(worktree, jobs)
    measurement = read_measurement_status(worktree, mine, now, main_booley_dir=booley_dir)
    review = read_review_status(worktree, main_booley_dir=booley_dir)
    unfinished, finished = _listed(mine)
    unfinished = _sample_live_jobs(unfinished, processes, sample_now)
    names = _resolve_thread_titles(titles, unfinished, finished, results_limit)
    return {
        "header": _header(
            worktree, branch, resources, admission, worktree_count, measurement, review
        ),
        "now": _now_rows(unfinished, now, names),
        "results": _results(
            finished,
            worktree,
            now,
            names,
            limit=results_limit,
            booley_dir=reader.booley_dir,
            registrations=tuple(registrations),
            features=features,
            flow_classes=flow_classes,
            link_contributors=link_contributors,
        ),
    }


def find_report_job(reader: JobReader, worktree: Path, report: str) -> JobView | None:
    """The Job of *worktree* whose report file is *report*; ``None`` for any other path."""
    jobs = _read_jobs(reader, worktree, wall_clock())
    return next(
        (
            job
            for job in _worktree_jobs(worktree, jobs)
            if job.report_path is not None and str(job.report_path) == report
        ),
        None,
    )


def finished_sim_runs(reader: JobReader, worktree: Path) -> tuple[SimRun, ...]:
    """The finished Simulation Jobs of *worktree*, read now: their directories hold Coverage Records."""
    return sim_runs(_worktree_jobs(worktree, _read_jobs(reader, worktree, wall_clock())))


def worktree_jobs(reader: JobReader, worktree: Path) -> list[JobView]:
    """The Jobs owned by *worktree*, read now through the shared reader."""
    return _worktree_jobs(worktree, _read_jobs(reader, worktree, wall_clock()))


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
    measurement: MeasurementStatus | None = None,
    review: ReviewStatus | None = None,
) -> dict[str, Any]:
    header: dict[str, Any] = {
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
    if measurement is not None:
        header["measurement"] = {
            "text": measurement.text,
            "state": measurement.state,
            "report_url": report_viewer_url(worktree, "measurement", measurement.report),
        }
    if review is not None:
        header["review"] = {
            "text": review.text,
            "state": "reviewed",
            "report_url": report_viewer_url(worktree, "review", review.report),
        }
    return header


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
    if slots is None:
        holders: list[job_slots.SlotToken] = []
    else:
        try:
            holders = job_slots.SlotStore(slots).observe(job_slots.CLASS_MEMORY)[0]
        except (OSError, ValueError):
            holders = []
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


def _sample_live_jobs(
    unfinished: Sequence[JobView], processes: ProcessSampler, sample_now: float
) -> list[JobView]:
    out: list[JobView] = []
    for job in unfinished:
        ident = (
            ProcessIdentity.from_payload(job.record.process_identity)
            if job.state == "running"
            else None
        )
        if ident is None:
            out.append(job)
        else:
            r = processes.sample(ident, now=sample_now)
            out.append(
                dataclasses.replace(
                    job, cpu_percent=r.cpu_percent, memory=r.memory, peak_memory=r.peak_memory
                )
            )
    return out


def _queue_detail(job: JobView) -> str | None:
    if job.state != "queued" or not job.queue:
        return None
    text = (
        job.queue.removeprefix(f"position {job.queue_position}: ")
        if job.queue_position is not None
        else job.queue
    )
    return bounded_text(text, limit=_QUEUE_DETAIL_LIMIT) or None


def _recorded_resources(job: JobView) -> dict[str, Any] | None:
    if job.recorded_resources is None:
        return None
    cpu, peak_mb = job.recorded_resources
    peak_bytes = peak_mb * _MIB
    if not math.isfinite(peak_bytes):
        return None
    try:
        return {"cpu_s": cpu, "peak_rss_bytes": round(peak_bytes)}
    except OverflowError:
        return None


def _read_text(job: JobView) -> str | None:
    rec = job.record
    if rec.read_at:
        read_ts = job_records.parse_stamp(rec.read_at)
        if read_ts is None:
            return None
        formatted = format_human_datetime(rec.read_at)
        end_ts = job_records.parse_stamp(rec.ended_at) if rec.ended_at else None
        return (
            formatted
            if end_ts is None
            else f"{formatted} · {format_duration(max(0.0, read_ts - end_ts))} after end"
        )
    return "unread" if rec.owner is not None else None


def _extra_meta(job: JobView, args: Sequence[Any] | None = None) -> dict[str, Any]:
    started_at = job.record.run_started_at or job.record.started_at
    rows = (
        present_job_report(
            {}, endpoint=job.record.endpoint, exit_code=None, argv=job.record.argv
        ).args
        if args is None
        else args
    )
    return {
        "card_key": card_key(job),
        "run_id": job.record.run_id,
        "started_at": started_at,
        "started_text": format_human_datetime_safe(started_at) if started_at else None,
        "args": [{"label": r.label, "value": r.value} for r in rows],
    }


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
            "queue_detail": _queue_detail(job),
            "eda_tool": bounded_text(job.recorded_eda_tools or job.eda_tool) or None,
            "resources": (
                None
                if job.cpu_percent is None and job.memory is None and job.peak_memory is None
                else {
                    "cpu_percent": job.cpu_percent,
                    "memory_bytes": job.memory,
                    "peak_memory_bytes": job.peak_memory,
                }
            ),
            **_extra_meta(job),
        }
        for job in unfinished
    ]


def _result_links(
    job: JobView,
    worktree: Path,
    features: frozenset[str],
    flow_classes: Mapping[str, type[BuiltinFlow[Any]]] | None,
) -> list[dict[str, str]]:
    endpoint = job.record.endpoint
    flow_cls = (flow_classes or {}).get(endpoint) or builtin_flow_class(endpoint)
    if flow_cls is None:
        return []
    links = flow_cls.result_card_links(worktree, job.report_path, job.report, features=features)
    return [
        {"label": lk.label, "url": lk.url}
        if lk.url is not None
        else {"label": lk.label, "note": lk.note or ""}
        for lk in links
    ]


def _job_card_links(
    job: JobView,
    worktree: Path,
    booley_dir: Path,
    registrations: tuple[Registration, ...],
    features: frozenset[str],
    flow_classes: Mapping[str, type[BuiltinFlow[Any]]] | None,
    link_contributors: Mapping[str, Sequence[FlowLinkContributor]] | None,
) -> list[dict[str, str]]:
    ctx = CardLinkContext(job, worktree, booley_dir, registrations, features)
    links = build_job_card_links(ctx, contributors=link_contributors)
    seen = {item["url"] for item in links if "url" in item}
    for extra in _result_links(job, worktree, features, flow_classes):
        url = extra.get("url")
        if url is None or url not in seen:
            if url is not None:
                seen.add(url)
            links.append(extra)
    return links


def _line_items(rows: Sequence[Any]) -> list[dict[str, str]]:
    return [{"label": r.label, "value": r.value, "semantic": r.semantic} for r in rows]


def _result_row(
    job: JobView,
    presentation: Any,
    worktree: Path,
    now: float,
    titles: Mapping[str, str],
    links: list[dict[str, str]],
) -> dict[str, Any]:
    has_report = job.report is not None
    return {
        "handle": job_label(job.handle, job.record.endpoint),
        "flow": job.record.endpoint,
        "target": job_records.target_arg(job.record.argv),
        "owner": _owner(job, titles),
        "owner_key": _owner_key(job),
        "result": presentation.flow_word.value,
        "headline": presentation.headline or None,
        "exit_code": job.record.exit_code,
        "ended_at": job.record.ended_at,
        "ended_text": format_human_datetime(job.record.ended_at) if job.record.ended_at else None,
        "duration_s": job_elapsed_seconds(job, now),
        "read_at": job.record.read_at,
        "read_text": _read_text(job),
        "unread": bool(job.record.owner is not None and not job.record.read_at),
        "eda_tool": bounded_text(job.recorded_eda_tools) or None,
        "resources": _recorded_resources(job),
        "report_url": report_url(worktree, job),
        "raw_report_url": raw_report_url(worktree, job),
        "links": links,
        "facts": _line_items(presentation.result_rows) if has_report else [],
        "metrics": _line_items(presentation.metrics) if has_report else [],
        **_extra_meta(job, presentation.args),
    }


def _results(
    finished: Sequence[JobView],
    worktree: Path,
    now: float,
    titles: Mapping[str, str],
    *,
    limit: int | None = MAX_RESULTS,
    booley_dir: Path,
    registrations: tuple[Registration, ...],
    features: frozenset[str] = frozenset(),
    flow_classes: Mapping[str, type[BuiltinFlow[Any]]] | None = None,
    link_contributors: Mapping[str, Sequence[FlowLinkContributor]] | None = None,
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
            links = _job_card_links(
                job, worktree, booley_dir, registrations, features, flow_classes, link_contributors
            )
            rows.append(_result_row(job, presentation, worktree, now, titles, links))
    return {
        "jobs": rows,
        "total": len(finished),
        "passed": passed,
        "failed": failed,
        "truncated": len(rows) < len(finished),
    }


def _report_link(route: str, worktree: Path, job: JobView) -> str | None:
    if job.report_path is None:
        return None
    query = urlencode(
        {"worktree": str(worktree), "report": str(job.report_path)}, errors="replace"
    )
    return f"{route}?{query}"


def report_url(worktree: Path, job: JobView) -> str | None:
    """Where the Job's HTML report page is served, or ``None`` when it has none."""
    return _report_link("/report/job", worktree, job)


def raw_report_url(worktree: Path, job: JobView) -> str | None:
    """Where the Job's raw JSON report is served, or ``None`` when it has none."""
    return _report_link("/api/report", worktree, job)
