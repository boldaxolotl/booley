"""The one rule for which Coverage Points are uncovered, and the point filters.

The Coverage Analyst's evidence tool and ``booley coverage uncovered`` both read
points through this module, so they never disagree about what "covered" means.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Literal, Protocol, Self, TypeAlias, cast

from booley.core.boundary import BoundaryError, require_int

from . import coverage_record as _cr
from .coverage_analysis_input import CoverageSourceClosure, read_coverage_record
from .coverage_json import FrozenJson
from .coverage_record import CoveragePoint, CoverageRecord
from .coverage_record_store import CoverageRecordSummary
from .coverage_source_gaps import source_gap_paths

CoveragePointOrder: TypeAlias = Literal["id", "listing"]
SourceAccess: TypeAlias = Literal["verified", "report_only"]
_ExcType: TypeAlias = type[BaseException] | None
_Exc: TypeAlias = BaseException | None
_Tb: TypeAlias = TracebackType | None
_FilterKey: TypeAlias = tuple[str | None, str | None, bool | None, str | None, CoveragePointOrder]
_Overview: TypeAlias = tuple[Mapping[str, int], Mapping[str, int], tuple[tuple[str, int], ...]]
_PointIndex: TypeAlias = "tuple[tuple[IndexedCoveragePoint, ...], dict[str, IndexedCoveragePoint]]"


class CoveragePointQueryError(ValueError):
    """A Coverage Point query argument, lifecycle state, or verified source lookup is invalid."""


@dataclass(frozen=True)
class CoveragePointQueryContract:
    """Shared bounded views, dispositions, query limits, and byte budgets (ADR 0063)."""

    views: tuple[str, ...] = ("overview", "points", "source", "zero_point_sources")
    dispositions: tuple[str, ...] = ("eligible", "waived", "unscored")
    max_point_limit: int = 100
    max_source_points: int = 10
    max_context_lines: int = 20
    max_response_bytes: int = 64 * 1024
    default_total_budget_bytes: int = 384 * 1024


COVERAGE_POINT_QUERY_CONTRACT = CoveragePointQueryContract()
_C = COVERAGE_POINT_QUERY_CONTRACT


@dataclass(frozen=True)
class CoverageRecordMetadata:
    """Non-point header, provenance, rollup, and finding facts of one Coverage Record."""

    coverage_record_id: str
    invocation: Mapping[str, FrozenJson]
    target: _cr.CoverageTarget
    collector: _cr.CoverageCollector
    build: Mapping[str, FrozenJson]
    coverage_window: Mapping[str, FrozenJson]
    fingerprints: Mapping[str, FrozenJson]
    source_closure: Mapping[str, FrozenJson]
    declared_tests: tuple[str, ...]
    selected_tests: tuple[str, ...]
    runs: tuple[_cr.CoverageRun, ...]
    artifacts: tuple[_cr.CoverageArtifact, ...]
    normalization: Mapping[str, FrozenJson]
    rollups: tuple[_cr.CoverageRollup, ...]
    collection: Mapping[str, FrozenJson]
    findings: tuple[_cr.CoverageFinding, ...]
    evaluation: Mapping[str, FrozenJson]
    total_points: int
    summary: CoverageRecordSummary | None = None


@dataclass(frozen=True)
class ZeroPointSourcesPage:
    total_sources: int
    paths: tuple[str, ...]
    offset: int
    has_more: bool


@dataclass(frozen=True)
class CoveragePointOverview:
    point_counts: Mapping[str, int]
    uncovered_eligible_by_metric: Mapping[str, int]
    uncovered_eligible_by_source: tuple[tuple[str, int], ...]
    uncovered_source_groups_omitted: int
    zero_point_sources: ZeroPointSourcesPage


@dataclass(frozen=True)
class IndexedCoveragePoint:
    ordinal: int
    point: CoveragePoint


@dataclass(frozen=True)
class CoveragePointPage:
    matched_points: int
    items: tuple[IndexedCoveragePoint, ...]
    offset: int
    has_more: bool


@dataclass(frozen=True)
class CoverageSourceExcerpt:
    ordinal: int
    point_id: str
    path: str
    sha256: str | None
    start_line: int
    end_line: int
    text: str
    source_lines_sha256: str | None


@dataclass(frozen=True)
class CoverageSourceView:
    source_access: SourceAccess
    excerpts: tuple[CoverageSourceExcerpt, ...]


class CoveragePointQuery(Protocol):
    """Bounded query interface over one validated Coverage Record."""

    @property
    def metadata(self) -> CoverageRecordMetadata: ...
    def overview(
        self, *, max_source_groups: int = 100, gap_preview: int = 50
    ) -> CoveragePointOverview: ...
    def points(
        self,
        *,
        metric: str | None = None,
        source: str | None = None,
        covered: bool | None = None,
        disposition: str | None = None,
        point_ids: Sequence[str] | None = None,
        order: CoveragePointOrder = "id",
        offset: int = 0,
        limit: int = 50,
    ) -> CoveragePointPage: ...
    def source(
        self,
        point_ids: Sequence[str],
        sources: CoverageSourceClosure | None,
        *,
        context_lines: int = 8,
    ) -> CoverageSourceView: ...
    def zero_point_sources(self, *, offset: int = 0, limit: int = 50) -> ZeroPointSourcesPage: ...
    def close(self) -> None: ...
    def __enter__(self) -> Self: ...
    def __exit__(self, exc_type: _ExcType, exc: _Exc, tb: _Tb) -> None: ...


def coverage_point_covered(point: CoveragePoint) -> bool:
    """A point is covered when any Test Run hit it."""
    return sum(point.hits_by_run.values()) > 0


def coverage_point_matches(
    point: CoveragePoint,
    *,
    metric: str | None = None,
    source: str | None = None,
    covered: bool | None = None,
    disposition: str | None = None,
) -> bool:
    """Exact match on every filter that is not ``None``."""
    return (
        (metric is None or point.identity.metric == metric)
        and (source is None or point.identity.source == source)
        and (covered is None or coverage_point_covered(point) is covered)
        and (disposition is None or point.disposition["kind"] == disposition)
    )


@dataclass(frozen=True)
class UncoveredPoints:
    """Eligible never-hit points, in listing order, and the waived ones left out."""

    points: tuple[CoveragePoint, ...]
    waived_omitted: int


def uncovered_points(
    points: Iterable[CoveragePoint], *, metric: str | None = None, source: str | None = None
) -> UncoveredPoints:
    """Select eligible never-hit points sorted by source, line, then metric.

    Hierarchy, detail, and point id break ties so the order is deterministic.
    ``waived_omitted`` counts the waived never-hit points the same filters match:
    the ones the listing would otherwise have shown.
    """
    eligible: list[CoveragePoint] = []
    waived_omitted = 0
    for point in points:
        if not coverage_point_matches(point, metric=metric, source=source, covered=False):
            continue
        if point.disposition["kind"] == "eligible":
            eligible.append(point)
        elif point.disposition["kind"] == "waived":
            waived_omitted += 1
    eligible.sort(key=_listing_order)
    return UncoveredPoints(points=tuple(eligible), waived_omitted=waived_omitted)


def coverage_point_detail(point: CoveragePoint) -> str:
    """The point's subject value as text, such as ``if``, ``wr_ptr[2]:1->0`` or ``0``.

    A valid point's subject always has at least one entry, but its value may be
    empty; ``-`` stands in so a listing line keeps all four columns.
    """
    return str(next(iter(point.identity.subject.values()))) or "-"


def coverage_point_line(point: CoveragePoint) -> int:
    """The first source line of a point; a loaded Coverage Record guarantees it is an integer."""
    start = point.identity.location["start"]
    assert isinstance(start, Mapping)
    line = start["line"]
    assert isinstance(line, int)
    return line


def _listing_order(point: CoveragePoint) -> tuple[str, int, str, str, str, str]:
    identity = point.identity
    return (
        identity.source,
        coverage_point_line(point),
        identity.metric,
        identity.hierarchy,
        coverage_point_detail(point),
        point.id,
    )


def _require_int_range(value: object, field: str, minimum: int, maximum: int | None = None) -> int:
    try:
        n = require_int(value, field=field)
    except BoundaryError as exc:
        raise CoveragePointQueryError(str(exc)) from exc
    if n < minimum or (maximum is not None and n > maximum):
        raise CoveragePointQueryError(f"{field} out of range")
    return n


def _require_point_ids(value: object, *, minimum: int, maximum: int) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, bytearray, memoryview)) or not isinstance(value, Sequence):
        raise CoveragePointQueryError("point_ids must be a sequence of strings")
    items = cast(Sequence[object], value)
    strings = tuple(item for item in items if isinstance(item, str))
    if not minimum <= len(items) <= maximum or len(strings) != len(items):
        raise CoveragePointQueryError(f"point_ids must contain {minimum}..{maximum} strings")
    return strings


def _validate_point_filters(
    metric: object, source: object, covered: object, disposition: object, order: object
) -> None:
    if not all(v is None or isinstance(v, str) for v in (metric, source)):
        raise CoveragePointQueryError("metric and source must be strings or None")
    if covered is not None and not isinstance(covered, bool):
        raise CoveragePointQueryError("covered must be a boolean or None")
    if disposition is not None and disposition not in _C.dispositions:
        raise CoveragePointQueryError("disposition must be eligible, waived, or unscored")
    if order not in ("id", "listing"):
        raise CoveragePointQueryError("order must be 'id' or 'listing'")


def _compute_overview(points: Sequence[CoveragePoint]) -> _Overview:
    dispositions, metrics, sources = Counter[str](), Counter[str](), Counter[str]()
    for point in points:
        dispositions[str(point.disposition["kind"])] += 1
        if coverage_point_matches(point, covered=False, disposition="eligible"):
            metrics[point.identity.metric] += 1
            sources[point.identity.source] += 1
    return (
        MappingProxyType(dict(sorted(dispositions.items()))),
        MappingProxyType(dict(sorted(metrics.items()))),
        tuple(sorted(sources.items(), key=lambda item: (-item[1], item[0]))),
    )


def _source_excerpt(
    by_id: Mapping[str, IndexedCoveragePoint], pid: str, sources: CoverageSourceClosure, ctx: int
) -> CoverageSourceExcerpt:
    if (indexed := by_id.get(pid)) is None:
        raise CoveragePointQueryError(f"Unknown Coverage Point: {pid}")
    point = indexed.point
    entry = sources.files.get(point.identity.source)
    if not isinstance(entry, Mapping) or not isinstance(raw_text := entry.get("text"), str):
        raise CoveragePointQueryError(f"Verified source unavailable for Coverage Point: {pid}")
    end = point.identity.location["end"]
    assert isinstance(end, Mapping) and isinstance(end["line"], int)
    parts = raw_text.split("\n")
    lines = [f"{p}\n" for p in parts[:-1]] + ([parts[-1]] if parts[-1] else [])
    start_line, end_line = coverage_point_line(point), end["line"]
    if not 1 <= start_line <= end_line <= len(lines):
        raise CoveragePointQueryError(f"Verified source lines out of range: {pid}")
    first, last = max(1, start_line - ctx), min(len(lines), end_line + ctx)
    sha = entry.get("sha256")
    return CoverageSourceExcerpt(
        indexed.ordinal,
        pid,
        point.identity.source,
        sha if isinstance(sha, str) else None,
        first,
        last,
        "".join(lines[first - 1 : last]),
        sources.point_source_lines_sha256(point),
    )


def _filter_items(
    items: Iterable[IndexedCoveragePoint], key: _FilterKey, *, already_id_sorted: bool
) -> tuple[IndexedCoveragePoint, ...]:
    metric, source, covered, disposition, order = key
    matched = [
        i
        for i in items
        if coverage_point_matches(
            i.point, metric=metric, source=source, covered=covered, disposition=disposition
        )
    ]
    if order == "listing":
        matched.sort(key=lambda i: _listing_order(i.point))
    elif not already_id_sorted:
        matched.sort(key=lambda i: i.ordinal)
    return tuple(matched)


class StoreCoveragePointQuery:
    """Bounded Coverage Point query backed by one validated in-memory Coverage Record."""

    def __init__(
        self, coverage_record: CoverageRecord, *, summary: CoverageRecordSummary | None = None
    ) -> None:
        r = coverage_record
        self._coverage_record: CoverageRecord | None = r
        self._metadata = CoverageRecordMetadata(
            r.coverage_record_id,
            r.invocation,
            r.target,
            r.collector,
            r.build,
            r.coverage_window,
            r.fingerprints,
            r.source_closure,
            r.declared_tests,
            r.selected_tests,
            r.runs,
            r.artifacts,
            r.normalization,
            r.rollups,
            r.collection,
            r.findings,
            r.evaluation,
            len(r.points),
            summary,
        )
        self._overview_cache: _Overview | None = None
        self._gap_paths: tuple[str, ...] | None = None
        self._index: _PointIndex | None = None
        self._filter_cache: tuple[_FilterKey, tuple[IndexedCoveragePoint, ...]] | None = None

    @property
    def metadata(self) -> CoverageRecordMetadata:
        return self._metadata

    def close(self) -> None:
        self._coverage_record = self._overview_cache = self._gap_paths = None
        self._index = self._filter_cache = None

    def __enter__(self) -> Self:
        self._require_open()
        return self

    def __exit__(self, exc_type: _ExcType, exc: _Exc, tb: _Tb) -> None:
        self.close()

    def overview(
        self, *, max_source_groups: int = 100, gap_preview: int = 50
    ) -> CoveragePointOverview:
        record = self._require_open()
        limit = _require_int_range(max_source_groups, "max_source_groups", 0, _C.max_point_limit)
        preview = _require_int_range(gap_preview, "gap_preview", 0, _C.max_point_limit)
        if self._overview_cache is None:
            self._overview_cache = _compute_overview(record.points)
        counts, metrics, all_sources = self._overview_cache
        groups = all_sources[:limit]
        gaps = self.zero_point_sources(offset=0, limit=preview)
        return CoveragePointOverview(counts, metrics, groups, len(all_sources) - len(groups), gaps)

    def points(
        self,
        *,
        metric: str | None = None,
        source: str | None = None,
        covered: bool | None = None,
        disposition: str | None = None,
        point_ids: Sequence[str] | None = None,
        order: CoveragePointOrder = "id",
        offset: int = 0,
        limit: int = 50,
    ) -> CoveragePointPage:
        self._require_open()
        _validate_point_filters(metric, source, covered, disposition, order)
        start = _require_int_range(offset, "offset", 0)
        page_limit = _require_int_range(limit, "limit", 0, _C.max_point_limit)
        key: _FilterKey = (metric, source, covered, disposition, order)
        if point_ids is not None:
            ids = _require_point_ids(point_ids, minimum=0, maximum=_C.max_point_limit)
            if not ids:
                return CoveragePointPage(0, (), start, False)
            by_id = self._ensure_point_index()[1]
            picked = (item for pid in dict.fromkeys(ids) if (item := by_id.get(pid)) is not None)
            selected = _filter_items(picked, key, already_id_sorted=False)
        elif key == (None, None, None, None, "id"):
            selected = self._ensure_point_index()[0]
        else:
            if self._filter_cache is None or self._filter_cache[0] != key:
                indexed = self._ensure_point_index()[0]
                self._filter_cache = (key, _filter_items(indexed, key, already_id_sorted=True))
            selected = self._filter_cache[1]
        items = selected[start : start + page_limit]
        return CoveragePointPage(len(selected), items, start, (start + len(items)) < len(selected))

    def source(
        self,
        point_ids: Sequence[str],
        sources: CoverageSourceClosure | None,
        *,
        context_lines: int = 8,
    ) -> CoverageSourceView:
        self._require_open()
        ids = _require_point_ids(point_ids, minimum=1, maximum=_C.max_source_points)
        ctx = _require_int_range(context_lines, "context_lines", 0, _C.max_context_lines)
        if sources is None:
            return CoverageSourceView("report_only", ())
        if sources.target_identity != self._metadata.target.identity:
            raise CoveragePointQueryError("Verified source closure target identity mismatch")
        by_id = self._ensure_point_index()[1]
        return CoverageSourceView(
            "verified", tuple(_source_excerpt(by_id, pid, sources, ctx) for pid in ids)
        )

    def zero_point_sources(self, *, offset: int = 0, limit: int = 50) -> ZeroPointSourcesPage:
        record = self._require_open()
        start = _require_int_range(offset, "offset", 0)
        page_limit = _require_int_range(limit, "limit", 0, _C.max_point_limit)
        if self._gap_paths is None:
            self._gap_paths = source_gap_paths(record)
        paths = self._gap_paths[start : start + page_limit]
        total = len(self._gap_paths)
        return ZeroPointSourcesPage(total, paths, start, start + len(paths) < total)

    def _require_open(self) -> CoverageRecord:
        if self._coverage_record is None:
            raise CoveragePointQueryError("Coverage Point query is closed")
        return self._coverage_record

    def _ensure_point_index(self) -> _PointIndex:
        if self._index is None:
            ordered = sorted(self._require_open().points, key=lambda point: point.id)
            indexed = tuple(IndexedCoveragePoint(i, p) for i, p in enumerate(ordered, start=1))
            self._index = (indexed, {item.point.id: item for item in indexed})
        return self._index


def open_coverage_point_query(path: Path) -> CoveragePointQuery:
    """Open one persisted Coverage Record through validated canonical reads."""
    loaded = read_coverage_record(path)
    return StoreCoveragePointQuery(loaded.coverage_record, summary=loaded.summary)


def coverage_point_query_from_record(
    coverage_record: CoverageRecord, *, summary: CoverageRecordSummary | None = None
) -> CoveragePointQuery:
    """Wrap one in-memory Coverage Record behind the bounded query interface."""
    return StoreCoveragePointQuery(coverage_record, summary=summary)
