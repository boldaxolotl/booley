"""The one rule for which Coverage Points are uncovered, and the point filters.

The Coverage Analyst's evidence tool and ``booley coverage uncovered`` both read
points through this module, so they never disagree about what "covered" means.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Self, TypeAlias

from .coverage_point_query_contract import (
    COVERAGE_POINT_QUERY_CONTRACT,
    CoveragePointOrder,
    CoveragePointOverview,
    CoveragePointPage,
    CoveragePointQuery,
    CoveragePointQueryContract,
    CoveragePointQueryError,
    CoverageRecordMetadata,
    CoverageSourceExcerpt,
    CoverageSourceView,
    IndexedCoveragePoint,
    SourceAccess,
    ZeroPointSourcesPage,
    build_source_excerpt,
    coverage_point_covered,
    coverage_point_detail,
    coverage_point_line,
    coverage_point_matches,
    validate_point_query_filters,
    validate_query_int_range,
    validate_query_point_ids,
)
from .coverage_record import CoveragePoint, CoverageRecord
from .coverage_record_types import CoverageRecordSummary, CoverageSourceClosure
from .coverage_source_gaps import source_gap_paths

__all__ = [
    "COVERAGE_POINT_QUERY_CONTRACT",
    "CoveragePointOrder",
    "CoveragePointOverview",
    "CoveragePointPage",
    "CoveragePointQuery",
    "CoveragePointQueryContract",
    "CoveragePointQueryError",
    "CoverageRecordMetadata",
    "CoverageSourceExcerpt",
    "CoverageSourceView",
    "IndexedCoveragePoint",
    "SourceAccess",
    "StoreCoveragePointQuery",
    "ZeroPointSourcesPage",
    "build_source_excerpt",
    "coverage_point_covered",
    "coverage_point_detail",
    "coverage_point_line",
    "coverage_point_matches",
    "coverage_point_query_from_record",
    "open_coverage_point_query",
    "validate_point_query_filters",
    "validate_query_int_range",
    "validate_query_point_ids",
]

_C = COVERAGE_POINT_QUERY_CONTRACT
_FilterKey: TypeAlias = tuple[str | None, str | None, bool | None, str | None, CoveragePointOrder]
_Overview: TypeAlias = tuple[Mapping[str, int], Mapping[str, int], tuple[tuple[str, int], ...]]
_PointIndex: TypeAlias = "tuple[tuple[IndexedCoveragePoint, ...], dict[str, IndexedCoveragePoint]]"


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
    return build_source_excerpt(indexed, sources, ctx)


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

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def overview(
        self, *, max_source_groups: int = 100, gap_preview: int = 50
    ) -> CoveragePointOverview:
        record = self._require_open()
        limit = validate_query_int_range(
            max_source_groups, "max_source_groups", 0, _C.max_point_limit
        )
        preview = validate_query_int_range(gap_preview, "gap_preview", 0, _C.max_point_limit)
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
        validate_point_query_filters(metric, source, covered, disposition, order)
        start = validate_query_int_range(offset, "offset", 0)
        page_limit = validate_query_int_range(limit, "limit", 0, _C.max_point_limit)
        key: _FilterKey = (metric, source, covered, disposition, order)
        if point_ids is not None:
            ids = validate_query_point_ids(point_ids, minimum=0, maximum=_C.max_point_limit)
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
        ids = validate_query_point_ids(point_ids, minimum=1, maximum=_C.max_source_points)
        ctx = validate_query_int_range(context_lines, "context_lines", 0, _C.max_context_lines)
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
        start = validate_query_int_range(offset, "offset", 0)
        page_limit = validate_query_int_range(limit, "limit", 0, _C.max_point_limit)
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
    """Open one persisted Coverage Record through validated canonical SQLite reads."""
    from .coverage_analysis_input import open_coverage_record_query

    return open_coverage_record_query(path)


def coverage_point_query_from_record(
    coverage_record: CoverageRecord, *, summary: CoverageRecordSummary | None = None
) -> CoveragePointQuery:
    """Wrap one in-memory Coverage Record behind the bounded query interface."""
    return StoreCoveragePointQuery(coverage_record, summary=summary)
