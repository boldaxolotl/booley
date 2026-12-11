"""Shared SQLite WAL database boundary for runtime admission and resource history.

All ``sqlite3`` usage in Booley lives in this module so every connection uses
WAL mode, bounded busy timeouts, ``BEGIN IMMEDIATE`` write transactions,
deterministic ``try/finally`` closure, and ``OSError``/``ValueError`` error
translation.
"""

from __future__ import annotations

import contextlib
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path

from booley.core import booley_dir_parts
from booley.core.booley_dir import common_path
from booley.core.directories import make_directories

DB_FILENAME = "admission.db"
SCHEMA_VERSION = 1
BUSY_TIMEOUT_MS = 10_000

_SQLITE_BUSY = 5
_SQLITE_LOCKED = 6
_VALUE_ERROR_CODES = frozenset({1, 11, 17, 18, 19, 20, 24, 25, 26})

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS store_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS resource_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target TEXT NOT NULL,
        phase TEXT NOT NULL,
        flags_json TEXT NOT NULL,
        test_run TEXT NOT NULL,
        job_id TEXT,
        finished_at TEXT NOT NULL,
        finished_epoch REAL NOT NULL,
        peak_memory_mb REAL,
        peak_swap_mb REAL,
        container_peak_delta_mb REAL,
        wall_s REAL,
        solo INTEGER,
        record_json TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_resource_history_group
    ON resource_history (target, phase, flags_json, test_run, id)
    """,
)


_CLAIMS_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS store_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS claims (
        lease_id TEXT PRIMARY KEY,
        job_class TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('waiting', 'holding')),
        priority INTEGER NOT NULL,
        seq INTEGER NOT NULL,
        pid INTEGER NOT NULL,
        entry_n INTEGER NOT NULL CHECK (entry_n >= 0),
        role TEXT NOT NULL,
        argv_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        promoted_at TEXT,
        timeout_s REAL,
        schema_version INTEGER NOT NULL,
        execution_id TEXT,
        owner_kind TEXT NOT NULL CHECK (owner_kind IN ('process', 'execution')),
        lease_state TEXT NOT NULL CHECK (lease_state IN ('active', 'cancelling')),
        lease_generation INTEGER NOT NULL CHECK (lease_generation >= 0),
        owner_pid INTEGER,
        owner_identity_kind TEXT,
        owner_identity_scope TEXT,
        owner_start_token TEXT,
        budget_mb REAL NOT NULL CHECK (budget_mb >= 0),
        reservation_mb REAL,
        run_alone INTEGER NOT NULL CHECK (run_alone IN (0, 1)),
        seats_json TEXT NOT NULL,
        unmeasured TEXT,
        queue_reason TEXT,
        job_json TEXT,
        admitted INTEGER,
        admitted_reserving INTEGER CHECK (admitted_reserving IN (0, 1)),
        CHECK (
            (run_alone = 1 AND reservation_mb IS NULL)
            OR (
                run_alone = 0
                AND reservation_mb IS NOT NULL
                AND reservation_mb >= 0
                AND reservation_mb <= budget_mb
            )
        ),
        CHECK (
            (
                owner_pid IS NULL
                AND owner_identity_kind IS NULL
                AND owner_identity_scope IS NULL
                AND owner_start_token IS NULL
            )
            OR (
                owner_pid IS NOT NULL
                AND owner_identity_kind IS NOT NULL
                AND owner_identity_scope IS NOT NULL
                AND owner_start_token IS NOT NULL
            )
        )
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_claims_class_order
    ON claims (job_class, state, priority, seq, pid, entry_n, lease_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_claims_execution_id
    ON claims (execution_id) WHERE execution_id IS NOT NULL
    """,
)


def slots_db_path(slots_root: Path) -> Path:
    """Path to the shared SQLite WAL database under *slots_root*."""
    return slots_root / DB_FILENAME


def admission_db_path(booley_dir: Path) -> Path:
    """Path to the shared SQLite WAL database under *booley_dir*."""
    return slots_db_path(common_path(booley_dir, booley_dir_parts.JOB_SLOTS) / "slots")


def _primary_error_code(exc: sqlite3.Error) -> int | None:
    code = getattr(exc, "sqlite_errorcode", None)
    return code & 0xFF if isinstance(code, int) else None


def translate_sqlite_error(exc: sqlite3.Error, path: Path) -> OSError | ValueError:
    """Translate *exc* at the storage boundary to ``ValueError`` or ``OSError``."""
    primary = _primary_error_code(exc)
    if (
        isinstance(exc, (sqlite3.IntegrityError, sqlite3.DataError))
        or primary in _VALUE_ERROR_CODES
    ):
        return ValueError(f"{path}: {exc}")
    return OSError(f"{path}: {exc}")


