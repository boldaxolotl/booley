"""Durable endpoint records for detached polling and bounded activity status.

A long-running MCP tool call (``simulate``, ``fpga_impl``, ``asic_synthesize``)
can outlive the MCP *client's* ~60-90s call cap while the *server's* budget runs
into the minutes.  Rather than hold the MCP call open for the whole run — which
makes the client give up, orphans a live subprocess, and BLOCKs the next call —
the server spawns the endpoint subprocess as a background job, records it here, and
hands the caller a ``run_id`` to poll (see ``mcp_server._JobManager`` and the
``booley_poll`` synthetic MCP tool).

These records are the *durable* half of that contract.  The in-memory asyncio
task registry gives a clean same-session result, but it dies with the server;
the on-disk record lets a *fresh* server (after an idle-exit or restart)
re-derive a job's status by ``run_id`` — so the agent's poll always gets a
definite answer instead of losing the in-flight wait with its shell.

Pure + stdlib-only: no asyncio, no MCP types.  PID liveness (and the /proc argv
lookup) are injected so the status derivation stays unit-testable.  The
concurrency guarantee (memory admission) is NOT this module's job —
it lives in ``mcp_server._JobManager``'s single-flight admission, with the
detached child's own run-lock as belt-and-braces where that lock is active.
Async here means "don't block the MCP call", never "run endpoints concurrently".
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import os
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from time import time as wall_clock
from typing import Any

from booley.core.atomic_files import atomic_replace_bytes
from booley.core.boundary import (
    BoundaryError,
    require_dict,
    require_int,
    require_list,
    require_str,
)
from booley.core.exit_codes import EXIT_CANCELLED
from booley.core.sharing_retry import read_file_bytes, replace_file, unlink_file
from booley.core.timefmt import parse_timestamp
from booley.runtime.display_identity import DisplayScope

logger = logging.getLogger(__name__)

# Job lifecycle states. "running" is the only non-terminal one.
STATUS_RUNNING = "running"
STATUS_DONE = "done"  # subprocess exited 0
STATUS_FAILED = "failed"  # non-zero exit, timeout kill, or crash-without-record
STATUS_CANCELLED = "cancelled"  # explicitly withdrawn by booley_cancel

# Grace period past a job's watchdog budget before a still-"running" record is
# declared dead. The _run_subprocess watchdog SIGKILLs a runaway at timeout_s
# and the terminal record lands moments later, so a record still non-terminal
# well past its budget means the server died (no watchdog survives it) or the
# PID was recycled — either way nothing will ever finish this job.
DEADLINE_SLACK_SECONDS = 120.0

# A freshly submitted record is written just before its child PID is known.
# Treat that short pid-less interval as active so a finalization fence cannot
# slip between record creation and process spawn.
SPAWN_GRACE_SECONDS = 30.0

# Durable timestamps cross process boundaries and can differ slightly when a
# host clock steps.  Larger future offsets are not safe for lifecycle fencing:
# a PID-less Job would otherwise remain in its spawn grace indefinitely.
MAX_CLOCK_SKEW_SECONDS = 5.0


class JobRecordError(RuntimeError):
    """One or more durable Job records cannot safely participate in fencing."""


@dataclass
class JobRecord:
    """On-disk record of one detached endpoint run.

    ``pid`` is the child subprocess PID, so it is authoritative for liveness and lets a
    restarted server tell "still running" from "crashed" without the in-memory
    task.  It is ``None`` only in the sliver between record creation and process
    spawn (the record is written twice: once at submit, once the PID is known).
    """

    run_id: str
    endpoint: str
    started_at: str
    timeout_s: int
    argv: list[str] = field(default_factory=list)
    pid: int | None = None
    status: str = STATUS_RUNNING
    exit_code: int | None = None
    # Presentation scope of the submitting MCP server. Nested Specialist jobs
    # are real Jobs but must not replace the Developer Agent's heartbeat text.
    display_scope: DisplayScope = DisplayScope.DEVELOPER
    # When the child was first observed actually RUNNING (holding its slot),
    # stamped by the supervising server. ``started_at`` is submit time; with
    # queued admission the two can differ by the whole queue wait,
    # and every deadline must anchor here when available. None while queued,
    # or forever if the server died before the job left the queue.
    run_started_at: str | None = None
    schema: int = 2
    work_dir: str | None = None
    process_identity: dict[str, Any] | None = None
    ended_at: str | None = None
    # The agent that started the Job (see ``booley.mcp.job_ownership``) and when
    # that owner first read the final result; None for records that predate them.
    owner: str | None = None
    read_at: str | None = None
    # The agent client that started the Job and its thread (Claude: the T3 Code thread);
    # None for records that predate them or a caller without a thread.
    client: str | None = None
    thread: str | None = None
    # Directory holding this Job's ``flow-reports/`` and ``mcp-tool-reports/`` when it is
    # not the records root's parent (a Standalone Job's records live elsewhere).
    report_root: str | None = None
    # Flows finished and total of a Job that runs child Flows: ``{"finished": n, "total": m}``.
    progress: dict[str, int] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> JobRecord:
        # Tolerate unknown keys from a future writer — read only what we model.
        try:
            d = require_dict(d, field="Job record")
            _validate_envelope(d)
        except BoundaryError as exc:
            raise JobRecordError(f"malformed Job record: {exc}") from exc
        known: dict[str, Any] = {f: d.get(f) for f in cls.__dataclass_fields__}
        if known.get("display_scope") is not None:
            known["display_scope"] = DisplayScope.parse(known["display_scope"])
        return cls(**{k: v for k, v in known.items() if v is not None})


def _validate_envelope(data: dict[str, Any]) -> None:
    """Validate the routing fields of a Job record envelope."""
    schema = data.get("schema", 1)
    if require_int(schema, field="Job schema") <= 0:
        raise BoundaryError("Job schema must be positive")
    for key in ("work_dir", "report_root", "client", "thread"):
        if data.get(key) is not None:
            require_str(data, key)


# Precedes the JSON input in a built-in MCP call's command.
MCP_INPUT_OPTION = "--mcp-input"


def call_input(argv: list[str]) -> dict[str, Any]:
    """The input a built-in MCP call's *argv* carries; empty for any other argv.

    For display only: an unreadable input reads as empty.
    """
    for option, value in itertools.pairwise(argv):
        if option == MCP_INPUT_OPTION:
            try:
                return require_dict(json.loads(value), field=MCP_INPUT_OPTION)
            except ValueError:
                return {}
    return {}


def target_arg(argv: list[str]) -> str | None:
    """Read the producer's Target once, without inventing one for legacy records."""
    for index, word in enumerate(argv):
        if word == "--target":
            return argv[index + 1] if index + 1 < len(argv) else None
        if word.startswith("--target="):
            return word.removeprefix("--target=")
    target = call_input(argv).get("target")
    return target if isinstance(target, str) else None


