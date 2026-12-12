"""Dashboard Job history and Job handles."""

from __future__ import annotations

import math
import os
import stat
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from booley.core import booley_dir_parts
from booley.core.booley_layout import BOOLEY_DIR_NAME
from booley.core.boundary import as_dict, as_float
from booley.core.timefmt import parse_timestamp
from booley.harness import standalone_job
from booley.runtime import job_records
from booley.runtime.handles import HandleStore, job_handle_expired
from booley.runtime.job_observation import JobObservation, JobObserver
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TARGET_AWARE_FLOWS, FuseSocError

MAX_INTERACTIVE_ROOTS = 64
_TEXT_LIMIT = 180
TERMINAL_JOB_STATES = frozenset({"completed", "failed", "cancelled"})
# An orphaned process is known dead even though its Job record never finalized.
FINISHED_JOB_STATES = TERMINAL_JOB_STATES | {"orphaned"}
_FORBIDDEN_TRANSCRIPT_SUBDIRS = frozenset(
    {
        ".git",
        ".runtime",
        booley_dir_parts.BUILD.under(Path()).name,
        "runtime",
        booley_dir_parts.COMMON_FOLDER.under(Path()).name,
        "logs",
        ".managed",
        "worktrees",
        "t3-worktrees",
    }
)
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)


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
    log_path: str = ""
    transcript_dir: str = ""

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
    for path in booley_dir_parts.JOB_LOGS.under(booley_dir).glob("*/.runtime/jobs"):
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

    @property
    def booley_dir(self) -> Path:
        """The Main Booley Directory this reader observes."""
        return self._booley_dir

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
        standalone = standalone_job.standalone_jobs_dir(self._booley_dir)
        catalogs: dict[str, TargetCatalog | None] = {}
        rows = tuple(
            _job_view(job, handles, when, self._booley_dir, standalone, self._main, catalogs)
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


def is_link_stat(st: os.stat_result) -> bool:
    """Return True when *st* describes a POSIX symlink or Windows reparse point."""
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)


def verify_no_symlink_components(
    root: Path, relative: Path, *, directory: bool
) -> os.stat_result | None:
    """Verify every component strictly under *root* is non-symlink and has the expected type."""
    parts = relative.parts
    if not parts or relative.is_absolute() or any(p in {"", ".", ".."} for p in parts):
        return None
    cur, st = root, None
    for i, part in enumerate(parts):
        cur = cur / part
        try:
            st = cur.lstat()
        except OSError:
            return None
        want_dir = directory if i == len(parts) - 1 else True
        if is_link_stat(st) or not (
            stat.S_ISDIR(st.st_mode) if want_dir else stat.S_ISREG(st.st_mode)
        ):
            return None
    return st