def list_user_tables(conn: sqlite3.Connection) -> set[str]:
    """Return non-internal table names in *conn*."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def read_store_meta(conn: sqlite3.Connection, db_path: Path) -> dict[str, str] | None:
    """Read and validate ``store_meta``; ``None`` for a valid empty 0-table DB."""
    tables = list_user_tables(conn)
    if "store_meta" not in tables:
        if not tables:
            return None
        raise ValueError(f"{db_path}: foreign SQLite database (missing store_meta)")
    rows = conn.execute("SELECT key, value FROM store_meta").fetchall()
    meta: dict[str, str] = {str(row[0]): str(row[1]) for row in rows}
    version = meta.get("schema_version")
    if version != str(SCHEMA_VERSION):
        raise ValueError(f"{db_path}: unsupported admission database schema version {version!r}")
    return meta


def _validate_before_wal_switch(conn: sqlite3.Connection, db_path: Path) -> None:
    """Refuse foreign or incompatible SQLite files before altering journal mode."""
    read_store_meta(conn, db_path)


def _enable_wal_mode(conn: sqlite3.Connection, db_path: Path, busy_timeout_ms: int) -> None:
    deadline = time.monotonic() + busy_timeout_ms / 1000.0
    while True:
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            current = str(row[0]).lower() if row is not None else ""
            if current == "wal":
                return
            _validate_before_wal_switch(conn, db_path)
            updated = conn.execute("PRAGMA journal_mode = WAL").fetchone()
            mode = str(updated[0]).lower() if updated is not None else ""
            if mode != "wal":
                raise OSError(f"{db_path}: failed to enable WAL mode (got {mode!r})")
            return
        except sqlite3.OperationalError as exc:
            if _primary_error_code(exc) in (_SQLITE_BUSY, _SQLITE_LOCKED) and (
                time.monotonic() < deadline
            ):
                time.sleep(0.01)
                continue
            raise


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")


@contextlib.contextmanager
def open_read(
    db_path: Path, *, busy_timeout_ms: int = BUSY_TIMEOUT_MS
) -> Iterator[sqlite3.Connection]:
    """Open *db_path* read-only inside a read transaction and close deterministically."""
    if db_path.is_symlink():
        raise OSError(f"{db_path}: refusing symlinked admission database")
    uri = f"{db_path.absolute().as_uri()}?mode=ro"
    try:
        conn = sqlite3.connect(
            uri, uri=True, isolation_level=None, timeout=busy_timeout_ms / 1000.0
        )
    except sqlite3.Error as exc:
        raise translate_sqlite_error(exc, db_path) from exc
    try:
        conn.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            _rollback_quietly(conn)
    except sqlite3.Error as exc:
        raise translate_sqlite_error(exc, db_path) from exc
    finally:
        conn.close()


@contextlib.contextmanager
def open_write(
    db_path: Path, *, busy_timeout_ms: int = BUSY_TIMEOUT_MS
) -> Iterator[sqlite3.Connection]:
    """Open *db_path* in WAL mode with ``BEGIN IMMEDIATE`` and close deterministically."""
    make_directories(db_path.parent)
    if db_path.is_symlink():
        raise OSError(f"{db_path}: refusing symlinked admission database")
    if db_path.exists() and not db_path.is_file():
        raise OSError(f"{db_path}: admission database path is not a regular file")
    try:
        conn = sqlite3.connect(
            str(db_path), isolation_level=None, timeout=busy_timeout_ms / 1000.0
        )
    except sqlite3.Error as exc:
        raise translate_sqlite_error(exc, db_path) from exc
    try:
        conn.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
        _enable_wal_mode(conn, db_path, busy_timeout_ms)
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            _rollback_quietly(conn)
            raise
        if conn.in_transaction:
            conn.execute("COMMIT")
    except sqlite3.Error as exc:
        raise translate_sqlite_error(exc, db_path) from exc
    finally:
        conn.close()


def ensure_resource_history_schema(conn: sqlite3.Connection, db_path: Path) -> dict[str, str]:
    """Validate existing metadata and ensure ``store_meta`` and ``resource_history`` exist."""
    read_store_meta(conn, db_path)
    for statement in _SCHEMA_STATEMENTS:
        conn.execute(statement)
    conn.execute(
        "INSERT OR IGNORE INTO store_meta (key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.execute("INSERT OR IGNORE INTO store_meta (key, value) VALUES ('history_revision', '0')")
    meta = read_store_meta(conn, db_path)
    assert meta is not None
    return meta


def ensure_claims_schema(conn: sqlite3.Connection, db_path: Path) -> dict[str, str]:
    """Validate existing metadata and ensure ``store_meta`` and ``claims`` exist."""
    read_store_meta(conn, db_path)
    for statement in _CLAIMS_SCHEMA_STATEMENTS:
        conn.execute(statement)
    conn.execute(
        "INSERT OR IGNORE INTO store_meta (key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    meta = read_store_meta(conn, db_path)
    assert meta is not None
    return meta


def probe_writable(db_path: Path) -> None:
    """Verify WAL write transactions commit cleanly without leaving probe rows behind."""
    with open_write(db_path) as conn:
        ensure_claims_schema(conn, db_path)
        conn.execute("INSERT OR REPLACE INTO store_meta (key, value) VALUES ('doctor_probe', '1')")
        conn.execute("DELETE FROM store_meta WHERE key = 'doctor_probe'")
