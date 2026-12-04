"""Trusted side-artifact resolution, pinned-root safe opening, and themed file viewer."""

from __future__ import annotations

import codecs
import contextlib
import errno
import html
import json
import os
import re
import stat
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

from markdown_it import MarkdownIt
from starlette.responses import HTMLResponse, Response, StreamingResponse

from booley.core.booley_layout import JOB_LOGS_DIR_NAME
from booley.harness import standalone_job
from booley.harness.dashboard.git_worktrees import Registration
from booley.harness.dashboard.jobs import (
    JobReader,
    JobView,
    checkout_booley_dir,
    match_root_relative,
    verify_no_symlink_components,
)
from booley.harness.dashboard.web_snapshot import worktree_jobs
from booley.runtime.regular_file import open_regular_nofollow

VIEW_MAX_BYTES = 256 * 1024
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
_MD = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
_SHARED_REPORT_DIRS = frozenset({"flow-reports", "mcp-tool-reports"})
_FORBIDDEN_BROAD_DIRS = (
    JOB_LOGS_DIR_NAME,
    "runtime",
    ".runtime",
    "flow-reports",
    "mcp-tool-reports",
)


@dataclass(frozen=True)
class PinnedFile:
    """An authorized file expressed relative to a resolved trusted root."""

    root: Path
    relative: Path
    display_path: str
    kind: str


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


def _safe_resolve(path: Path) -> Path | None:
    try:
        return path.resolve()
    except (OSError, ValueError, RuntimeError):
        return None


def _root_pair(path: Path | None) -> tuple[Path, Path] | None:
    if path is None:
        return None
    return path, _safe_resolve(path) or path


def _anchor_for(scope: Path, anchors: Sequence[tuple[Path, Path]]) -> tuple[Path, Path]:
    scope_res = _safe_resolve(scope)
    for logical, resolved in anchors:
        if (
            match_root_relative(scope, logical) is not None
            or scope == logical
            or (scope_res is not None and scope_res == resolved)
        ):
            return logical, resolved
    return scope, scope_res or scope


def _job_scopes(
    job: JobView, worktree: Path, cb: Path | None, booley_dir: Path
) -> list[tuple[Path, Path, Path]]:
    anchors = [
        p
        for p in (
            _root_pair(booley_dir),
            _root_pair(cb),
            _root_pair(job.root),
            (worktree, worktree),
        )
        if p is not None
    ]
    scopes: list[Path] = []
    if job.report_path is not None and job.report_path.parent.name not in _SHARED_REPORT_DIRS:
        scopes.append(job.report_path.parent)
    scopes.append(job.root / job.record.run_id)
    if job.root == standalone_job.standalone_jobs_dir(booley_dir):
        scopes.append(standalone_job.standalone_log_root(booley_dir) / job.record.run_id)
    return [(s, *_anchor_for(s, anchors)) for s in scopes]


def _broad_exclusions(
    worktree: Path, registrations: Sequence[Registration], booley_res: Path, cb_res: Path | None
) -> tuple[Path, ...]:
    excluded: list[Path] = [worktree / ".git"]
    if cb_res is not None:
        excluded.append(cb_res / ".git")
    for reg in registrations:
        other = _safe_resolve(reg.path)
        if other is not None and other != worktree and not worktree.is_relative_to(other):
            excluded.append(other)
    for root in (booley_res, cb_res):
        if root is None:
            continue
        for name in ("worktrees", "t3-worktrees"):
            container = root / name
            if not worktree.is_relative_to(container):
                excluded.append(container)
        excluded.extend(root / name for name in _FORBIDDEN_BROAD_DIRS)
    return tuple(excluded)


def _match_artifact_scope(
    candidate: Path,
    per_job: Sequence[tuple[Path, Path, Path]],
    broad: Sequence[tuple[Path, Path]],
    excluded: Sequence[Path],
) -> tuple[Path, Path] | None:
    for scope, anchor_logical, anchor_resolved in per_job:
        if match_root_relative(candidate, scope) is not None:
            matched = match_root_relative(candidate, anchor_logical)
            if matched is not None:
                return anchor_resolved, matched[1]
    for root_logical, root_resolved in broad:
        matched = match_root_relative(candidate, root_logical)
        if matched is None:
            continue
        rel = matched[1]
        full = root_resolved / rel
        if any(full == ex or full.is_relative_to(ex) for ex in excluded):
            return None
        return root_resolved, rel
    return None


def _primary_ids(job: JobView) -> tuple[set[str], set[tuple[int, int]]]:
    strings: set[str] = set()
    inodes: set[tuple[int, int]] = set()
    for p in (job.report_path, Path(job.log_path) if job.log_path else None):
        if p is None:
            continue
        strings.add(str(p))
        with contextlib.suppress(OSError):
            st = p.lstat()
            inodes.add((st.st_dev, st.st_ino))
    return strings, inodes


