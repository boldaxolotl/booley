"""Trusted side-artifact resolution, symlink-safe containment, and themed file viewer."""

from __future__ import annotations

import codecs
import contextlib
import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlencode

from markupsafe import Markup
from starlette.responses import FileResponse, HTMLResponse, Response
from starlette.types import Receive, Scope, Send

from booley.core import booley_dir_parts
from booley.core.path_links import is_link_or_junction
from booley.harness import standalone_job
from booley.harness.dashboard import web_templates
from booley.harness.dashboard.git_worktrees import Registration
from booley.harness.dashboard.jobs import (
    FINISHED_JOB_STATES,
    JobView,
    checkout_booley_dir,
    match_root_relative,
    safe_segment,
)
from booley.harness.dashboard.web_report import render_markdown

VIEW_MAX_BYTES = 256 * 1024
MAX_DIRECTORY_ENTRIES = 200
MAX_DIRECTORY_SCAN = 1000
_HEX_CHARS = frozenset("0123456789abcdef")
_RAW_CHUNK_BYTES = 64 * 1024
_RAW_STREAM_MAX_BYTES = 256 * 1024 * 1024
_RAW_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}
_VIEW_PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'self'",
    "X-Content-Type-Options": "nosniff",
}
_SHARED_REPORT_DIRS = frozenset({"flow-reports", "mcp-tool-reports"})


@dataclass(frozen=True)
class ViewableFile:
    """An authorized regular file resolved within a trusted Dashboard root."""

    path: Path
    display_path: str
    kind: str
    size: int | None = None
    mutable: bool = False


@dataclass(frozen=True)
class IndexRow:
    """One row rendered in a Dashboard directory or side-artifacts index page."""

    label: str
    href: str
    size: int | None
    subtitle: str = ""


