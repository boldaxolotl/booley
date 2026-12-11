"""Worktree-scoped waveform view records: atomic persistence, trace identity, and pruning.

Each record lives at ``<Booley Directory>/.runtime/bwave/views/<record_id>.json`` of the
worktree that created it, never creating a Booley Directory or using a shared temp directory.
"""

from __future__ import annotations

import contextlib
import json
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.bwave import view_url
from booley.core import booley_dir_parts
from booley.core.atomic_files import atomic_write_json
from booley.core.booley_dir import BooleyPaths
from booley.core.booley_layout import BooleyLayoutError
from booley.core.boundary import (
    BoundaryError,
    as_dict,
    require_dict,
    require_int,
    require_list,
    require_opt_str,
    require_str,
)
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.core.sharing_retry import unlink_file

MAX_VIEW_ROWS = view_url.MAX_VIEW_ROWS
SCHEMA_VERSION = 1
_NO_STORE_ERRORS = (SourceCheckoutProjectError, BooleyLayoutError, OSError)


class ViewRecordError(ValueError):
    """A view record cannot be written with the given worktree or selection."""


class ViewRecordLimitError(ViewRecordError):
    """A view selection exceeds ``MAX_VIEW_ROWS``."""


class ViewRecordNotFoundError(LookupError):
    """A view record id is malformed, absent, unreadable, corrupt, or belongs to another worktree."""


@dataclass(frozen=True)
class ViewRecord:
    """One stored waveform view selection and its trace's identity at write time."""

    record_id: str
    selection: view_url.ViewSelection
    trace_size: int
    trace_mtime_ns: int

    @property
    def ref(self) -> view_url.ViewRecordRef:
        return view_url.ViewRecordRef(self.selection.worktree, self.record_id)

    @property
    def url(self) -> str:
        return view_url.view_url(self.ref)


@dataclass(frozen=True)
class ViewLink:
    """One built waveform view link: relative ``/waveform?...`` URL and optional view-record id."""

    url: str
    record_id: str | None = None


def _views_dir(worktree: Path, *, create: bool = False) -> Path | None:
    """Return *worktree*'s view-record folder; *create* prepares ``build/`` for a writer."""
    try:
        paths = BooleyPaths.for_authoritative_root(worktree)
    except _NO_STORE_ERRORS:
        return None
    if not paths.checkout_dir.is_dir():
        return None
    if create:
        return paths.build_path(booley_dir_parts.BWAVE_SESSIONS) / "views"
    return paths.path(booley_dir_parts.BWAVE_SESSIONS) / "views"


def _row_payload(row: view_url.ViewRow) -> dict[str, Any]:
    return {"name": row.name, "radix": row.radix, "color": row.color}


def selection_payload(selection: view_url.ViewSelection) -> dict[str, Any]:
    """Serialize *selection* into the shared view-URL contract JSON shape."""
    return {
        "worktree": selection.worktree,
        "trace": selection.trace,
        "rows": [_row_payload(r) for r in selection.rows],
        "groups": [
            {"name": g.name, "rows": [_row_payload(r) for r in g.rows]} for g in selection.groups
        ],
        "start": str(selection.start),
        "end": str(selection.end),
        "markers": [{"name": m.name, "tick": str(m.tick)} for m in selection.markers],
        "bracket": (
            {"start": str(selection.bracket.start), "end": str(selection.bracket.end)}
            if selection.bracket is not None
            else None
        ),
        "cursor": str(selection.cursor) if selection.cursor is not None else None,
    }