def terminal_status(exit_code: int, timed_out: bool) -> str:
    """Map a finished subprocess outcome to a terminal job status."""
    if timed_out:
        return STATUS_FAILED
    if exit_code == 0:
        return STATUS_DONE
    if exit_code == EXIT_CANCELLED:
        return STATUS_CANCELLED
    return STATUS_FAILED


def make_run_id(endpoint: str, started_compact: str, counter: int) -> str:
    """Build a run-id with a cross-server random suffix.

    ``started_compact`` is a filesystem-safe timestamp (e.g. ``20260704T131502Z``)
    and ``counter`` disambiguates same-second submits from the same server.
    """
    return f"{endpoint}-{started_compact}-{counter}-{uuid.uuid4().hex[:8]}"


def _record_path(run_id: str, root: Path | None) -> Path | None:
    return (root / f"{run_id}.json") if root is not None else None


def job_log_path(run_id: str, root: Path | None) -> Path | None:
    """Location of a Job's combined-output ``job.log``, beside its flat record.

    ``<root>/<run_id>/job.log``: a per-Job directory that every ``*.json``
    reader of the jobs root ignores. ``None`` without a root, like a record.
    """
    return (root / run_id / "job.log") if root is not None else None


def job_report_path(run_id: str, root: Path) -> Path:
    """Location of the report a Job without a Flow report directory keeps beside its record."""
    return root / run_id / "report.json"


def publish_job_report(run_id: str, root: Path, document: dict[str, Any]) -> None:
    """Keep *document*, as ``--json`` prints it, as the Job's report; best effort.

    ``OSError`` is suppressed: without the file the Job only has no Report link.
    """
    path = job_report_path(run_id, root)
    content = (json.dumps(document, indent=2) + "\n").encode("utf-8")
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_replace_bytes(path, content, mode=None)


