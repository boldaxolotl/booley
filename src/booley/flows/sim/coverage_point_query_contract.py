"""Bounded Coverage Point query contract, types, and argument validators."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Literal, Protocol, Self, TypeAlias, cast, get_args

from booley.core.boundary import BoundaryError, require_int

from . import coverage_record as _cr
from .coverage_json import FrozenJson
from .coverage_record import CoveragePoint
from .coverage_record_types import CoverageRecordSummary, CoverageSourceClosure

CoveragePointOrder: TypeAlias = Literal["id", "listing"]
CoverageView: TypeAlias = Literal["overview", "points", "source", "zero_point_sources"]
CoverageDisposition: TypeAlias = Literal["eligible", "waived", "unscored"]
SourceAccess: TypeAlias = Literal["verified", "report_only"]
_ExcType: TypeAlias = type[BaseException] | None
_Exc: TypeAlias = BaseException | None
_Tb: TypeAlias = TracebackType | None


class CoveragePointQueryError(ValueError):
    """A Coverage Point query argument, lifecycle state, or verified source lookup is invalid."""


@dataclass(frozen=True)
class CoveragePointQueryContract:
    """Shared bounded views, dispositions, query limits, and byte budgets (ADR 0063)."""

    views: tuple[str, ...] = get_args(CoverageView)
    dispositions: tuple[str, ...] = get_args(CoverageDisposition)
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

    @classmethod
    def from_record(
        cls, record: _cr.CoverageRecord, total_points: int, summary: CoverageRecordSummary | None
    ) -> Self:
        """Take every non-point fact from ``record``."""
        return cls(
            record.coverage_record_id,
            record.invocation,
            record.target,
            record.collector,
            record.build,
            record.coverage_window,
            record.fingerprints,
            record.source_closure,
            record.declared_tests,
            record.selected_tests,
            record.runs,
            record.artifacts,
            record.normalization,
            record.rollups,
            record.collection,
            record.findings,
            record.evaluation,
            total_points,
            summary,
        )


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


def validate_query_int_range(
    value: object, field: str, minimum: int, maximum: int | None = None
) -> int:
    try:
        n = require_int(value, field=field)
    except BoundaryError as exc:
        raise CoveragePointQueryError(str(exc)) from exc
    if n < minimum or (maximum is not None and n > maximum):
        raise CoveragePointQueryError(f"{field} out of range")
    return n


def validate_query_point_ids(value: object, *, minimum: int, maximum: int) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, bytearray, memoryview)) or not isinstance(value, Sequence):
        raise CoveragePointQueryError("point_ids must be a sequence of strings")
    items = cast(Sequence[object], value)
    strings = tuple(item for item in items if isinstance(item, str))
    if not minimum <= len(items) <= maximum or len(strings) != len(items):
        raise CoveragePointQueryError(f"point_ids must contain {minimum}..{maximum} strings")
    return strings


def validate_point_query_filters(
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


def build_source_excerpt(
    indexed: IndexedCoveragePoint, sources: CoverageSourceClosure, context_lines: int
) -> CoverageSourceExcerpt:
    point = indexed.point
    pid = point.id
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
    first, last = max(1, start_line - context_lines), min(len(lines), end_line + context_lines)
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
