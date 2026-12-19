"""Per-Project Job resource history: transactional SQLite WAL store, ignored by Git.

The history lives in the shared SQLite WAL database at
``<Booley Directory>/common/runtime/jobs/slots/admission.db`` (``common/``
is Git-ignored). Writers serialize via ``BEGIN IMMEDIATE`` transactions and bump a
monotonic ``history_revision`` counter in ``store_meta`` on every commit. Each
history key keeps its newest ``MAX_JOBS_PER_KEY`` Jobs' records, with no
overall cap. A key whose newest record is older than ``MAX_KEY_AGE`` is deleted
on the next write.
"""

from __future__ import annotations

import json
import logging
import os
import statistics
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from booley.core import booley_dir_parts
from booley.core.atomic_files import keep_unreadable
from booley.core.booley_dir import create_common_folder
from booley.core.boundary import (
    as_dict,
    is_str_list,
    require_bool_value,
    require_dict,
    require_finite_number,
    require_str_value,
)
from booley.core.timefmt import format_duration, parse_timestamp
from booley.runtime import admission_db

logger = logging.getLogger(__name__)

SCHEMA = "booley.job-resource-history/v1"
MAX_JOBS_PER_KEY = 20
MAX_KEY_AGE = timedelta(days=90)
# Set by Doctor on every Flow run it starts; such runs write no records.
DOCTOR_RUN_ENV = "BOOLEY_INTERNAL_DOCTOR_RUN"


def is_doctor_run() -> bool:
    """Whether this process runs a Flow started by ``booley doctor``."""
    return bool(os.environ.get(DOCTOR_RUN_ENV))


_GroupKey = tuple[str, str, str, str]

_INSERT_RECORD_SQL = """
INSERT INTO resource_history (
    target, phase, flags_json, test_run, job_id,
    finished_at, finished_epoch, peak_memory_mb, peak_swap_mb,
    container_peak_delta_mb, wall_s, solo, record_json
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def history_path(booley_dir: Path) -> Path:
    return booley_dir_parts.RESOURCE_HISTORY.under(booley_dir) / "history.json"


class HistoryKey(NamedTuple):
    """What one history record is about: a Target's phase, with its flags and Test Run."""

    target: str
    phase: str
    flags: tuple[str, ...]
    test_run: str


def history_key(record: dict[str, Any]) -> HistoryKey:
    """The :class:`HistoryKey` of a stored record."""
    key = record["key"]
    return HistoryKey(key["target"], key["phase"], tuple(key["flags"]), key["test_run"])


def memory_peak_mb(record: dict[str, Any]) -> Any:
    """A record's memory peak: resident plus swap, else the resident peak older records hold."""
    with_swap = record.get("peak_memory_with_swap_mb")
    return record["peak_memory_mb"] if with_swap is None else with_swap


def _is_legacy_specialist_record(record: dict[str, Any]) -> bool:
    """True for a Specialist row written by v0.5.1 ``history.json``."""
    key = record.get("key")
    if not isinstance(key, dict):
        return False
    if key.get("specialist") is not None:
        return True
    phase = key.get("phase")
    return isinstance(phase, str) and phase.startswith("specialist:")


def _parse_history_revision(meta: dict[str, str], db_path: Path) -> int:
    raw = meta.get("history_revision")
    if raw is None:
        raise ValueError(f"{db_path}: missing history_revision")
    try:
        revision = int(raw)
    except ValueError as exc:
        raise ValueError(f"{db_path}: invalid history_revision {raw!r}") from exc
    if revision < 0:
        raise ValueError(f"{db_path}: negative history_revision {revision}")
    return revision


def history_revision(booley_dir: Path) -> int:
    """Committed monotonic history revision; ``0`` when the database is absent or uninitialized."""
    db_path = admission_db.admission_db_path(booley_dir)
    if not db_path.exists():
        return 0
    with admission_db.open_read(db_path) as conn:
        meta = admission_db.read_store_meta(conn, db_path)
        if meta is None:
            return 0
        if "history_revision" not in meta and meta.get("legacy_history_imported") != "1":
            return 0
        return _parse_history_revision(meta, db_path)