def trusted_side_artifacts(
    job: JobView, worktree: Path, registrations: Sequence[Registration], booley_dir: Path
) -> tuple[PinnedFile, ...]:
    """Resolve and deduplicate trusted side artifacts owned by *job* under *worktree*."""
    booley_res = _safe_resolve(booley_dir) or booley_dir
    cb = checkout_booley_dir(worktree)
    cb_res = _safe_resolve(cb) if cb is not None else None
    per_job = _job_scopes(job, worktree, cb, booley_dir)
    broad = [p for p in (_root_pair(cb), (worktree, worktree)) if p is not None]
    excluded = _broad_exclusions(worktree, registrations, booley_res, cb_res)
    primary_str, seen_ids = _primary_ids(job)
    out: list[PinnedFile] = []
    for raw in job.artifacts:
        if not raw or "\x00" in raw or raw in primary_str:
            continue
        candidate = Path(raw)
        if not candidate.is_absolute() or ".." in candidate.parts:
            continue
        matched = _match_artifact_scope(candidate, per_job, broad, excluded)
        if matched is None:
            continue
        anchor, rel = matched
        st = verify_no_symlink_components(anchor, rel, directory=False)
        if st is None or (st.st_dev, st.st_ino) in seen_ids:
            continue
        seen_ids.add((st.st_dev, st.st_ino))
        out.append(PinnedFile(anchor, rel, raw, "artifact"))
    return tuple(out)


def pin_trusted_root(root: Path) -> int:
    """Open *root* on POSIX by walking every component from ``/`` with ``O_NOFOLLOW``."""
    if not root.is_absolute() or ".." in root.parts:
        raise OSError(errno.EINVAL, "trusted root must be an absolute path without '..'", root)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(root.anchor, flags)
    try:
        for part in root.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except OSError:
        os.close(fd)
        raise