class _SnapshotFileResponse(FileResponse):
    """Serve a temporary snapshot via ``FileResponse`` and delete it once the transfer ends.

    ``FileResponse`` declares ``Content-Length`` from a stat, so a file that a Job
    changes during the transfer would break the HTTP framing.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with contextlib.suppress(OSError):
                Path(self.path).unlink(missing_ok=True)


def card_key(job: JobView) -> str:
    """Return the stable Dashboard card key for *job*."""
    root, run_id = job.key
    return f"{hashlib.sha256(root.encode()).hexdigest()[:12]}:{run_id}"


def is_valid_entry_name(entry: str) -> bool:
    """Return True when *entry* is a single relative filename without separators or drive."""
    return safe_segment(entry) and not Path(entry).is_absolute() and not Path(entry).drive


def is_valid_card_key(value: str) -> bool:
    """Return True when *value* has the ``<12-hex>:<safe-run-id>`` card key form."""
    prefix, sep, run_id = value.partition(":")
    return (
        sep == ":"
        and len(prefix) == 12
        and all(ch in _HEX_CHARS for ch in prefix)
        and safe_segment(run_id)
    )


def file_view_url(
    worktree: Path, path: str | Path, *, raw: bool = False, download: bool = False
) -> str:
    """Build the Dashboard file viewer URL for *path* under *worktree*."""
    params: dict[str, str] = {"worktree": str(worktree), "path": str(path)}
    if raw:
        params["raw"] = "1"
    if download:
        params["download"] = "1"
    return "/view/file?" + urlencode(params, errors="replace")


def transcript_dir_url(worktree: Path, transcript_dir: str | Path) -> str:
    """Build the Dashboard transcript directory URL for *transcript_dir* under *worktree*."""
    return "/view/transcripts?" + urlencode(
        {"worktree": str(worktree), "dir": str(transcript_dir)}, errors="replace"
    )


def transcript_entry_url(
    worktree: Path,
    transcript_dir: str | Path,
    entry: str,
    *,
    raw: bool = False,
    download: bool = False,
) -> str:
    """Build the Dashboard transcript entry viewer URL for *entry* inside *transcript_dir*."""
    params: dict[str, str] = {
        "worktree": str(worktree),
        "dir": str(transcript_dir),
        "entry": entry,
    }
    if raw:
        params["raw"] = "1"
    if download:
        params["download"] = "1"
    return "/view/transcript?" + urlencode(params, errors="replace")


def job_artifacts_url(worktree: Path, job_key: str) -> str:
    """Build the Dashboard side-artifacts index URL for *job_key* under *worktree*."""
    return "/view/artifacts?" + urlencode(
        {"worktree": str(worktree), "job": job_key}, errors="replace"
    )


def _safe_resolve(path: Path, *, strict: bool = False) -> Path | None:
    try:
        return path.resolve(strict=strict)
    except (OSError, ValueError, RuntimeError):
        return None


def _trusted_root(path: Path | None) -> tuple[Path, Path] | None:
    if path is None:
        return None
    try:
        st = path.lstat()
        if is_link_or_junction(st, any_reparse_point=True) or not stat.S_ISDIR(st.st_mode):
            return None
        return path, path.resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        return None


def _resolve_scope(scope: Path, anchors: Sequence[tuple[Path, Path]]) -> Path | None:
    for logical, resolved_anchor in anchors:
        if scope == logical:
            expected = resolved_anchor
        elif (matched := match_root_relative(scope, logical)) is not None:
            expected = resolved_anchor / matched[1]
        else:
            continue
        resolved = _safe_resolve(expected, strict=True)
        if (
            resolved is None
            or resolved != expected
            or not resolved.is_relative_to(resolved_anchor)
        ):
            return None
        with contextlib.suppress(OSError):
            return resolved if stat.S_ISDIR(resolved.stat().st_mode) else None
        return None
    return None


def _trusted_job_root(
    job_root: Path, booley_dir: Path, booley_pair: tuple[Path, Path] | None
) -> tuple[Path, Path] | None:
    if job_root == booley_dir or match_root_relative(job_root, booley_dir) is not None:
        resolved = _resolve_scope(job_root, (booley_pair,)) if booley_pair is not None else None
        return None if resolved is None else (job_root, resolved)
    return _trusted_root(job_root)


def _contained_regular_file(
    candidate: Path, allowed_root: Path, *, excluded: Sequence[Path] = ()
) -> tuple[Path, os.stat_result] | None:
    resolved = _safe_resolve(candidate, strict=True)
    if (
        resolved is None
        or resolved == allowed_root
        or not resolved.is_relative_to(allowed_root)
        or any(resolved == ex or resolved.is_relative_to(ex) for ex in excluded)
    ):
        return None
    with contextlib.suppress(OSError):
        st = resolved.stat()
        return (resolved, st) if stat.S_ISREG(st.st_mode) else None
    return None


def _job_scopes(
    job: JobView,
    worktree: Path,
    booley_dir: Path,
    booley_pair: tuple[Path, Path] | None,
    cb_pair: tuple[Path, Path] | None,
) -> list[tuple[Path, Path]]:
    anchors = [
        p
        for p in (
            booley_pair,
            cb_pair,
            _trusted_job_root(job.root, booley_dir, booley_pair),
            _trusted_root(worktree),
        )
        if p is not None
    ]
    scopes: list[Path] = []
    if job.report_path is not None and job.report_path.parent.name not in _SHARED_REPORT_DIRS:
        scopes.append(job.report_path.parent)
    scopes.append(job.root / job.record.run_id)
    if job.root == standalone_job.standalone_jobs_dir(booley_dir):
        scopes.append(standalone_job.standalone_log_root(booley_dir) / job.record.run_id)
    return [(s, r) for s in scopes if (r := _resolve_scope(s, anchors)) is not None]


def _forbidden_broad_dirs(root: Path) -> tuple[Path, ...]:
    """Return the Booley Directory children below *root* that no broad scope reaches.

    ``runtime/`` and ``.runtime/`` have no row of their own, so each is reached
    as the parent of one of its rows. ``build/`` holds every report root, and the
    report roots an older layout left (ADR 0111) stay forbidden too.
    """
    return (
        booley_dir_parts.JOB_LOGS.under(root),
        booley_dir_parts.JOB_SLOTS.under(root).parent,
        booley_dir_parts.EXECUTIONS.under(root).parent,
        booley_dir_parts.BUILD.under(root),
        *(
            booley_dir_parts.BooleyDirPath(old, entry.booley_class).under(root)
            for old, entry in booley_dir_parts.MOVED_BOOLEY_DIR_PATHS.items()
            if entry in (booley_dir_parts.FLOW_REPORTS, booley_dir_parts.MCP_TOOL_REPORTS)
        ),
    )


def _broad_exclusions(
    worktree: Path,
    registrations: Sequence[Registration],
    booley_res: Path | None,
    cb_res: Path | None,
) -> tuple[Path, ...]:
    excluded: list[Path] = [worktree / ".git"]
    if cb_res is not None:
        excluded.append(booley_dir_parts.LEFTOVER_GIT.under(cb_res))
    for reg in registrations:
        other = _safe_resolve(reg.path)
        if other is not None and other != worktree and not worktree.is_relative_to(other):
            excluded.append(other)
    for root in (booley_res, cb_res):
        if root is None:
            continue
        for row in (booley_dir_parts.WORKTREES, booley_dir_parts.T3_WORKTREES):
            container = row.under(root)
            if not worktree.is_relative_to(container):
                excluded.append(container)
        excluded.extend(_forbidden_broad_dirs(root))
    return tuple(excluded)


def _resolve_artifact_file(
    candidate: Path,
    per_job: Sequence[tuple[Path, Path]],
    broad: Sequence[tuple[Path, Path]],
    excluded: Sequence[Path],
) -> tuple[Path, os.stat_result] | None:
    for scope_logical, scope_resolved in per_job:
        if (matched := match_root_relative(candidate, scope_logical)) is not None:
            return _contained_regular_file(scope_resolved / matched[1], scope_resolved)
    for root_logical, root_resolved in broad:
        if (matched := match_root_relative(candidate, root_logical)) is not None:
            unresolved = root_resolved / matched[1]
            if any(unresolved == ex or unresolved.is_relative_to(ex) for ex in excluded):
                return None
            return _contained_regular_file(unresolved, root_resolved, excluded=excluded)
    return None


def _primary_ids(job: JobView) -> tuple[set[str], set[tuple[int, int]]]:
    strings: set[str] = set()
    inodes: set[tuple[int, int]] = set()
    for p in (job.report_path, Path(job.log_path) if job.log_path else None):
        if p is None:
            continue
        strings.add(str(p))
        with contextlib.suppress(OSError):
            st = p.stat()
            inodes.add((st.st_dev, st.st_ino))
    return strings, inodes


def trusted_side_artifacts(
    job: JobView, worktree: Path, registrations: Sequence[Registration], booley_dir: Path
) -> tuple[ViewableFile, ...]:
    """Resolve and deduplicate trusted side artifacts owned by *job* under *worktree*."""
    booley_pair = _trusted_root(booley_dir)
    cb = checkout_booley_dir(worktree)
    cb_pair = _trusted_root(cb)
    wt_pair = _trusted_root(worktree)
    per_job = _job_scopes(job, worktree, booley_dir, booley_pair, cb_pair)
    broad = [pair for pair in (cb_pair, wt_pair) if pair is not None]
    excluded = _broad_exclusions(
        worktree,
        registrations,
        booley_pair[1] if booley_pair is not None else _safe_resolve(booley_dir),
        cb_pair[1] if cb_pair is not None else (_safe_resolve(cb) if cb is not None else None),
    )
    primary_str, seen_ids = _primary_ids(job)
    mutable = job.state not in FINISHED_JOB_STATES
    out: list[ViewableFile] = []
    for raw in job.artifacts:
        if not raw or "\x00" in raw or raw in primary_str:
            continue
        candidate = Path(raw)
        if not candidate.is_absolute() or ".." in candidate.parts:
            continue
        found = _resolve_artifact_file(candidate, per_job, broad, excluded)
        if found is None or (found[1].st_dev, found[1].st_ino) in seen_ids:
            continue
        seen_ids.add((found[1].st_dev, found[1].st_ino))
        out.append(ViewableFile(found[0], raw, "artifact", found[1].st_size, mutable=mutable))
    return tuple(out)


def _match_job_file(
    job: JobView,
    wanted: str,
    worktree: Path,
    registrations: Sequence[Registration],
    booley_dir: Path,
    booley_pair: tuple[Path, Path] | None,
) -> ViewableFile | None:
    if job.log_path and job.log_path == wanted:
        job_pair = _trusted_job_root(job.root, booley_dir, booley_pair)
        anchors = [p for p in (booley_pair, job_pair) if p is not None]
        log_dirs = [job.root / job.record.run_id]
        if job.root == standalone_job.standalone_jobs_dir(booley_dir):
            log_dirs.append(standalone_job.standalone_log_root(booley_dir) / job.record.run_id)
        for scope_logical in log_dirs:
            if (matched := match_root_relative(Path(job.log_path), scope_logical)) is None:
                continue
            scope_resolved = _resolve_scope(scope_logical, anchors)
            if scope_resolved is None:
                continue
            found = _contained_regular_file(scope_resolved / matched[1], scope_resolved)
            if found is not None:
                return ViewableFile(
                    found[0],
                    job.log_path,
                    "log",
                    found[1].st_size,
                    mutable=job.state not in FINISHED_JOB_STATES,
                )
    for artifact in trusted_side_artifacts(job, worktree, registrations, booley_dir):
        if artifact.display_path == wanted:
            return artifact
    return None


def resolve_viewable_file(
    jobs: Sequence[JobView],
    worktree: Path,
    registrations: Sequence[Registration],
    booley_dir: Path,
    wanted_path: str,
) -> ViewableFile | None:
    """Authorize *wanted_path* against *worktree*'s Jobs and return its resolved file."""
    booley_pair = _trusted_root(booley_dir)
    for job in jobs:
        resolved = _match_job_file(
            job, wanted_path, worktree, registrations, booley_dir, booley_pair
        )
        if resolved is not None:
            # Any unfinished Job may be rewriting a shared file, listed or not.
            running = any(other.state not in FINISHED_JOB_STATES for other in jobs)
            return replace(resolved, mutable=running)
    return None