def write_record_strict(rec: JobRecord, root: Path | None) -> None:
    """Persist (or overwrite) a job record, raising ``OSError`` when it cannot land.

    Atomic (tmp + rename): the reader may be a *different* process — a
    restarted server resolving a poll across the host/sandbox boundary — and a
    half-written record would make it report "Unknown run_id" for a job that is
    fine. The tmp name carries our PID so two processes writing the same
    run_id cannot collide on the tmp file itself. The rename retries the
    transient Windows sharing errors a concurrent reader causes.
    """
    path = _record_path(rec.run_id, root)
    if path is None:
        return
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(rec.to_dict()) + "\n", encoding="utf-8")
        replace_file(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)  # don't leave a stray tmp behind
        raise


def write_record(rec: JobRecord, root: Path | None) -> None:
    """Best-effort :func:`write_record_strict`: a failed write is logged, never raised."""
    try:
        write_record_strict(rec, root)
    except OSError:
        logger.debug("Failed to write job record %s", rec.run_id, exc_info=True)


def read_record(run_id: str, root: Path | None) -> JobRecord | None:
    """Load a job record by run-id.

    ``None`` means the record is absent or its content is malformed. A record
    that exists but cannot be read (after the Windows sharing-error retries)
    raises ``OSError``: an unreadable record is not an absent one.
    """
    path = _record_path(run_id, root)
    if path is None:
        return None
    try:
        raw = read_file_bytes(path)
    except FileNotFoundError:
        return None
    try:
        return _decode_record(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        logger.warning("Malformed job record at %s", path, exc_info=True)
        return None


def parse_record(raw: bytes) -> JobRecord | None:
    """Parse one record file's bytes; ``None`` when they are not a well-formed record."""
    try:
        return _decode_record(raw)
    except (json.JSONDecodeError, JobRecordError, TypeError, ValueError):
        return None


def _decode_record(raw: bytes) -> JobRecord:
    data = require_dict(json.loads(raw.decode("utf-8")), field="Job record")
    return JobRecord.from_dict(data)


def delete_record(run_id: str, root: Path | None) -> None:
    """Remove a record after synchronous activity no longer needs it."""
    path = _record_path(run_id, root)
    if path is None:
        return
    try:
        unlink_file(path, missing_ok=True)
    except OSError:
        logger.debug("Failed to remove job record %s", run_id, exc_info=True)


def list_records(root: Path | None, *, skip_malformed: bool = False) -> list[JobRecord]:
    """Return every job record on disk (unordered). Empty when none.

    A malformed record raises ``JobRecordError`` (fences fail closed) unless
    *skip_malformed*, which a read-only listing uses to keep one bad record from
    hiding the rest.
    """
    records_root = root
    if records_root is None or not records_root.is_dir():
        return []
    out: list[JobRecord] = []
    for path in records_root.glob("*.json"):
        try:
            rec = read_record(path.stem, records_root)
        except OSError as exc:
            logger.warning("Skipping unreadable job record %s: %s", path, exc)
            continue
        except JobRecordError as exc:
            if not skip_malformed:
                raise
            logger.warning("Skipping malformed job record %s: %s", path, exc)
            continue
        if rec is not None:
            out.append(rec)
    return out


def parse_stamp(stamp: object) -> float | None:
    """Epoch seconds for a ``%Y-%m-%dT%H:%M:%SZ`` stamp, or None if unparseable.

    Both job records (``started_at``) and endpoint reports (``timestamp``) use this
    exact format; tolerating garbage keeps status derivation best-effort for
    hand-edited or legacy records.
    """
    if not isinstance(stamp, str):
        return None
    try:
        return parse_timestamp(stamp).timestamp()
    except ValueError:
        return None


def validate_record(record: JobRecord, *, now: float | None = None) -> None:
    data = require_dict(record.to_dict(), field="Job record")
    _validate_envelope(data)
    require_str(data, "run_id")
    require_str(data, "endpoint")
    require_str(data, "started_at")
    timeout_s = require_int(data.get("timeout_s"), field="Job timeout")
    if timeout_s <= 0:
        raise BoundaryError("Job timeout must be positive")
    argv = require_list(data.get("argv"), field="Job argv")
    for index, value in enumerate(argv):
        key = f"Job argv[{index}]"
        require_str({key: value}, key)
    status = require_str(data, "status")
    if status not in {STATUS_RUNNING, STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED}:
        raise BoundaryError(f"unsupported Job status {status}")
    if record.pid is not None and require_int(record.pid, field="Job pid") <= 0:
        raise BoundaryError("Job pid must be positive")
    if record.exit_code is not None:
        require_int(record.exit_code, field="Job exit code")
    DisplayScope.parse(record.display_scope)
    started_at = parse_stamp(record.started_at)
    if started_at is None:
        raise BoundaryError("Job started_at must be an RFC 3339 timestamp")
    current = wall_clock() if now is None else now
    if started_at > current + MAX_CLOCK_SKEW_SECONDS:
        raise BoundaryError("Job started_at is in the future")
    if record.run_started_at is not None:
        run_started_at = parse_stamp(record.run_started_at)
        if run_started_at is None:
            raise BoundaryError("Job run_started_at must be an RFC 3339 timestamp")
        if run_started_at > current + MAX_CLOCK_SKEW_SECONDS:
            raise BoundaryError("Job run_started_at is in the future")
        if run_started_at < started_at:
            raise BoundaryError("Job run_started_at precedes started_at")


def proc_cmdline(pid: int) -> list[str] | None:
    """argv of a live process from /proc, or None when unavailable.

    None (non-Linux, permission, or a raced exit) means "cannot judge" — the
    caller must NOT treat it as a mismatch, or a live job would be declared
    dead on platforms without /proc.
    """
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    parts = [p for p in raw.decode("utf-8", errors="replace").split("\x00") if p]
    return parts or None


def derive_status(
    rec: JobRecord,
    is_pid_alive: Callable[[int], bool],
    *,
    now: float | None = None,
    read_cmdline: Callable[[int], list[str] | None] = proc_cmdline,
) -> str:
    """Best-effort status for a record whose in-memory task is gone.

    A terminal record is authoritative — the background task recorded the
    outcome before the server died.  Otherwise fall back to PID liveness: a
    still-live child means the run genuinely survived (e.g. its own session
    outlived the server), a dead one with no recorded result means it was
    killed or crashed before recording, which is a failure from the caller's
    point of view.  A record with no PID yet (spawn hadn't happened) is treated
    as failed for the same reason — nothing is running to wait on.

    A bare "PID is alive" is not proof the *job* is alive, and a false RUNNING
    here is the worst outcome — the caller polls a ghost forever, the exact
    burned-attempts cascade asynchronous submit/poll exists to
    prevent.  Two guards close it:

    * **Deadline**: a record still non-terminal past ``started_at + timeout_s +
      DEADLINE_SLACK_SECONDS`` is failed regardless of the PID.  The watchdog
      guarantees no supervised job outlives its budget, and an *unsupervised*
      orphan (server SIGKILLed, watchdog gone) can hang forever — nothing will
      ever record success for it.
    * **Identity**: if the live PID's /proc argv no longer matches the recorded
      ``argv``, the PID was recycled by an unrelated process — container PID
      namespaces are small and dense, so across a restart this is a realistic
      collision, not paranoia.

    ``now`` (epoch seconds) and ``read_cmdline`` are injectable for tests.
    """
    if rec.status in (STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED):
        return rec.status
    if rec.pid is None or not is_pid_alive(rec.pid):
        return STATUS_FAILED

    # Deadline anchors at the observed run start when the supervisor stamped
    # one — queue wait must not count against the run budget. A
    # record with no run_started_at (still queued, or its server died first)
    # conservatively falls back to submit time: strictly no worse than the
    # pre-stamp behavior, and the PID/argv guards still apply.
    started = parse_stamp(rec.run_started_at) or parse_stamp(rec.started_at)
    if started is not None and isinstance(rec.timeout_s, (int, float)):
        current = wall_clock() if now is None else now
        if current > started + rec.timeout_s + DEADLINE_SLACK_SECONDS:
            return STATUS_FAILED

    if rec.argv:
        cmdline = read_cmdline(rec.pid)
        if cmdline is not None and cmdline != rec.argv:
            return STATUS_FAILED  # PID recycled by an unrelated process

    return STATUS_RUNNING


def is_active(
    rec: JobRecord, is_pid_alive: Callable[[int], bool], *, now: float | None = None
) -> bool:
    """Return whether a record still represents running or spawning work."""
    if rec.status != STATUS_RUNNING:
        return False
    if derive_status(rec, is_pid_alive, now=now) == STATUS_RUNNING:
        return True
    started = parse_stamp(rec.started_at)
    current = wall_clock() if now is None else now
    return rec.pid is None and started is not None and current - started < SPAWN_GRACE_SECONDS
