"""Trusted side-artifact resolution, pinned-root safe opening, and themed file viewer."""

from __future__ import annotations

import codecs
import contextlib
import errno
import hashlib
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
    JobView,
    checkout_booley_dir,
    is_link_stat,
    match_root_relative,
    safe_segment,
    verify_no_symlink_components,
)
from booley.runtime.regular_file import open_regular_nofollow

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
    size: int | None = None


@dataclass(frozen=True)
class IndexRow:
    """One row rendered in a Dashboard directory or side-artifacts index page."""

    label: str
    href: str
    size: int | None
    subtitle: str = ""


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
        out.append(PinnedFile(anchor, rel, raw, "artifact", st.st_size))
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


def open_dir_from_pinned_root(root_fd: int, relative: Path) -> int:
    """Open directory *relative* under pinned *root_fd* without following symlinks."""
    parts = relative.parts
    if not parts or relative.is_absolute() or any(p in {"", ".", ".."} for p in parts):
        raise OSError(errno.EINVAL, "invalid relative path", relative)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    cur = root_fd
    try:
        for part in parts:
            nxt = os.open(part, dir_flags, dir_fd=cur)
            if cur != root_fd:
                os.close(cur)
            cur = nxt
        return cur
    except OSError:
        if cur != root_fd:
            os.close(cur)
        raise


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
    jobs: Sequence[JobView],
    worktree: Path,
    registrations: Sequence[Registration],
    booley_dir: Path,
    wanted_path: str,
) -> tuple[PinnedFile, int, os.stat_result] | None:
    """Authorize *wanted_path* against *worktree*'s Jobs and open its verified descriptor."""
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


def _transcript_dir_anchor(
    job: JobView, worktree: Path, booley_dir: Path
) -> tuple[Path, Path] | None:
    anchors: list[tuple[Path, Path]] = []
    for pair in (
        _root_pair(booley_dir),
        _root_pair(checkout_booley_dir(worktree)),
        (worktree, worktree),
    ):
        if pair is not None:
            anchors.append(pair)
    parent = job.root.parent
    try:
        st = parent.lstat()
    except OSError:
        st = None
    if st is not None and not is_link_stat(st) and (pair := _root_pair(parent)):
        anchors.append(pair)
    candidate = Path(job.transcript_dir)
    for logical, resolved in anchors:
        if (matched := match_root_relative(candidate, logical)) is not None:
            return resolved, matched[1]
    return None


def _scan_dir_regular_files(target: int | Path) -> tuple[list[tuple[str, int]], bool, bool]:
    entries: list[tuple[str, int]] = []
    scanned, scan_truncated = 0, False
    with os.scandir(target) as it:
        for de in it:
            if scanned >= MAX_DIRECTORY_SCAN:
                scan_truncated = True
                break
            scanned += 1
            if not is_valid_entry_name(de.name):
                continue
            with contextlib.suppress(OSError):
                st = (
                    os.stat(de.name, dir_fd=target, follow_symlinks=False)
                    if isinstance(target, int)
                    else de.stat(follow_symlinks=False)
                )
                if not is_link_stat(st) and stat.S_ISREG(st.st_mode):
                    entries.append((de.name, st.st_size))
    entries.sort(key=lambda item: item[0])
    return entries[:MAX_DIRECTORY_ENTRIES], len(entries) > MAX_DIRECTORY_ENTRIES, scan_truncated


def _list_pinned_regular_files(
    root: Path, relative: Path
) -> tuple[list[tuple[str, int]], bool, bool]:
    if os.name == "nt":  # pragma: no cover
        if verify_no_symlink_components(root, relative, directory=True) is None:
            raise OSError(errno.ELOOP, "unsafe directory component", root / relative)
        return _scan_dir_regular_files(root / relative)
    root_fd = pin_trusted_root(root)
    try:
        dir_fd = open_dir_from_pinned_root(root_fd, relative)
    finally:
        os.close(root_fd)
    try:
        return _scan_dir_regular_files(dir_fd)
    finally:
        os.close(dir_fd)


def _find_transcript_anchor(
    jobs: Sequence[JobView], worktree: Path, booley_dir: Path, wanted_dir: str
) -> tuple[Path, Path] | None:
    for job in jobs:
        if job.transcript_dir and job.transcript_dir == wanted_dir:
            return _transcript_dir_anchor(job, worktree, booley_dir)
    return None


def resolve_and_list_transcript_dir(
    jobs: Sequence[JobView], worktree: Path, booley_dir: Path, wanted_dir: str
) -> tuple[list[tuple[str, int]], bool, bool] | None:
    """Authorize *wanted_dir* against *worktree*'s Jobs and list its regular files."""
    anchored = _find_transcript_anchor(jobs, worktree, booley_dir, wanted_dir)
    if anchored is None:
        return None
    try:
        return _list_pinned_regular_files(*anchored)
    except OSError:
        return None


def resolve_and_open_transcript_entry(
    jobs: Sequence[JobView], worktree: Path, booley_dir: Path, wanted_dir: str, entry: str
) -> tuple[PinnedFile, int, os.stat_result] | None:
    """Authorize *entry* inside *wanted_dir* and open its verified regular-file descriptor."""
    if not is_valid_entry_name(entry):
        return None
    anchored = _find_transcript_anchor(jobs, worktree, booley_dir, wanted_dir)
    if anchored is None:
        return None
    anchor, rel = anchored
    entry_rel = rel / entry
    try:
        fd, st = open_pinned_regular_file(anchor, entry_rel)
    except OSError:
        return None
    pinned = PinnedFile(anchor, entry_rel, str(Path(wanted_dir) / entry), "transcript", st.st_size)
    return pinned, fd, st