def open_from_pinned_root(root_fd: int, relative: Path) -> tuple[int, os.stat_result]:
    """Open regular file *relative* under pinned *root_fd* without following symlinks."""
    parts = relative.parts
    if not parts or relative.is_absolute() or any(p in {"", ".", ".."} for p in parts):
        raise OSError(errno.EINVAL, "invalid relative path", relative)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    file_flags = (
        os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    cur = root_fd
    try:
        for part in parts[:-1]:
            nxt = os.open(part, dir_flags, dir_fd=cur)
            if cur != root_fd:
                os.close(cur)
            cur = nxt
        file_fd = os.open(parts[-1], file_flags, dir_fd=cur)
    finally:
        if cur != root_fd:
            os.close(cur)
    st = os.fstat(file_fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(file_fd)
        raise OSError(errno.EINVAL, "not a regular file", relative)
    return file_fd, st


def open_pinned_regular_file(root: Path, relative: Path) -> tuple[int, os.stat_result]:
    """Open regular file *relative* under *root* without following symlinks or reparse points."""
    if os.name == "nt":  # pragma: no cover
        if verify_no_symlink_components(root, relative, directory=False) is None:
            raise OSError(errno.ELOOP, "unsafe path component", root / relative)
        fd = open_regular_nofollow(root / relative)
        return fd, os.fstat(fd)
    root_fd = pin_trusted_root(root)
    try:
        return open_from_pinned_root(root_fd, relative)
    finally:
        os.close(root_fd)


def _match_job_file(
    job: JobView,
    wanted: str,
    worktree: Path,
    registrations: Sequence[Registration],
    booley_dir: Path,
) -> PinnedFile | None:
    if job.log_path and job.log_path == wanted:
        for logical, resolved in (
            (booley_dir, _safe_resolve(booley_dir) or booley_dir),
            (job.root, _safe_resolve(job.root) or job.root),
        ):
            if (matched := match_root_relative(Path(job.log_path), logical)) is not None:
                return PinnedFile(resolved, matched[1], job.log_path, "log")
    for artifact in trusted_side_artifacts(job, worktree, registrations, booley_dir):
        if artifact.display_path == wanted:
            return artifact
    return None


def resolve_and_open_viewable_file(
    reader: JobReader,
    worktree: Path,
    registrations: Sequence[Registration],
    booley_dir: Path,
    wanted_path: str,
) -> tuple[PinnedFile, int, os.stat_result] | None:
    """Authorize *wanted_path* against *worktree*'s Jobs and open its verified descriptor."""
    jobs = worktree_jobs(reader, worktree)
    with contextlib.ExitStack() as stack:
        pinned_roots: dict[Path, int] = {}
        if os.name != "nt":
            booley_res = _safe_resolve(booley_dir) or booley_dir
            roots: list[Path] = [worktree, booley_res]
            if (cb := checkout_booley_dir(worktree)) is not None and (
                cb_res := _safe_resolve(cb)
            ) is not None:
                roots.append(cb_res)
            for job in jobs:
                jr = _safe_resolve(job.root)
                if jr is not None and not jr.is_relative_to(booley_res):
                    roots.append(jr)
            for root in dict.fromkeys(roots):
                with contextlib.suppress(OSError):
                    rfd = pin_trusted_root(root)
                    stack.callback(os.close, rfd)
                    pinned_roots[root] = rfd
        for job in jobs:
            pinned = _match_job_file(job, wanted_path, worktree, registrations, booley_dir)
            if pinned is None:
                continue
            try:
                if os.name != "nt" and pinned.root in pinned_roots:
                    fd, st = open_from_pinned_root(pinned_roots[pinned.root], pinned.relative)
                else:
                    fd, st = open_pinned_regular_file(pinned.root, pinned.relative)
                return pinned, fd, st
            except OSError:
                return None
    return None


def _read_bounded(fd: int, limit: int) -> bytes:
    chunks: list[bytes] = []
    remaining = limit
    try:
        while remaining > 0:
            chunk = os.read(fd, min(_RAW_CHUNK_BYTES, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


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


def _render_body(
    pinned: PinnedFile, text: str | None, *, truncated: bool, total: int, dl_url: str
) -> str:
    if text is None:
        return (
            '<div class="card viewer-notice">'
            f"<p>Binary or non-UTF-8 file ({_format_size(total)}). Inline preview is unavailable.</p>"
            f'<p><a class="btn" href="{html.escape(dl_url)}">Download file</a></p></div>'
        )
    suffix = Path(pinned.display_path).suffix.lower()
    if pinned.kind == "artifact" and suffix in {".md", ".markdown"}:
        return f'<article class="card viewer-md">{_MD.render(text)}</article>'
    if pinned.kind == "artifact" and suffix == ".json" and not truncated:
        text = _pretty_json(text)
    return f'<pre class="card viewer-pre"><code>{html.escape(text, quote=True)}</code></pre>'


def render_file_response(
    pinned: PinnedFile, worktree: Path, fd: int, st: os.stat_result
) -> Response:
    """Read a bounded prefix from *fd* and render a Booley Dashboard-themed HTML viewer page."""
    raw = _read_bounded(fd, VIEW_MAX_BYTES + 1)
    truncated = len(raw) > VIEW_MAX_BYTES or st.st_size > VIEW_MAX_BYTES
    total = max(st.st_size, len(raw))
    text = _decode_preview(raw[:VIEW_MAX_BYTES], truncated=truncated)
    back = "/?" + urlencode({"worktree": str(worktree)}, errors="replace")
    raw_url = file_view_url(worktree, pinned.display_path, raw=True)
    dl_url = file_view_url(worktree, pinned.display_path, raw=True, download=True)
    name = html.escape(Path(pinned.display_path).name, quote=True)
    full = html.escape(pinned.display_path, quote=True)
    raw_btn = "" if text is None else f'<a class="btn" href="{html.escape(raw_url)}">Raw</a>'
    notice = (
        ""
        if not truncated or text is None
        else '<div class="card viewer-warn">'
        f"Showing first {_format_size(VIEW_MAX_BYTES)} of {_format_size(total)} ({total} bytes). "
        f'<a href="{html.escape(raw_url)}">View raw</a> · '
        f'<a href="{html.escape(dl_url)}">Download</a></div>\n'
    )
    body = _render_body(pinned, text, truncated=truncated, total=total, dl_url=dl_url)
    page = (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{name} — Booley Dashboard</title>\n"
        '<link rel="stylesheet" href="/assets/dashboard.css">\n</head>\n<body>\n'
        '<header class="topbar"><div class="topbar-inner"><div class="topbar-row">'
        f'<div class="wt-identity"><span class="brand">{name}</span>'
        f'<span class="wt-path mono" title="{full}">{full}</span></div>'
        f'<div class="topbar-actions"><a class="btn" href="{html.escape(back)}">'
        f"Back to Dashboard</a>{raw_btn}"
        f'<a class="btn" href="{html.escape(dl_url)}">Download</a></div>'
        "</div></div></header>\n"
        f'<main class="viewer-main">\n{notice}{body}\n</main>\n</body>\n</html>\n'
    )
    return HTMLResponse(page.encode(errors="replace"), headers=_VIEW_PAGE_HEADERS)


def stream_raw_response(pinned: PinnedFile, fd: int, *, download: bool) -> StreamingResponse:
    """Stream *fd* as chunked raw/download bytes without setting ``Content-Length``."""
    try:
        fh = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        raise
    try:
        first = fh.read(8192)
    except OSError:
        fh.close()
        raise
    is_binary = _decode_preview(first, truncated=len(first) == 8192) is None
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(pinned.display_path).name) or "file"
    as_attachment = download or is_binary
    headers = {
        **_RAW_HEADERS,
        "Content-Disposition": f'{"attachment" if as_attachment else "inline"}; filename="{safe_name}"',
    }
    media_type = "application/octet-stream" if as_attachment else "text/plain; charset=utf-8"

    def chunks() -> Iterator[bytes]:
        sent = 0
        try:
            if first:
                sent += len(first)
                yield first
            while sent < _RAW_STREAM_MAX_BYTES:
                data = fh.read(min(_RAW_CHUNK_BYTES, _RAW_STREAM_MAX_BYTES - sent))
                if not data:
                    break
                sent += len(data)
                yield data
        finally:
            fh.close()

    return StreamingResponse(chunks(), media_type=media_type, headers=headers)
