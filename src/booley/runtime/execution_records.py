"""Durable protocol records for one supervised Sandbox Attachment execution."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.core import booley_dir_parts
from booley.core.atomic_files import STAGED_SUFFIX, atomic_write_json
from booley.core.booley_dir import BooleyPaths, common_path
from booley.core.directories import make_directories
from booley.core.file_lock import release_file_lock, wait_for_file_lock
from booley.core.sharing_retry import (
    is_transient_read_error,
    read_file_bytes,
    replace_file,
    unlink_file,
)
from booley.core.timefmt import utc_now_rfc3339
from booley.runtime import admission_db
from booley.runtime.pid import RUNNING, ProcessIdentity, ProcessObservation, observe_process
from booley.runtime.process_tree import has_ancestor

PROTOCOL_VERSION = 1
RUNTIME_EXECUTION_ENV = "BOOLEY_RUNTIME_EXECUTION_ID"
RELEASE_TOKEN_ENV = "BOOLEY_RELEASE_TOKEN"
EXECUTION_RETENTION_SECONDS = 7 * 24 * 60 * 60
# Well above the sequential host loop's combined heartbeat-write and record-read
# sharing-retry budgets (~2.26 s) plus concurrent supervisor reads, while staying
# strictly below the host attachment recovery ceiling (12.0 s).
ATTACHMENT_TIMEOUT_SECONDS = 10.0
logger = logging.getLogger(__name__)
_EXECUTION_ID_RE = re.compile(r"[0-9a-f]{32}")
_PROTOCOL_FILENAMES = {
    "record.json",
    "cancel.json",
    "force-cancel",
    "attachment-heartbeat",
    "context.json",
    "record.lock",
    "release-tokens",
}
_RECORD_LOCK_TIMEOUT_SECONDS = 30.0
_TERMINAL_FIELDS = {
    "schema_version",
    "state",
    "runtime_identity",
    "supervisor",
    "leader",
    "exit_code",
    "tree_terminal",
    "terminal_cause",
    "updated_at",
}


class ExecutionId(str):
    """Validated opaque identity shared by one Sandbox Attachment execution."""

    def __new__(cls, value: object) -> ExecutionId:
        if not isinstance(value, str) or _EXECUTION_ID_RE.fullmatch(value) is None:
            raise ValueError("execution_id must be 32 lowercase hexadecimal characters")
        return str.__new__(cls, value)


@dataclass(frozen=True)
class ExecutionPaths:
    """Files shared by the host attachment and in-Sandbox supervisor."""

    root: Path
    record: Path
    lock: Path
    cancel: Path
    force: Path
    heartbeat: Path
    context: Path
    release_tokens: Path


def execution_paths(
    execution_id: str | ExecutionId, *, booley_dir: Path | None = None
) -> ExecutionPaths:
    """Resolve protocol paths for one validated opaque execution ID."""
    validated_id = ExecutionId(execution_id)
    executions = (
        common_path(booley_dir, booley_dir_parts.EXECUTIONS)
        if booley_dir is not None
        else BooleyPaths.from_ambient().common_path(booley_dir_parts.EXECUTIONS)
    )
    root = executions / validated_id
    return ExecutionPaths(
        root=root,
        record=root / "record.json",
        lock=root / "record.lock",
        cancel=root / "cancel.json",
        force=root / "force-cancel",
        heartbeat=root / "attachment-heartbeat",
        context=root / "context.json",
        release_tokens=root / "release-tokens",
    )


def update_execution_record(
    paths: ExecutionPaths, change: Callable[[dict[str, Any] | None], dict[str, Any] | None]
) -> None:
    """Read, change and replace one execution record under its cross-process lock.

    *change* receives the current record (``None`` when absent or unreadable)
    and returns the record to write, or ``None`` to write nothing. An execution
    directory that no longer exists is never recreated: *change* sees ``None``
    and its result is dropped. *change* runs under the lock, so it must not
    block.
    """
    if not paths.root.is_dir():
        change(None)
        return
    with paths.lock.open("a+", encoding="utf-8") as handle:
        wait_for_file_lock(handle, timeout_s=_RECORD_LOCK_TIMEOUT_SECONDS)
        try:
            updated = change(read_json(paths.record))
            if updated is not None:
                atomic_write_json(paths.record, updated)
        finally:
            release_file_lock(handle)


def _read_protocol_bytes(path: Path) -> bytes | None:
    """Read a protocol file through the sharing-retrying reader.

    Missing or otherwise unreadable input is ``None`` (indeterminate). A Windows
    sharing error that outlasts the retry budget raises ``PermissionError``
    instead, so it is never mistaken for an absent file.
    """
    try:
        return read_file_bytes(path)
    except OSError as exc:
        if is_transient_read_error(exc):
            raise
        return None


def read_json(path: Path) -> dict[str, Any] | None:
    """Read one protocol object; corrupt or missing input is indeterminate.

    A sharing error that outlasts the retry budget raises ``PermissionError``.
    """
    raw = _read_protocol_bytes(path)
    if raw is None:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def verify_inherited_execution_id(
    raw_execution_id: object,
    *,
    booley_dir: Path,
    owner_pid: int,
    observe_identity: Callable[[ProcessIdentity], ProcessObservation] = observe_process,
    ancestor_check: Callable[[int, int], bool] = has_ancestor,
) -> ExecutionId | None:
    """Validate a Project-local inherited execution owner, failing closed."""
    try:
        execution_id = ExecutionId(raw_execution_id)
    except ValueError:
        return None
    record = read_json(execution_paths(execution_id, booley_dir=booley_dir).record)
    if record is None or set(record) != _TERMINAL_FIELDS:
        return None
    if (
        record.get("schema_version") != PROTOCOL_VERSION
        or record.get("state") not in {"starting", "running", "cancelling"}
        or record.get("tree_terminal") is not False
        or record.get("exit_code") is not None
        or record.get("terminal_cause") is not None
        or not isinstance(record.get("updated_at"), str)
        or not record["updated_at"]
    ):
        return None
    supervisor = ProcessIdentity.from_payload(record.get("supervisor"))
    leader = record.get("leader")
    if (
        supervisor is None
        or record.get("runtime_identity") != supervisor.identity_scope
        or (leader is not None and ProcessIdentity.from_payload(leader) is None)
        or observe_identity(supervisor).state is not RUNNING
    ):
        return None
    if owner_pid != supervisor.pid and not ancestor_check(owner_pid, supervisor.pid):
        return None
    return execution_id


_CONTEXT_SCHEMA = "booley.supervised-child-context/v2"
_CONTEXT_FIELDS = frozenset(
    {
        "$schema",
        "child_execution_id",
        "parent_execution_id",
        "simulation_record_id",
        "manifest_sha256",
        "work_item_id",
        "attempt_id",
        "attempt_ordinal",
    }
)
# What Booley 0.4.0 wrote (checked against the v0.4.0 tag): the same fields, with ``campaign_id`` for the identity.
_OLDER_CONTEXT_SCHEMA = "booley.supervised-child-context/v1"
_OLDER_CONTEXT_FIELDS = (_CONTEXT_FIELDS - {"simulation_record_id"}) | {"campaign_id"}


def child_context_matches(paths: ExecutionPaths, execution_id: ExecutionId) -> bool:
    """Authenticate an optional immutable Simulation Record child context sidecar.

    A missing sidecar is an ordinary execution; a present one must carry exactly the
    record child fields and name this execution. A leftover Project-local child
    registry from Booley 0.3.0 is ignored.
    """
    if not paths.context.exists():
        return True
    payload = read_json(paths.context)
    return bool(
        payload is not None
        and set(payload) == _CONTEXT_FIELDS
        and payload.get("$schema") == _CONTEXT_SCHEMA
        and payload.get("child_execution_id") == execution_id
    )


def is_older_child_context(paths: ExecutionPaths, execution_id: ExecutionId) -> bool:
    """Whether the sidecar is exactly the one Booley 0.4.0 wrote for this execution.

    Only recovery uses it, to release what a killed Booley 0.4.0 left behind; starting
    or supervising a child never accepts it.
    """
    payload = read_json(paths.context) if paths.context.exists() else None
    return bool(
        payload is not None
        and set(payload) == _OLDER_CONTEXT_FIELDS
        and payload.get("$schema") == _OLDER_CONTEXT_SCHEMA
        and payload.get("child_execution_id") == execution_id
    )


def record_release_token(paths: ExecutionPaths, token: str) -> None:
    """Durably append *token*, which releases the processes carrying it from cleanup.

    One ``O_APPEND`` write per token keeps concurrent spawners from interleaving.
    The leading newline ends any torn line an earlier failed append left. The
    execution directory is never created; a missing or unwritable one, or a
    short write, raises ``OSError``.
    """
    line = f"\n{token}\n".encode("ascii")
    descriptor = os.open(paths.release_tokens, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        if os.write(descriptor, line) != len(line):
            raise OSError(f"short write to {paths.release_tokens.name}")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def read_release_tokens(paths: ExecutionPaths) -> frozenset[str]:
    """Return the recorded release tokens; blank, torn, and malformed lines release nothing."""
    raw = _read_protocol_bytes(paths.release_tokens)
    if raw is None:
        return frozenset()
    lines = raw.decode("ascii", errors="replace").splitlines()
    return frozenset(line for line in lines if _EXECUTION_ID_RE.fullmatch(line))


def write_attachment_heartbeat(paths: ExecutionPaths, *, generation: int) -> None:
    """Publish a monotonically changing attachment generation."""
    make_directories(paths.root)
    tmp = paths.heartbeat.with_name(f".{paths.heartbeat.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(f"{generation}\n", encoding="ascii")
        replace_file(tmp, paths.heartbeat)
    except PermissionError as exc:
        logger.warning(
            "Cannot publish attachment heartbeat %s (generation %d): %s",
            paths.heartbeat,
            generation,
            exc,
        )
        with suppress(OSError):
            tmp.unlink()


def read_attachment_heartbeat(paths: ExecutionPaths) -> int | None:
    """Read the current attachment generation without comparing host clocks.

    A sharing error (including Linux host-remapped bind-mount ``EACCES``) that
    outlasts the retry budget raises ``PermissionError``.
    """
    try:
        raw = read_file_bytes(paths.heartbeat)
    except OSError as exc:
        if is_transient_read_error(exc, paths.heartbeat):
            raise
        return None
    try:
        generation = int(raw.decode("ascii").strip())
    except ValueError:
        return None
    return generation if generation >= 0 else None


def request_cancellation(
    paths: ExecutionPaths, *, force: bool = False, signum: int = 2, reason: str = "cancelled"
) -> None:
    """Durably and idempotently request cancellation of one execution."""
    if force:
        make_directories(paths.root)
        paths.force.touch(exist_ok=True)
    try:
        current = read_json(paths.cancel)
    except OSError:
        # A sharing error that outlasted the read retries: the request is
        # idempotent, so write it again rather than abort a cancellation loop.
        current = None
    force = force or paths.force.exists()
    if current is not None and (not force or current.get("force") is True):
        return
    atomic_write_json(
        paths.cancel,
        {"force": force, "reason": reason, "signum": signum, "requested_at": utc_now_rfc3339()},
    )


def force_cancellation_requested(paths: ExecutionPaths) -> bool:
    """Return whether any writer durably escalated this cancellation."""
    return paths.force.exists()


def _referenced_execution_ids(booley_dir: Path) -> set[str] | None:
    """Execution IDs pinned by live claims, or ``None`` when the admission DB is unreadable."""
    db_path = admission_db.admission_db_path(booley_dir)
    try:
        if db_path.is_symlink():
            return None
        if not db_path.exists():
            return set()
        with admission_db.open_read(db_path) as conn:
            meta = admission_db.read_store_meta(conn, db_path)
            if meta is None or "claims" not in admission_db.list_user_tables(conn):
                return set()
            rows = conn.execute(
                "SELECT DISTINCT execution_id FROM claims WHERE execution_id IS NOT NULL"
            ).fetchall()
    except (OSError, ValueError):
        return None
    references: set[str] = set()
    for (raw_id,) in rows:
        try:
            references.add(ExecutionId(raw_id))
        except ValueError:
            continue
    return references


def _is_complete_terminal_record(record: Path) -> bool:
    """True for a readable, tree-terminal record; one we cannot read is never collectable."""
    try:
        payload = read_json(record)
    except OSError:
        return False
    return (
        payload is not None
        and payload.get("state") == "terminal"
        and payload.get("tree_terminal") is True
    )


def _remove_terminal_record(root: Path, *, cutoff: float) -> bool:
    record = root / "record.json"
    if not _is_complete_terminal_record(record):
        return False
    try:
        entries = list(root.iterdir())
        if record.stat().st_mtime >= cutoff:
            return False
    except OSError:
        return False
    if any(
        (entry.name not in _PROTOCOL_FILENAMES and not entry.name.endswith(STAGED_SUFFIX))
        or not entry.is_file()
        for entry in entries
    ):
        return False
    try:
        for entry in entries:
            unlink_file(entry)
        root.rmdir()
    except OSError:
        return False
    return True


def gc_terminal_executions(
    booley_dir: Path,
    *,
    now: float | None = None,
    retention_seconds: float = EXECUTION_RETENTION_SECONDS,
) -> list[str]:
    """Remove old complete records not pinned by any current Job lease."""
    executions = booley_dir_parts.EXECUTIONS.under(booley_dir)
    if not executions.is_dir():
        return []
    referenced = _referenced_execution_ids(booley_dir)
    if referenced is None:
        return []  # a pin may hide in the unreadable entry: remove nothing this pass
    cutoff = (time.time() if now is None else now) - retention_seconds
    removed: list[str] = []
    for root in executions.iterdir():
        try:
            execution_id = ExecutionId(root.name)
        except ValueError:
            continue
        if execution_id in referenced:
            continue
        if root.is_dir() and _remove_terminal_record(root, cutoff=cutoff):
            removed.append(execution_id)
    return sorted(removed)