def _is_non_symlink_dir(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return not is_link_stat(st) and stat.S_ISDIR(st.st_mode)


def safe_segment(value: str) -> bool:
    """Return True when *value* is a single safe path segment without separators or NUL."""
    return bool(value) and value not in {".", ".."} and not any(c in value for c in "/\\\x00")


def _transcript_dir_arg(argv: Sequence[str]) -> str | None:
    found, i = None, 0
    while i < len(argv) and argv[i] != "--":
        tok = argv[i]
        if tok == "--transcript-dir":
            found = (argv[i + 1] if i + 1 < len(argv) else "") or None
            i += 2
            continue
        if tok.startswith("--transcript-dir="):
            found = tok.split("=", 1)[1] or None
        i += 1
    return found


def checkout_booley_dir(worktree: Path) -> Path | None:
    """Return *worktree*'s own existing non-symlink Booley Directory without ambient fallback."""
    try:
        cb = Path(os.path.normpath(worktree.absolute())) / BOOLEY_DIR_NAME
        if not _is_non_symlink_dir(cb):
            return None
        cb.resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    return cb


def match_root_relative(candidate: Path, root: Path) -> tuple[Path, Path] | None:
    """Match *candidate* strictly under *root* (lexical or resolved) without resolving the suffix."""
    candidates = [root]
    try:
        resolved = root.resolve()
        if resolved != root:
            candidates.append(resolved)
    except (OSError, ValueError, RuntimeError):
        pass
    for base in candidates:
        try:
            rel = candidate.relative_to(base)
        except ValueError:
            continue
        if rel.parts:
            return base, rel
    return None


def _discover_log_path(job: JobObservation, booley_dir: Path, standalone: Path) -> str:
    run_id = job.record.run_id
    if not safe_segment(run_id):
        return ""
    if job.root == standalone:
        rel = standalone_job.standalone_log_path(booley_dir, run_id).relative_to(booley_dir)
        ok = _is_non_symlink_dir(booley_dir) and verify_no_symlink_components(
            booley_dir, rel, directory=False
        )
        return str(standalone_job.standalone_log_path(booley_dir, run_id)) if ok else ""
    if matched := match_root_relative(job.root, booley_dir):
        ok = _is_non_symlink_dir(matched[0]) and verify_no_symlink_components(
            matched[0], matched[1] / run_id / standalone_job.JOB_LOG_NAME, directory=False
        )
    else:
        ok = _is_non_symlink_dir(job.root) and verify_no_symlink_components(
            job.root, Path(run_id) / standalone_job.JOB_LOG_NAME, directory=False
        )
    return str(job_records.job_log_path(run_id, job.root)) if ok else ""


def _has_nested_git(root: Path, rel: Path) -> bool:
    cur = root
    for part in rel.parts:
        cur = cur / part
        if os.path.lexists(cur / ".git"):
            return True
    return False


def _foreground_transcript_dir(raw: str, checkout: str) -> str:
    try:
        wt = Path(checkout).resolve()
    except (OSError, ValueError, RuntimeError):
        return ""
    if not wt.is_dir():
        return ""
    candidate = Path(raw) if Path(raw).is_absolute() else wt / raw
    cb = checkout_booley_dir(wt)
    if cb is not None and (
        (mb := match_root_relative(candidate, cb)) is not None or candidate == cb
    ):
        ok = (
            mb is not None
            and mb[1].parts[0] not in _FORBIDDEN_TRANSCRIPT_SUBDIRS
            and not _has_nested_git(*mb)
            and bool(verify_no_symlink_components(*mb, directory=True))
        )
        return str(candidate) if ok else ""
    mw = match_root_relative(candidate, wt)
    ok = (
        mw is not None
        and mw[1].parts[0] != ".git"
        and not _has_nested_git(*mw)
        and bool(verify_no_symlink_components(*mw, directory=True))
    )
    return str(candidate) if ok else ""


def _discover_mcp_transcript_dir(job: JobObservation, booley_dir: Path) -> str:
    raw = _transcript_dir_arg(job.record.argv)
    if not raw or "\x00" in raw or not Path(raw).is_absolute() or ".." in Path(raw).parts:
        return ""
    candidate = Path(raw)
    if (inside := match_root_relative(candidate, booley_dir)) is not None:
        # A Job recorded before Common Booley State moved names its transcripts where they were.
        candidate = inside[0] / booley_dir_parts.current_relative_path(inside[1])
    for rt_root in (job.root.parent, booley_dir_parts.TRANSCRIPTS.under(booley_dir).parent):
        if (matched := match_root_relative(candidate, rt_root)) is None:
            continue
        base, rel = matched
        if len(rel.parts) != 3 or rel.parts[:2] != ("transcripts", job.record.endpoint):
            continue
        seq = rel.parts[2]
        if not (seq.isascii() and seq.isdigit() and int(seq) > 0 and str(int(seq)) == seq):
            continue
        if ub := match_root_relative(base, booley_dir):
            if ub[0].is_dir() and verify_no_symlink_components(ub[0], ub[1] / rel, directory=True):
                return str(candidate)
        elif _is_non_symlink_dir(base) and verify_no_symlink_components(base, rel, directory=True):
            return str(candidate)
    return ""


def _discover_transcript_dir(
    job: JobObservation, booley_dir: Path, standalone: Path, checkout: str | None
) -> str:
    if job.root != standalone:
        return _discover_mcp_transcript_dir(job, booley_dir)
    argv, run_id = job.record.argv, job.record.run_id
    if len(argv) < 2 or argv[:2] != ["booley", "specialist"]:
        return ""
    det_rel = standalone_job.standalone_transcript_dir(booley_dir, run_id).relative_to(booley_dir)
    if (
        safe_segment(run_id)
        and booley_dir.is_dir()
        and verify_no_symlink_components(booley_dir, det_rel, directory=True)
    ):
        return str(standalone_job.standalone_transcript_dir(booley_dir, run_id))
    raw = _transcript_dir_arg(argv)
    if not raw or not checkout or "\x00" in raw or ".." in Path(raw).parts:
        return ""
    return _foreground_transcript_dir(raw, checkout)


def _job_view(
    job: JobObservation,
    handles: dict[str, str],
    now: float,
    booley_dir: Path,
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
        log_path=_discover_log_path(job, booley_dir, standalone),
        transcript_dir=_discover_transcript_dir(job, booley_dir, standalone, checkout),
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