def _resolve_transcript_dir(
    jobs: Sequence[JobView], worktree: Path, booley_dir: Path, wanted_dir: str
) -> tuple[Path, bool] | None:
    booley_pair = _trusted_root(booley_dir)
    base_anchors = [
        p
        for p in (
            booley_pair,
            _trusted_root(checkout_booley_dir(worktree)),
            _trusted_root(worktree),
        )
        if p is not None
    ]
    resolved_dir: Path | None = None
    mutable = False
    for job in jobs:
        if job.transcript_dir and job.transcript_dir == wanted_dir:
            if job.state not in FINISHED_JOB_STATES:
                mutable = True
            if resolved_dir is None:
                parent_pair = _trusted_job_root(job.root.parent, booley_dir, booley_pair)
                anchors = [*base_anchors, *((parent_pair,) if parent_pair is not None else ())]
                resolved_dir = _resolve_scope(Path(job.transcript_dir), anchors)
    return None if resolved_dir is None else (resolved_dir, mutable)


def resolve_and_list_transcript_dir(
    jobs: Sequence[JobView], worktree: Path, booley_dir: Path, wanted_dir: str
) -> tuple[list[tuple[str, int]], bool, bool] | None:
    """Authorize *wanted_dir* against *worktree*'s Jobs and list its regular files."""
    found_dir = _resolve_transcript_dir(jobs, worktree, booley_dir, wanted_dir)
    if found_dir is None:
        return None
    resolved_dir, _ = found_dir
    entries: list[tuple[str, int]] = []
    scanned, scan_truncated = 0, False
    try:
        with os.scandir(resolved_dir) as it:
            for de in it:
                if scanned >= MAX_DIRECTORY_SCAN:
                    scan_truncated = True
                    break
                scanned += 1
                if is_valid_entry_name(de.name) and (
                    found := _contained_regular_file(resolved_dir / de.name, resolved_dir)
                ):
                    entries.append((de.name, found[1].st_size))
    except OSError:
        return None
    entries.sort(key=lambda item: item[0])
    return entries[:MAX_DIRECTORY_ENTRIES], len(entries) > MAX_DIRECTORY_ENTRIES, scan_truncated