def _require_utf8(value: str, field: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise BoundaryError(f"{field}: must be valid UTF-8") from exc
    return value


def _parse_row(raw: Any) -> view_url.ViewRow:
    item = require_dict(raw, field="row")
    return view_url.ViewRow(
        _require_utf8(require_str(item, "name"), "name"),
        require_str(item, "radix"),
        require_opt_str(item, "color"),
    )


def parse_selection(raw: Any) -> view_url.ViewSelection:
    """Validate and decode a serialized waveform view selection object."""
    data = require_dict(raw, field="selection")
    rows = tuple(_parse_row(item) for item in require_list(data.get("rows"), field="rows"))
    groups = tuple(
        view_url.ViewGroup(
            _require_utf8(require_str(g, "name"), "group.name"),
            tuple(_parse_row(r) for r in require_list(g.get("rows"), field="rows")),
        )
        for g in (
            require_dict(x, field="group")
            for x in require_list(data.get("groups"), field="groups")
        )
    )
    markers = tuple(
        view_url.ViewMarker(
            _require_utf8(require_str(m, "name"), "marker.name"),
            view_url.parse_cursor(require_str(m, "tick"), "marker"),
        )
        for m in (
            require_dict(x, field="marker")
            for x in require_list(data.get("markers"), field="markers")
        )
    )
    raw_bracket = data.get("bracket")
    bracket = (
        view_url.ViewBracket(
            view_url.parse_cursor(
                require_str(b := require_dict(raw_bracket, field="bracket"), "start"), "bracket"
            ),
            view_url.parse_cursor(require_str(b, "end"), "bracket"),
        )
        if raw_bracket is not None
        else None
    )
    raw_cursor = require_opt_str(data, "cursor")
    return view_url.ViewSelection(
        _require_utf8(require_str(data, "worktree"), "worktree"),
        _require_utf8(require_str(data, "trace"), "trace"),
        rows,
        view_url.parse_cursor(require_str(data, "start"), "start"),
        view_url.parse_cursor(require_str(data, "end"), "end"),
        groups=groups,
        markers=markers,
        bracket=bracket,
        cursor=view_url.parse_cursor(raw_cursor, "cursor") if raw_cursor is not None else None,
    )


def _prune_stale(views_dir: Path, *, keep: str) -> None:
    for candidate in views_dir.glob("*.json"):
        if candidate.name == keep:
            continue
        try:
            raw: object = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        trace = (as_dict(raw) or {}).get("trace")
        if not isinstance(trace, str) or not trace:
            continue
        try:
            Path(trace).stat()
        except (FileNotFoundError, NotADirectoryError):
            with contextlib.suppress(OSError):
                unlink_file(candidate, missing_ok=True)
        except (ValueError, RuntimeError, OSError):
            continue


def write_view_record(worktree: Path, selection: view_url.ViewSelection) -> ViewRecord:
    """Validate and atomically publish a view record for *worktree*, then prune stale records."""
    views_dir = _views_dir(worktree, create=True)
    if views_dir is None:
        raise ViewRecordError("worktree has no Booley Directory for view records")
    if len(selection.all_rows) > MAX_VIEW_ROWS:
        raise ViewRecordLimitError(f"row: at most {MAX_VIEW_ROWS} rows per view record")
    sel_wt, trace_path = Path(selection.worktree), Path(selection.trace)
    if not sel_wt.is_absolute() or sel_wt.resolve() != worktree.resolve():
        raise ViewRecordError("selection worktree must match the target worktree")
    if not trace_path.is_absolute():
        raise ViewRecordError("trace must be an absolute path")
    try:
        st = trace_path.stat()
    except (OSError, ValueError) as exc:
        raise ViewRecordError(f"trace could not be read: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ViewRecordError("trace must be a regular file")
    record_id = secrets.token_hex(16)
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "id": record_id,
        "worktree": selection.worktree,
        "trace": selection.trace,
        "trace_size": st.st_size,
        "trace_mtime_ns": st.st_mtime_ns,
        "selection": selection_payload(selection),
    }
    atomic_write_json(views_dir / f"{record_id}.json", payload)
    _prune_stale(views_dir, keep=f"{record_id}.json")
    return ViewRecord(record_id, selection, st.st_size, st.st_mtime_ns)


def build_view_link(
    worktree: Path, selection: view_url.ViewSelection, *, origin: str, force_record: bool = False
) -> ViewLink:
    """Return an inline ``/waveform?...`` link, or write a fresh view record when long or forced."""
    if len(selection.all_rows) > MAX_VIEW_ROWS:
        raise ViewRecordLimitError(f"row: at most {MAX_VIEW_ROWS} rows per view")
    target = view_url.view_url(selection)
    if not force_record and len(origin + target) <= view_url.MAX_INLINE_URL_LENGTH:
        return ViewLink(target)
    record = write_view_record(worktree, selection)
    return ViewLink(record.url, record.record_id)


def load_view_record(worktree: Path, record_id: str) -> ViewRecord:
    """Load and validate *record_id* from *worktree*'s own view-record directory."""
    if not view_url.is_valid_record_id(record_id) or (views_dir := _views_dir(worktree)) is None:
        raise ViewRecordNotFoundError("view record not found")
    try:
        raw: object = json.loads((views_dir / f"{record_id}.json").read_text(encoding="utf-8"))
        doc = require_dict(raw, field="record")
        wt_str, trace_str = require_str(doc, "worktree"), require_str(doc, "trace")
        trace_size = require_int(doc.get("trace_size"), field="trace_size")
        trace_mtime_ns = require_int(doc.get("trace_mtime_ns"), field="trace_mtime_ns")
        selection = parse_selection(doc.get("selection"))
        valid = (
            require_int(doc.get("schema_version"), field="schema_version") == SCHEMA_VERSION
            and require_str(doc, "id") == record_id
            and Path(wt_str).resolve() == worktree.resolve()
            and trace_size >= 0
            and selection.worktree == wt_str
            and selection.trace == trace_str
        )
    except (BoundaryError, view_url.ViewUrlError, OSError, ValueError, RuntimeError) as exc:
        raise ViewRecordNotFoundError("view record not found") from exc
    if not valid:
        raise ViewRecordNotFoundError("view record not found")
    if len(selection.all_rows) > MAX_VIEW_ROWS:
        raise ViewRecordLimitError(f"row: at most {MAX_VIEW_ROWS} rows per request")
    return ViewRecord(record_id, selection, trace_size, trace_mtime_ns)


def named_traces(worktree: Path) -> frozenset[Path]:
    """Resolved trace paths named by *worktree*'s own view records."""
    views_dir = _views_dir(worktree)
    if views_dir is None or not views_dir.is_dir():
        return frozenset()
    wt_resolved = worktree.resolve()
    named: set[Path] = set()
    for candidate in views_dir.glob("*.json"):
        try:
            doc = require_dict(json.loads(candidate.read_text(encoding="utf-8")), field="record")
            if require_int(doc.get("schema_version"), field="schema_version") != SCHEMA_VERSION:
                continue
            wt_str = require_str(doc, "worktree")
            trace_str = require_str(doc, "trace")
            if Path(wt_str).resolve() == wt_resolved and Path(trace_str).is_absolute():
                named.add(Path(trace_str).resolve())
        except (BoundaryError, OSError, RuntimeError, ValueError):
            continue
    return frozenset(named)


def trace_changed(record: ViewRecord, resolved_trace: Path) -> bool:
    """Whether *resolved_trace*'s size or modification time differs from *record*'s snapshot."""
    st = resolved_trace.stat()
    return (st.st_size, st.st_mtime_ns) != (record.trace_size, record.trace_mtime_ns)
