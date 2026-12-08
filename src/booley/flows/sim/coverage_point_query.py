"""The bounded Coverage Point query interface and the opener for persisted records.

The Coverage Analyst's evidence tool and ``booley coverage uncovered`` both read
points through this interface, so they never disagree about what "covered" means.
"""

from __future__ import annotations

from pathlib import Path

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
    coverage_point_detail,
    coverage_point_line,
    validate_point_query_filters,
    validate_query_int_range,
    validate_query_point_ids,
)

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
    "ZeroPointSourcesPage",
    "build_source_excerpt",
    "coverage_point_detail",
    "coverage_point_line",
    "open_coverage_point_query",
    "validate_point_query_filters",
    "validate_query_int_range",
    "validate_query_point_ids",
]


def open_coverage_point_query(path: Path) -> CoveragePointQuery:
    """Open one persisted Coverage Record through validated canonical SQLite reads."""
    from .coverage_analysis_input import open_coverage_record_query

    return open_coverage_record_query(path)