def resolve_transcript_entry(
    jobs: Sequence[JobView], worktree: Path, booley_dir: Path, wanted_dir: str, entry: str
) -> ViewableFile | None:
    """Authorize *entry* inside *wanted_dir* and return its resolved regular file."""
    if not is_valid_entry_name(entry):
        return None
    found_dir = _resolve_transcript_dir(jobs, worktree, booley_dir, wanted_dir)
    if found_dir is None:
        return None
    resolved_dir, mutable = found_dir
    found = _contained_regular_file(resolved_dir / entry, resolved_dir)
    if found is None:
        return None
    return ViewableFile(
        found[0], str(Path(wanted_dir) / entry), "transcript", found[1].st_size, mutable=mutable
    )


def resolve_job_artifacts(
    jobs: Sequence[JobView],
    worktree: Path,
    registrations: Sequence[Registration],
    booley_dir: Path,
    job_key: str,
) -> tuple[JobView, tuple[ViewableFile, ...]] | None:
    """Authorize *job_key* against *worktree*'s Jobs and return its trusted side artifacts."""
    for job in jobs:
        if card_key(job) != job_key:
            continue
        artifacts = trusted_side_artifacts(job, worktree, registrations, booley_dir)
        return (job, artifacts) if artifacts else None
    return None


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / (1024 * 1024):.1f} MiB"