def _load_legacy_records(path: Path) -> list[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    document = as_dict(json.loads(raw))
    if document is None or document.get("$schema") != SCHEMA:
        raise ValueError(f"{path}: not a {SCHEMA} document")
    records = document.get("records")
    if not isinstance(records, list):
        raise ValueError(f"{path}: records must be a list")
    parsed = [require_dict(item, field="record") for item in records]
    return [item for item in parsed if not _is_legacy_specialist_record(item)]


def _decode_record_json(raw: Any, db_path: Path) -> dict[str, Any]:
    if not isinstance(raw, str):
        raise ValueError(f"{db_path}: record_json must be text")
    return require_dict(json.loads(raw), field=f"{db_path}: record_json")


def load_records(booley_dir: Path) -> list[dict[str, Any]]:
    """Read the history read-only; never creates the database or mutates disk."""
    db_path = admission_db.admission_db_path(booley_dir)
    if not db_path.exists():
        return _load_legacy_records(history_path(booley_dir))
    with admission_db.open_read(db_path) as conn:
        meta = admission_db.read_store_meta(conn, db_path)
        if meta is None:
            return _load_legacy_records(history_path(booley_dir))
        tables = admission_db.list_user_tables(conn)
        if "resource_history" not in tables:
            if meta.get("legacy_history_imported") != "1":
                return _load_legacy_records(history_path(booley_dir))
            raise ValueError(f"{db_path}: missing resource_history table")
        rows = conn.execute("SELECT record_json FROM resource_history ORDER BY id ASC").fetchall()
        if not rows and meta.get("legacy_history_imported") != "1":
            return _load_legacy_records(history_path(booley_dir))
        return [_decode_record_json(row[0], db_path) for row in rows]


def _job(record: dict[str, Any], position: int) -> object:
    """The Job a record belongs to; a record without one (older release) is its own."""
    return record.get("job", position)


def _age_rank(job: object) -> tuple[int, int, str]:
    """Order Jobs oldest first: records without a Job id by position, then Job ids by time."""
    return (0, job, "") if isinstance(job, int) else (1, 0, str(job))


def _optional_float(record: dict[str, Any], name: str) -> float | None:
    value = record.get(name)
    if value is None:
        return None
    return require_finite_number(value, field=f"record.{name}")


def _row_for_record(record: dict[str, Any]) -> tuple[Any, ...]:
    rec = require_dict(record, field="record")
    key = require_dict(rec.get("key"), field="record.key")
    target = require_str_value(key.get("target"), field="record.key.target", allow_empty=True)
    phase = require_str_value(key.get("phase"), field="record.key.phase")
    test_run = require_str_value(
        key.get("test_run"), field="record.key.test_run", allow_empty=True
    )
    flags = key.get("flags")
    if not is_str_list(flags):
        raise ValueError(f"record.key.flags must be a list of strings, got {flags!r}")
    flags_json = json.dumps(list(flags), separators=(",", ":"))
    raw_job = rec.get("job")
    job_id = None if raw_job is None else require_str_value(raw_job, field="record.job")
    finished_at = require_str_value(rec.get("finished_at"), field="record.finished_at")
    finished_epoch = parse_timestamp(finished_at).timestamp()
    raw_solo = rec.get("solo")
    solo = None if raw_solo is None else int(require_bool_value(raw_solo, field="record.solo"))
    return (
        target,
        phase,
        flags_json,
        test_run,
        job_id,
        finished_at,
        finished_epoch,
        _optional_float(rec, "peak_memory_mb"),
        _optional_float(rec, "peak_swap_mb"),
        _optional_float(rec, "container_peak_delta_mb"),
        _optional_float(rec, "wall_s"),
        solo,
        json.dumps(rec, separators=(",", ":")),
    )


def _import_legacy_if_needed(conn: Any, booley_dir: Path, meta: dict[str, str]) -> set[_GroupKey]:
    if meta.get("legacy_history_imported") == "1":
        return set()
    legacy = history_path(booley_dir)
    try:
        legacy_records = _load_legacy_records(legacy)
        rows = [_row_for_record(record) for record in legacy_records]
    except ValueError as exc:
        kept = keep_unreadable(legacy)
        logger.warning(
            "Kept the unreadable Job resource history as %s and started a new one: %s", kept, exc
        )
        rows = []
    if rows:
        conn.executemany(_INSERT_RECORD_SQL, rows)
    conn.execute(
        "INSERT OR REPLACE INTO store_meta (key, value) VALUES ('legacy_history_imported', '1')"
    )
    return {(row[0], row[1], row[2], row[3]) for row in rows}


def _expire_stale_keys(conn: Any, cutoff_epoch: float) -> None:
    expired = conn.execute(
        """
        SELECT target, phase, flags_json, test_run
        FROM resource_history
        GROUP BY target, phase, flags_json, test_run
        HAVING MAX(finished_epoch) < ?
        """,
        (cutoff_epoch,),
    ).fetchall()
    if expired:
        conn.executemany(
            """
            DELETE FROM resource_history
            WHERE target = ? AND phase = ? AND flags_json = ? AND test_run = ?
            """,
            expired,
        )


def _prune_group(conn: Any, group: _GroupKey) -> None:
    rows = conn.execute(
        """
        SELECT id, job_id FROM resource_history
        WHERE target = ? AND phase = ? AND flags_json = ? AND test_run = ?
        ORDER BY id ASC
        """,
        group,
    ).fetchall()
    distinct_jobs = sorted(
        {row_id if job_id is None else str(job_id) for row_id, job_id in rows}, key=_age_rank
    )
    if len(distinct_jobs) <= MAX_JOBS_PER_KEY:
        return
    keep = set(distinct_jobs[-MAX_JOBS_PER_KEY:])
    evict_ids = [
        (row_id,)
        for row_id, job_id in rows
        if (row_id if job_id is None else str(job_id)) not in keep
    ]
    conn.executemany("DELETE FROM resource_history WHERE id = ?", evict_ids)


def project_retained_records(
    existing: Sequence[dict[str, Any]],
    incoming: Sequence[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Project what ``append_records`` retains after appending *incoming* to *existing*, read-only."""
    combined = [*existing, *incoming]
    if not combined:
        return []
    cutoff = ((now or datetime.now(UTC)) - MAX_KEY_AGE).timestamp()
    by_key: dict[HistoryKey, list[tuple[int, dict[str, Any]]]] = {}
    for pos, record in enumerate(combined):
        by_key.setdefault(history_key(record), []).append((pos, record))
    touched = {history_key(record) for record in incoming}
    kept_positions: set[int] = set()
    for key, entries in by_key.items():
        epochs = [
            parse_timestamp(rec["finished_at"]).timestamp()
            for _, rec in entries
            if isinstance(rec.get("finished_at"), str)
        ]
        if epochs and max(epochs) < cutoff:
            continue
        retained = entries
        if key in touched:
            job_keys = [
                (pos, pos if rec.get("job") is None else str(rec["job"])) for pos, rec in entries
            ]
            distinct_jobs = sorted({job_key for _, job_key in job_keys}, key=_age_rank)
            if len(distinct_jobs) > MAX_JOBS_PER_KEY:
                keep_jobs = set(distinct_jobs[-MAX_JOBS_PER_KEY:])
                retained = [
                    (pos, rec)
                    for (pos, rec), (_, job_key) in zip(entries, job_keys, strict=True)
                    if job_key in keep_jobs
                ]
        kept_positions.update(pos for pos, _ in retained)
    return [record for pos, record in enumerate(combined) if pos in kept_positions]


def append_records(booley_dir: Path, records: list[dict[str, Any]]) -> None:
    """Validate and append *records* transactionally, applying retention and expiry."""
    new_rows = [_row_for_record(record) for record in records]
    create_common_folder(booley_dir)
    db_path = admission_db.admission_db_path(booley_dir)
    with admission_db.open_write(db_path) as conn:
        meta = admission_db.ensure_resource_history_schema(conn, db_path)
        touched = _import_legacy_if_needed(conn, booley_dir, meta)
        if new_rows:
            conn.executemany(_INSERT_RECORD_SQL, new_rows)
            touched.update((row[0], row[1], row[2], row[3]) for row in new_rows)
        _expire_stale_keys(conn, (datetime.now(UTC) - MAX_KEY_AGE).timestamp())
        for group in touched:
            _prune_group(conn, group)
        conn.execute(
            "UPDATE store_meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) "
            "WHERE key = 'history_revision'"
        )


def _spread(values: list[float | None]) -> dict[str, float | None] | None:
    """Min, median, max and max/median (how far the worst run strays) of measured values."""
    measured = [value for value in values if value is not None]
    if not measured:
        return None
    median = statistics.median(measured)
    top = max(measured)
    return {
        "min": min(measured),
        "median": median,
        "max": top,
        "ratio": top / median if median else None,
    }


def summarize(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Statistics per history key, sorted in key order."""
    groups: dict[HistoryKey, list[dict[str, Any]]] = {}
    jobs: dict[int, object] = {}
    for position, record in enumerate(records):
        groups.setdefault(history_key(record), []).append(record)
        jobs[id(record)] = _job(record, position)
    summaries = []
    for _, group in sorted(groups.items()):
        solo = [
            r
            for r in group
            if r["solo"] and None not in (r["container_peak_delta_mb"], r["peak_memory_mb"])
        ]
        summaries.append(
            {
                "key": group[0]["key"],
                "runs": len({jobs[id(r)] for r in group}),
                "peak_memory_mb": _spread([r["peak_memory_mb"] for r in group]),
                # Records written before swap was measured lack the field.
                "peak_swap_mb": _spread([r.get("peak_swap_mb") for r in group]),
                "wall_s": _spread([r["wall_s"] for r in group]),
                "solo_runs": len({jobs[id(r)] for r in solo}),
                # Paired per run: a max of each column could come from different runs.
                "solo_container_over_rss": _spread(
                    [
                        r["container_peak_delta_mb"] / r["peak_memory_mb"]
                        for r in solo
                        if r["peak_memory_mb"]
                    ]
                ),
            }
        )
    return summaries


def _line(summary: dict[str, Any]) -> str:
    key = summary["key"]
    runs = f"{summary['runs']} run{'' if summary['runs'] == 1 else 's'}"
    flags = f" [{','.join(key['flags'])}]" if key["flags"] else ""
    tests = f" tests={key['test_run']}" if key["test_run"] else ""
    head = f"{key['target'] or '(no Target)'} {key['phase']}{flags}{tests}: {runs}"
    parts = [head]
    for label, field, unit in (
        ("peak memory", "peak_memory_mb", "MiB"),
        ("peak swap", "peak_swap_mb", "MiB"),
        ("wall", "wall_s", ""),
    ):
        spread = summary[field]
        if field == "peak_swap_mb":
            # Swap is shown only for a key that swapped; a missing figure is not "unmeasured".
            if spread is None or spread["max"] <= 0:
                continue
        elif spread is None:
            parts.append(f"{label} unmeasured")
            continue
        shown = [
            f"{spread[n]:.0f} MiB" if unit else format_duration(spread[n])
            for n in ("min", "median", "max")
        ]
        ratio = "-" if spread["ratio"] is None else f"{spread['ratio']:.2f}"
        parts.append(f"{label} {' / '.join(shown)} (max/median {ratio})")
    if summary["solo_runs"]:
        ratio = summary["solo_container_over_rss"]
        shown = (
            "unmeasured"
            if ratio is None
            else " / ".join(f"{ratio[n]:.2f}" for n in ("min", "median", "max"))
        )
        parts.append(f"solo runs {summary['solo_runs']}: container peak / peak memory {shown}")
    return "; ".join(parts)


def render_report(summaries: list[dict[str, Any]]) -> str:
    """One line per history key: min / median / max, max/median and solo calibration."""
    if not summaries:
        return "No Job resource history yet: run a Booley Flow first."
    return "\n".join(
        [
            *(_line(summary) for summary in summaries),
            "Peak memory = process-tree RSS, plus the Job's own TMPDIR files when "
            "TMPDIR is on tmpfs; files a tool writes outside TMPDIR are not counted. "
            "Peak swap = the process tree's memory swapped out; estimates count it.",
        ]
    )