def resolve_job_artifacts(
    jobs: Sequence[JobView],
    worktree: Path,
    registrations: Sequence[Registration],
    booley_dir: Path,
    job_key: str,
) -> tuple[JobView, tuple[PinnedFile, ...]] | None:
    """Authorize *job_key* against *worktree*'s Jobs and return its trusted side artifacts."""
    for job in jobs:
        if card_key(job) != job_key:
            continue
        artifacts = trusted_side_artifacts(job, worktree, registrations, booley_dir)
        return (job, artifacts) if artifacts else None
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
    if pinned.kind in {"artifact", "transcript"} and suffix in {".md", ".markdown"}:
        return f'<article class="card viewer-md">{_MD.render(text)}</article>'
    if pinned.kind in {"artifact", "transcript"} and suffix == ".json" and not truncated:
        text = _pretty_json(text)
    return f'<pre class="card viewer-pre"><code>{html.escape(text, quote=True)}</code></pre>'


def _viewer_shell(title: str, subtitle: str, actions_html: str, main_html: str) -> Response:
    esc_title = html.escape(title, quote=True)
    esc_sub = html.escape(subtitle, quote=True)
    page = (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{esc_title} — Booley Dashboard</title>\n"
        '<link rel="stylesheet" href="/assets/dashboard.css">\n</head>\n<body>\n'
        '<header class="topbar"><div class="topbar-inner"><div class="topbar-row">'
        f'<div class="wt-identity"><span class="brand">{esc_title}</span>'
        f'<span class="wt-path mono" title="{esc_sub}">{esc_sub}</span></div>'
        f'<div class="topbar-actions">{actions_html}</div>'
        "</div></div></header>\n"
        f'<main class="viewer-main">\n{main_html}\n</main>\n</body>\n</html>\n'
    )
    return HTMLResponse(page.encode(errors="replace"), headers=_VIEW_PAGE_HEADERS)


def render_file_response(
    pinned: PinnedFile,
    worktree: Path,
    fd: int,
    st: os.stat_result,
    *,
    raw_url: str | None = None,
    dl_url: str | None = None,
    extra_back: tuple[str, str] | None = None,
) -> Response:
    """Read a bounded prefix from *fd* and render a Booley Dashboard-themed HTML viewer page."""
    raw = _read_bounded(fd, VIEW_MAX_BYTES + 1)
    truncated = len(raw) > VIEW_MAX_BYTES or st.st_size > VIEW_MAX_BYTES
    total = max(st.st_size, len(raw))
    text = _decode_preview(raw[:VIEW_MAX_BYTES], truncated=truncated)
    back = "/?" + urlencode({"worktree": str(worktree)}, errors="replace")
    raw_href = (
        file_view_url(worktree, pinned.display_path, raw=True) if raw_url is None else raw_url
    )
    dl_href = (
        file_view_url(worktree, pinned.display_path, raw=True, download=True)
        if dl_url is None
        else dl_url
    )
    raw_btn = (
        ""
        if text is None
        else f'<a class="btn" href="{html.escape(raw_href, quote=True)}">Raw</a>'
    )
    extra_btn = (
        ""
        if extra_back is None
        else f'<a class="btn" href="{html.escape(extra_back[1], quote=True)}">'
        f"{html.escape(extra_back[0], quote=True)}</a>"
    )
    actions = (
        f'<a class="btn" href="{html.escape(back, quote=True)}">Back to Dashboard</a>'
        f'{extra_btn}{raw_btn}<a class="btn" href="{html.escape(dl_href, quote=True)}">Download</a>'
    )
    notice = (
        ""
        if not truncated or text is None
        else '<div class="card viewer-warn">'
        f"Showing first {_format_size(VIEW_MAX_BYTES)} of {_format_size(total)} ({total} bytes). "
        f'<a href="{html.escape(raw_href, quote=True)}">View raw</a> · '
        f'<a href="{html.escape(dl_href, quote=True)}">Download</a></div>\n'
    )
    body = _render_body(pinned, text, truncated=truncated, total=total, dl_url=dl_href)
    return _viewer_shell(
        Path(pinned.display_path).name, pinned.display_path, actions, f"{notice}{body}"
    )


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
    actions = f'<a class="btn" href="{html.escape(back, quote=True)}">Back to Dashboard</a>'
    warn = (
        f'<div class="card viewer-warn">{html.escape(notice, quote=True)}</div>\n'
        if notice
        else ""
    )
    if not rows:
        body = f'<div class="card viewer-notice"><p>{html.escape(empty_message, quote=True)}</p></div>'
    else:
        items = [
            f'<a class="viewer-list-row" href="{html.escape(row.href, quote=True)}">'
            f'<span class="viewer-list-main"><span class="viewer-list-name">'
            f"{html.escape(row.label, quote=True)}</span>"
            + (
                f'<span class="viewer-list-sub mono">{html.escape(row.subtitle, quote=True)}</span>'
                if row.subtitle
                else ""
            )
            + "</span>"
            + (
                f'<span class="viewer-list-size mono">{_format_size(row.size)}</span>'
                if row.size is not None
                else ""
            )
            + "</a>"
            for row in rows
        ]
        body = '<div class="card viewer-list">\n' + "\n".join(items) + "\n</div>"
    return _viewer_shell(title, subtitle, actions, f"{warn}{body}")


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
    worktree: Path, job: JobView, artifacts: Sequence[PinnedFile], labels: Sequence[str]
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