def _decode_preview(prefix: bytes, *, truncated: bool) -> str | None:
    if b"\x00" in prefix:
        return None
    try:
        return codecs.getincrementaldecoder("utf-8")("strict").decode(prefix, final=not truncated)
    except UnicodeDecodeError:
        return None


def _pretty_json(text: str) -> str:
    depth = 0
    for ch in text:
        if ch in "{[":
            depth += 1
            if depth > 64:
                return text
        elif ch in "}]":
            depth -= 1
    with contextlib.suppress(ValueError, RecursionError):
        return json.dumps(json.loads(text), indent=2, ensure_ascii=False)
    return text


def _preview_body(
    target: ViewableFile, text: str | None, *, truncated: bool
) -> tuple[Markup | None, str | None]:
    if text is None or target.kind not in {"artifact", "transcript"}:
        return None, text
    suffix = Path(target.display_path).suffix.lower()
    if suffix in {".md", ".markdown"}:
        return Markup(render_markdown(text, allow_images=False)), text
    if suffix == ".json" and not truncated:
        return None, _pretty_json(text)
    return None, text


def _read_preview(path: Path) -> tuple[bytes, int] | None:
    try:
        with path.open("rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None
            return fh.read(VIEW_MAX_BYTES + 1), st.st_size
    except OSError:
        return None


def render_file_response(
    target: ViewableFile,
    worktree: Path,
    *,
    raw_url: str | None = None,
    dl_url: str | None = None,
    extra_back: tuple[str, str] | None = None,
) -> Response | None:
    """Read a bounded prefix of *target* and render a Booley Dashboard-themed HTML viewer page."""
    loaded = _read_preview(target.path)
    if loaded is None:
        return None
    raw, size = loaded
    truncated = len(raw) > VIEW_MAX_BYTES or size > VIEW_MAX_BYTES
    total = max(size, len(raw))
    text = _decode_preview(raw[:VIEW_MAX_BYTES], truncated=truncated)
    back = "/?" + urlencode({"worktree": str(worktree)}, errors="replace")
    raw_href = raw_url or file_view_url(worktree, target.display_path, raw=True)
    dl_href = dl_url or file_view_url(worktree, target.display_path, raw=True, download=True)
    actions = [("Back to Dashboard", back)]
    if extra_back is not None:
        actions.append(extra_back)
    if text is not None:
        actions.append(("Raw", raw_href))
    actions.append(("Download", dl_href))
    markdown_html, body_text = _preview_body(target, text, truncated=truncated)
    heading = Path(target.display_path).name
    notice = (
        f"Showing first {_format_size(VIEW_MAX_BYTES)} of {_format_size(total)} ({total} bytes)."
        if truncated and text is not None
        else None
    )
    page = web_templates.render_template(
        "file_viewer.html",
        title=f"{heading} — Booley Dashboard",
        heading=heading,
        subtitle=target.display_path,
        actions=actions,
        main_class="viewer-main",
        truncated_notice=notice,
        raw_href=raw_href,
        dl_href=dl_href,
        binary_size_text=_format_size(total) if text is None else None,
        markdown_html=markdown_html,
        text=body_text,
    )
    return HTMLResponse(page, headers=_VIEW_PAGE_HEADERS)


def render_index_response(
    title: str,
    subtitle: str,
    worktree: Path,
    rows: Sequence[IndexRow],
    *,
    empty_message: str,
    notice: str = "",
) -> Response:
    """Render a Booley Dashboard-themed index page listing *rows* with a Back to Dashboard link."""
    back = "/?" + urlencode({"worktree": str(worktree)}, errors="replace")
    formatted_rows = [
        {
            "label": row.label,
            "href": row.href,
            "subtitle": row.subtitle,
            "size_text": _format_size(row.size) if row.size is not None else None,
        }
        for row in rows
    ]
    page = web_templates.render_template(
        "file_index.html",
        title=f"{title} — Booley Dashboard",
        heading=title,
        subtitle=subtitle,
        actions=(("Back to Dashboard", back),),
        main_class="viewer-main",
        notice=notice,
        empty_message=empty_message,
        rows=formatted_rows,
    )
    return HTMLResponse(page, headers=_VIEW_PAGE_HEADERS)


def render_transcript_dir_response(
    worktree: Path,
    transcript_dir: str,
    entries: Sequence[tuple[str, int]],
    *,
    list_truncated: bool,
    scan_truncated: bool,
) -> Response:
    """Render the Specialist transcript directory listing for *entries*."""
    rows = [
        IndexRow(name, transcript_entry_url(worktree, transcript_dir, name), size)
        for name, size in entries
    ]
    notice = ""
    if scan_truncated:
        notice = (
            f"Directory scan stopped after {MAX_DIRECTORY_SCAN} entries; "
            f"showing up to {MAX_DIRECTORY_ENTRIES} regular files from the scanned entries."
        )
    elif list_truncated:
        notice = f"Showing first {MAX_DIRECTORY_ENTRIES} regular files."
    return render_index_response(
        "Transcripts",
        transcript_dir,
        worktree,
        rows,
        empty_message="No transcript files in this directory.",
        notice=notice,
    )


def render_artifacts_index_response(
    worktree: Path, job: JobView, artifacts: Sequence[ViewableFile], labels: Sequence[str]
) -> Response:
    """Render the Job side-artifacts overflow index for *artifacts*."""
    truncated = len(artifacts) > MAX_DIRECTORY_ENTRIES
    rows = [
        IndexRow(
            label, file_view_url(worktree, art.display_path), art.size, subtitle=art.display_path
        )
        for art, label in zip(artifacts[:MAX_DIRECTORY_ENTRIES], labels, strict=False)
    ]
    notice = f"Showing first {MAX_DIRECTORY_ENTRIES} side artifacts." if truncated else ""
    subtitle = f"{job.record.endpoint} · {job.handle or job.record.run_id}"
    return render_index_response(
        "Side Artifacts",
        subtitle,
        worktree,
        rows,
        empty_message="No side artifacts for this Job.",
        notice=notice,
    )


def _write_bounded_snapshot(source: Path) -> Path:
    tmp_path: Path | None = None
    try:
        with (
            source.open("rb") as src,
            tempfile.NamedTemporaryFile(prefix="booley-raw-", delete=False) as dst,
        ):
            tmp_path = Path(dst.name)
            remaining = _RAW_STREAM_MAX_BYTES
            while remaining > 0:
                chunk = src.read(min(_RAW_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                dst.write(chunk)
                remaining -= len(chunk)
    except OSError:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise
    return tmp_path


def file_raw_response(target: ViewableFile, *, download: bool) -> FileResponse | None:
    """Serve *target* as raw or download bytes via Starlette ``FileResponse``.

    Returns ``None`` when the file cannot be read and raises ``OSError`` when a
    running Job's file cannot be copied to its snapshot.
    """
    try:
        st = target.path.stat()
        if not stat.S_ISREG(st.st_mode):
            return None
        first = b""
        if not download:
            with target.path.open("rb") as fh:
                first = fh.read(8192)
    except OSError:
        return None
    is_binary = False if download else _decode_preview(first, truncated=len(first) == 8192) is None
    as_attachment = download or is_binary
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(target.display_path).name) or "file"
    path = _write_bounded_snapshot(target.path) if target.mutable else target.path
    response_cls = _SnapshotFileResponse if target.mutable else FileResponse
    return response_cls(
        path=path,
        media_type="application/octet-stream" if as_attachment else "text/plain; charset=utf-8",
        filename=safe_name,
        content_disposition_type="attachment" if as_attachment else "inline",
        headers=_RAW_HEADERS,
    )
