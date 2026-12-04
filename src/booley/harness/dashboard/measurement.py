"""Per-worktree Measurement status for the Dashboard: Git history, run store, and live Jobs."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from booley.core.booley_dir import main_booley_dir_of, resolve_checkout_booley_dir
from booley.core.boundary import as_int
from booley.harness.dashboard.jobs import JobView, job_elapsed_seconds
from booley.measurement.base import BaseError, resolve_base
from booley.measurement.mcp_job import MEASURE_ENDPOINT, read_progress
from booley.measurement.metrics_file import METRICS_FILE
from booley.measurement.run_key import (
    MeasurementKey,
    RulesNotVersionedError,
    resolve_measurement_key,
)
from booley.measurement.run_store import MeasurementStore, MeasurementStoreError, StoredRun
from booley.runtime.pinned_history import FileCommitError, raw_git
from booley.runtime.timefmt import format_duration

SHORT = 7
_COUNTED = (("error", "error"), ("unmet", "unmet"), ("not_evaluated", "not evaluated"))


@dataclass(frozen=True)
class MeasurementStatus:
    """One worktree's Measurement status for the Dashboard header."""

    text: str
    state: str
    report: Path | None = None


def measuring_text(progress: Mapping[str, object] | None, elapsed_s: float | None) -> str:
    """Format live progress: ``measuring 2/5 · 14m 00s`` or ``measuring · 14m 00s``."""
    counts: Mapping[str, object] = progress if isinstance(progress, Mapping) else {}
    finished, total = as_int(counts.get("finished")), as_int(counts.get("total"))
    count = f" {finished}/{total}" if finished is not None and total is not None else ""
    elapsed = "" if elapsed_s is None else f" · {format_duration(elapsed_s)}"
    return f"measuring{count}{elapsed}"


def first_parent_history(checkout: Path, head: str) -> list[tuple[str, str]]:
    """``(commit, tree)`` pairs on first-parent history from *head* back to Base merge-base."""
    try:
        stop = resolve_base(checkout, head).commit or head
    except BaseError:
        stop = head
    raw = raw_git(checkout, "log", "--first-parent", "--format=%H %T", head, "--not", f"{stop}^@")
    return [
        (parts[0], parts[1])
        for line in raw.decode("utf-8", "replace").splitlines()
        if len(parts := line.split()) == 2
    ]


def _readable_head(worktree: Path) -> str | None:
    """HEAD commit SHA when *worktree* declares ``metrics.toml`` tables and Git can read HEAD."""
    try:
        raw = (resolve_checkout_booley_dir(worktree) / METRICS_FILE).read_bytes()
        data = tomllib.loads(raw.decode("utf-8"))
        if not any(
            isinstance(tables, dict) and any(isinstance(tbl, dict) for tbl in tables.values())
            for name, tables in data.items()
            if name != "defaults"
        ):
            return None
        return (
            raw_git(worktree, "rev-parse", "--verify", "HEAD^{commit}")
            .decode("utf-8", "replace")
            .strip()
        )
    except (FileCommitError, OSError, ValueError, RuntimeError):
        return None


def stored_measurement_status(
    worktree: Path, *, main_booley_dir: Path | None = None
) -> MeasurementStatus | None:
    """Stored Measurement status of *worktree*, or ``None`` without ``metrics.toml`` tables."""
    head = _readable_head(worktree)
    if head is None:
        return None
    try:
        history = first_parent_history(worktree, head)
        store = MeasurementStore(main_booley_dir or main_booley_dir_of(worktree))
        try:
            booley_tree: str | None = resolve_measurement_key(worktree, head).key.booley_tree
        except RulesNotVersionedError:
            booley_tree = None
    except (FileCommitError, OSError, ValueError, RuntimeError):
        return None
    return None if not history else _status_from_store(store, head, booley_tree, history)


def read_measurement_status(
    worktree: Path, jobs: Sequence[JobView], now: float, *, main_booley_dir: Path | None = None
) -> MeasurementStatus | None:
    """Live ``measuring`` status when a ``measure`` Job runs in *worktree*, else stored status."""
    if _readable_head(worktree) is None:
        return None
    running = _running_measure_job(worktree, jobs)
    if running is not None:
        progress = running.record.progress or read_progress(running.root / running.record.run_id)
        return MeasurementStatus(
            measuring_text(progress, job_elapsed_seconds(running, now)), "measuring"
        )
    return stored_measurement_status(worktree, main_booley_dir=main_booley_dir)


def _status_from_store(
    store: MeasurementStore, head: str, booley_tree: str | None, history: list[tuple[str, str]]
) -> MeasurementStatus | None:
    short = head[:SHORT]
    try:
        runs = store.history(MeasurementKey(history[0][1], booley_tree))
    except MeasurementStoreError:
        return None
    latest = runs[-1] if runs else None
    if latest is not None and latest.measured:
        return MeasurementStatus(f"Measured {short}", "measured", _report(latest))
    parsed = _latest_summary(latest)
    if parsed is None:
        return None
    summary, state = parsed
    ancestor = _measured_ancestor(store, history[1:], booley_tree)
    if ancestor is None:
        return MeasurementStatus(
            f"latest {short}: {summary}", state, _report(latest) if latest else None
        )
    commit, run = ancestor
    report = _report(latest) if latest is not None else _report(run)
    return MeasurementStatus(
        f"last Measured {commit[:SHORT]} · latest {short}: {summary}", state, report
    )


def _latest_summary(run: StoredRun | None) -> tuple[str, str] | None:
    if run is None:
        return "not measured", "unmeasured"
    try:
        verdicts = [r["verdict"] for table in run.document["tables"] for r in table["results"]]
    except (KeyError, TypeError):
        return None
    parts = [
        f"{count} {label}" + ("s" if verdict == "error" and count != 1 else "")
        for verdict, label in _COUNTED
        if (count := verdicts.count(verdict))
    ]
    return (", ".join(parts) or run.status.value), ("error" if "error" in verdicts else "unmet")


def _measured_ancestor(
    store: MeasurementStore, ancestors: list[tuple[str, str]], booley_tree: str | None
) -> tuple[str, StoredRun] | None:
    for commit, tree in ancestors:
        try:
            run = store.measured(MeasurementKey(tree, booley_tree))
        except MeasurementStoreError:
            continue
        if run is not None:
            return commit, run
    return None


def _running_measure_job(worktree: Path, jobs: Sequence[JobView]) -> JobView | None:
    here = worktree.resolve()
    inside: list[JobView] = []
    for job in jobs:
        if job.record.endpoint != MEASURE_ENDPOINT or job.state != "running" or not job.checkout:
            continue
        try:
            if Path(job.checkout).resolve() == here:
                inside.append(job)
        except (OSError, ValueError, RuntimeError):
            continue
    return max(inside, key=lambda job: job.record.started_at, default=None)


def _report(run: StoredRun) -> Path | None:
    return run.markdown.resolve() if run.markdown.is_file() else None
