"""QA helper: show or rewrite Job Resource History records by hand.

The scheduler mission forces queueing and expiry by editing the Resource
History: the `resource_history` table in the admission database
(`.booley/common/runtime/jobs/slots/admission.db`). This script does the edit
the same way every run, keeps a backup, and restores it. Run it only while no
Job is running: `restore` replaces every row, so a Job recorded between `set`
and `restore` is lost.

    python3 -I history_edit.py show    <admission.db>
    python3 -I history_edit.py set     <admission.db> --phase P [--target T]
                                       [--memory-mb N] [--finished-at RFC3339]
    python3 -I history_edit.py restore <admission.db>

`set` changes every row whose key matches the phase (and the Target, when
given). `--memory-mb N` sets the peak admission sizes from: the resident peak
becomes N, a recorded with-swap peak becomes N and a recorded swap peak 0.
`--finished-at` is stored in Booley's UTC `...Z` form and also moves the time
expiry reads. The first `set` saves `<admission.db>.qa-bak` with SQLite's
backup API; `restore` puts its rows back and deletes it. Each `set` and `restore` bumps `history_revision`, so admission
rereads the history. Fields the script does not know stay as they are.
"""

import argparse
import json
import math
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

BUSY_TIMEOUT_S = 10.0
BUMP_REVISION_SQL = (
    "UPDATE store_meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) "
    "WHERE key = 'history_revision'"
)


def _epoch(finished_at: str) -> float:
    """Seconds since the epoch, as Booley computes `finished_epoch` (naive times are UTC)."""
    parsed = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()


def _timestamp(value: str) -> str:
    """The time in the UTC `...Z` form Booley stores (`MACHINE_TIMESTAMP_FORMAT`)."""
    try:
        epoch = _epoch(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an RFC 3339 time: {value!r}") from None
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _megabytes(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError(f"not a finite size in MiB: {value!r}")
    return number


def _uri(db: Path, mode: str) -> str:
    return f"{db.resolve().as_uri()}?mode={mode}"


def _connect(db: Path, *, read_only: bool = False) -> sqlite3.Connection:
    """Open an existing database; a wrong path fails instead of creating one."""
    uri = _uri(db, "ro" if read_only else "rw")
    return sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_S, isolation_level=None)


@contextmanager
def _write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """One `BEGIN IMMEDIATE` transaction, as Booley's writers take; rolled back on error."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _backup_path(db: Path) -> Path:
    return db.with_name(db.name + ".qa-bak")


def _save_backup(db: Path, backup: Path) -> None:
    """Copy the whole database, WAL included, into one self-contained file."""
    partial = backup.with_name(backup.name + ".partial")
    try:
        with (
            closing(_connect(db, read_only=True)) as source,
            closing(sqlite3.connect(partial, isolation_level=None)) as copy,
        ):
            source.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
        partial.replace(backup)
    finally:
        partial.unlink(missing_ok=True)


def _show(db: Path) -> int:
    with closing(_connect(db, read_only=True)) as conn:
        rows = conn.execute(
            "SELECT target, phase, flags_json, test_run, record_json "
            "FROM resource_history ORDER BY id"
        ).fetchall()
    for target, phase, flags_json, test_run, record_json in rows:
        record = json.loads(record_json)
        print(
            f"{target}\t{phase}\tflags={','.join(json.loads(flags_json))}\ttests={test_run}\t"
            f"mem={record.get('peak_memory_mb')} MiB\t{record.get('outcome')}\t"
            f"{record.get('finished_at')}"
        )
    return 0


def _edit(record: dict, args: argparse.Namespace) -> None:
    if args.memory_mb is not None:
        record["peak_memory_mb"] = args.memory_mb
        # Admission sizes from the with-swap peak when a record has one.
        if record.get("peak_memory_with_swap_mb") is not None:
            record["peak_memory_with_swap_mb"] = args.memory_mb
        if record.get("peak_swap_mb") is not None:
            record["peak_swap_mb"] = 0.0
    if args.finished_at is not None:
        record["finished_at"] = args.finished_at


def _set(db: Path, args: argparse.Namespace) -> int:
    backup = _backup_path(db)
    if not backup.exists():
        _save_backup(db, backup)
    query = "SELECT id, record_json FROM resource_history WHERE phase = ?"
    params: tuple[str, ...] = (args.phase,)
    if args.target is not None:
        query += " AND target = ?"
        params += (args.target,)
    with closing(_connect(db)) as conn, _write_transaction(conn):
        rows = conn.execute(query + " ORDER BY id", params).fetchall()
        for row_id, record_json in rows:
            record = json.loads(record_json)
            _edit(record, args)
            conn.execute(
                "UPDATE resource_history SET peak_memory_mb = ?, peak_swap_mb = ?, "
                "finished_at = ?, finished_epoch = ?, record_json = ? WHERE id = ?",
                (
                    record.get("peak_memory_mb"),
                    record.get("peak_swap_mb"),
                    record["finished_at"],
                    _epoch(record["finished_at"]),
                    json.dumps(record, separators=(",", ":")),
                    row_id,
                ),
            )
        if rows:
            conn.execute(BUMP_REVISION_SQL)
    if not rows:
        print(f"no record matches phase={args.phase} target={args.target}", file=sys.stderr)
        return 1
    print(f"changed {len(rows)} record(s); backup at {backup}")
    return 0


def _restore(db: Path) -> int:
    backup = _backup_path(db)
    if not backup.exists():
        print(f"no backup at {backup}", file=sys.stderr)
        return 1
    with closing(_connect(db)) as conn:
        conn.execute("ATTACH DATABASE ? AS bak", (_uri(backup, "ro"),))
        with _write_transaction(conn):
            # Only the Resource History comes back: claims and other metadata stay live.
            conn.execute("DELETE FROM main.resource_history")
            conn.execute("INSERT INTO main.resource_history SELECT * FROM bak.resource_history")
            conn.execute(BUMP_REVISION_SQL)
        conn.execute("DETACH DATABASE bak")
    backup.unlink()
    print(f"restored the Resource History in {db}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("show", "restore"):
        sub.add_parser(name).add_argument("db", type=Path)
    edit = sub.add_parser("set")
    edit.add_argument("db", type=Path)
    edit.add_argument("--phase", required=True)
    edit.add_argument("--target")
    edit.add_argument("--memory-mb", type=_megabytes)
    edit.add_argument("--finished-at", type=_timestamp)
    args = parser.parse_args()
    commands = {"show": _show, "restore": _restore}
    try:
        if args.command == "set":
            return _set(args.db, args)
        return commands[args.command](args.db)
    except (sqlite3.Error, ValueError) as exc:
        print(f"history_edit: {args.db}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
