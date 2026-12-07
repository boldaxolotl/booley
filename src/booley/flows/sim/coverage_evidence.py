"""Bounded model-facing evidence views over one validated Coverage Record."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import cast

from booley.core.boundary import (
    BoundaryError,
    require_bool,
    require_dict,
    require_int,
    require_list,
    require_opt_str,
    require_str,
)
from booley.flows.sim.coverage_json import coverage_mapping_document

from .coverage_analysis_input import CoverageSourceClosure
from .coverage_json import FrozenJson, freeze_coverage_mapping
from .coverage_point_query import (
    COVERAGE_POINT_QUERY_CONTRACT,
    CoveragePointQuery,
    CoveragePointQueryError,
    CoverageRecordMetadata,
    IndexedCoveragePoint,
    coverage_point_query_from_record,
)
from .coverage_record import (
    CoverageFinding,
    CoveragePoint,
    CoverageRecord,
    CoverageRollup,
    decode_coverage_point_id,
    encode_coverage_point,
)

#: The largest Coverage Record one Analyst evidence session indexes.
MAX_POINTS = 1_000_000
MAX_RESPONSE_BYTES = COVERAGE_POINT_QUERY_CONTRACT.max_response_bytes
DEFAULT_TOTAL_BUDGET_BYTES = COVERAGE_POINT_QUERY_CONTRACT.default_total_budget_bytes
MAX_POINT_LIMIT = COVERAGE_POINT_QUERY_CONTRACT.max_point_limit
MAX_SOURCE_POINTS = COVERAGE_POINT_QUERY_CONTRACT.max_source_points
MAX_CONTEXT_LINES = COVERAGE_POINT_QUERY_CONTRACT.max_context_lines
COVERAGE_POINT_REFERENCE_PATTERN = r"^point:[1-9][0-9]*$"


@dataclass(frozen=True)
class CoverageEvidenceAudit:
    """Validated result of one model-facing evidence session."""

    analysis_scope: Mapping[str, FrozenJson]
    point_references: Mapping[str, str]
    terminal_error: str | None
    budget_exhausted: bool


class CoverageEvidenceError(ValueError):
    """A query cannot be answered safely from the active Coverage Record."""


def is_coverage_point_reference(value: object) -> bool:
    """Return whether a value is one canonical model-facing point handle."""
    return (
        isinstance(value, str)
        and re.fullmatch(COVERAGE_POINT_REFERENCE_PATTERN, value) is not None
    )


def decode_coverage_evidence_audit(value: object) -> CoverageEvidenceAudit:
    """Validate a persisted evidence audit before it authorizes model references."""
    document = require_dict(value, field="coverage evidence audit")
    fields = {
        "total_points",
        "points_retrieved",
        "point_ids",
        "point_references",
        "evidence_bytes_delivered",
        "evidence_budget_bytes",
        "budget_exhausted",
        "queries",
    }
    unknown = set(document) - fields - {"terminal_error"}
    if unknown:
        raise BoundaryError(f"coverage evidence audit has unknown fields: {sorted(unknown)}")
    terminal_error = _audit_terminal_error(document)
    budget_exhausted = require_bool(document, "budget_exhausted")
    if not (set(document) & (fields - {"budget_exhausted"})):
        return CoverageEvidenceAudit({}, {}, terminal_error, budget_exhausted)
    if not fields <= set(document):
        missing = sorted(fields - set(document))
        raise BoundaryError(f"coverage evidence audit is missing fields: {missing}")
    return _decode_complete_audit(document, terminal_error, budget_exhausted)


def _audit_terminal_error(document: Mapping[str, object]) -> str | None:
    if "terminal_error" not in document:
        return None
    return require_str(document, "terminal_error")


def _decode_complete_audit(
    document: Mapping[str, object], terminal_error: str | None, budget_exhausted: bool
) -> CoverageEvidenceAudit:
    total_points = _audit_count(document.get("total_points"), "total_points")
    points_retrieved = _audit_count(document.get("points_retrieved"), "points_retrieved")
    point_ids = _audit_point_ids(document.get("point_ids"), "point_ids")
    references = _audit_references(document.get("point_references"), set(point_ids))
    queries, queried_ids = _audit_queries(document.get("queries"))
    delivered_bytes = _audit_count(
        document.get("evidence_bytes_delivered"), "evidence_bytes_delivered"
    )
    budget_bytes = _audit_count(document.get("evidence_budget_bytes"), "evidence_budget_bytes")
    if points_retrieved != len(set(point_ids)) or set(point_ids) != queried_ids:
        raise BoundaryError("coverage evidence audit point counts disagree with its queries")
    if points_retrieved > total_points or delivered_bytes > budget_bytes or budget_bytes == 0:
        raise BoundaryError("coverage evidence audit counts are inconsistent")
    scope = {
        "total_points": total_points,
        "points_retrieved": points_retrieved,
        "point_ids": point_ids,
        "evidence_bytes_delivered": delivered_bytes,
        "evidence_budget_bytes": budget_bytes,
        "budget_exhausted": budget_exhausted,
        "queries": queries,
    }
    return CoverageEvidenceAudit(
        freeze_coverage_mapping(scope), references, terminal_error, budget_exhausted
    )


def _audit_count(value: object, field: str) -> int:
    count = require_int(value, field=field)
    if count < 0:
        raise BoundaryError(f"{field} must be non-negative")
    return count


def _audit_point_ids(value: object, field: str) -> list[str]:
    point_ids = require_list(value, field=field)
    if any(decode_coverage_point_id(point_id) is None for point_id in point_ids):
        raise BoundaryError(f"{field} must contain canonical Coverage Point IDs")
    return cast(list[str], point_ids)


def _audit_references(value: object, delivered: set[str]) -> dict[str, str]:
    raw = require_dict(value, field="point_references")
    references: dict[str, str] = {}
    for point_ref, point_id in raw.items():
        if (
            not is_coverage_point_reference(point_ref)
            or decode_coverage_point_id(point_id) is None
        ):
            raise BoundaryError("point_references must map canonical handles to point IDs")
        if point_id not in delivered:
            raise BoundaryError("point_references contains an undelivered Coverage Point")
        references[cast(str, point_ref)] = cast(str, point_id)
    return references


def _audit_queries(value: object) -> tuple[list[dict[str, object]], set[str]]:
    queries = require_list(value, field="queries")
    validated = []
    queried_ids: set[str] = set()
    for index, item in enumerate(queries):
        query = require_dict(item, field=f"queries[{index}]")
        if set(query) != {"view", "returned", "point_ids"}:
            raise BoundaryError(f"queries[{index}] has unexpected fields")
        view = require_str(query, "view")
        if view not in {"overview", "points", "source", "zero_point_sources"}:
            raise BoundaryError(f"queries[{index}].view is invalid")
        returned = _audit_count(query.get("returned"), f"queries[{index}].returned")
        point_ids = _audit_point_ids(query.get("point_ids"), f"queries[{index}].point_ids")
        if (view == "zero_point_sources" and point_ids) or (
            view != "zero_point_sources" and returned != len(point_ids)
        ):
            raise BoundaryError(f"queries[{index}] returned count is inconsistent")
        queried_ids.update(point_ids)
        validated.append({"view": view, "returned": returned, "point_ids": point_ids})
    return validated, queried_ids


@dataclass(frozen=True)
class _ViewResult:
    payload: dict[str, object]
    returned: int
    point_ids: list[str]
    references: dict[str, str]


def _point_ref(ordinal: int) -> str:
    assert ordinal >= 1
    return f"point:{ordinal}"


class CoverageEvidenceSession:
    """Filter, page and audit evidence without exposing Coverage Record storage."""

    def __init__(
        self,
        coverage_record: CoveragePointQuery | CoverageRecord,
        sources: CoverageSourceClosure | None,
        *,
        total_budget_bytes: int = DEFAULT_TOTAL_BUDGET_BYTES,
    ) -> None:
        if total_budget_bytes <= 0:
            raise CoverageEvidenceError("Evidence budget must be positive")
        query = (
            coverage_point_query_from_record(coverage_record)
            if isinstance(coverage_record, CoverageRecord)
            else coverage_record
        )
        total_points = query.metadata.total_points
        if total_points > MAX_POINTS:
            raise CoverageEvidenceError("Coverage Point count exceeds session limit")
        self._query = query
        self._total_points = total_points
        self._sources = sources
        self._delivered_references: dict[str, str] = {}
        self._total_budget_bytes = total_budget_bytes
        self._delivered_bytes = 0
        self._budget_exhausted = False
        self._queries: list[dict[str, object]] = []

    @property
    def delivered_bytes(self) -> int:
        return self._delivered_bytes

    def close(self) -> None:
        """Close the underlying bounded Coverage Point query handle."""
        self._query.close()

    def query(self, value: Mapping[str, object]) -> dict[str, object]:
        """Return one bounded view and charge it to the session evidence budget."""
        try:
            request = require_dict(value)
            view = require_str(request, "view")
            if view == "overview":
                result = self._overview(request)
            elif view == "points":
                result = self._point_page(request)
            elif view == "zero_point_sources":
                result = self._zero_point_sources(request)
            elif view == "source":
                result = self._source_excerpts(request)
            else:
                raise CoverageEvidenceError(
                    "view must be overview, points, source, or zero_point_sources"
                )
        except BoundaryError as exc:
            raise CoverageEvidenceError(f"Malformed evidence query: {exc}") from exc
        except CoveragePointQueryError as exc:
            raise CoverageEvidenceError(str(exc)) from exc
        return self._deliver(view, result)

    def analysis_scope(self) -> dict[str, object]:
        """Describe exactly how much Coverage Record evidence was delivered."""
        point_ids = sorted(
            {
                point_id
                for query in self._queries
                for point_id in cast(list[str], query.get("point_ids", []))
            }
        )
        return {
            "total_points": self._total_points,
            "points_retrieved": len(point_ids),
            "point_ids": point_ids,
            "point_references": dict(sorted(self._delivered_references.items())),
            "evidence_bytes_delivered": self._delivered_bytes,
            "evidence_budget_bytes": self._total_budget_bytes,
            "budget_exhausted": self._budget_exhausted,
            "queries": list(self._queries),
        }

    def _overview(self, request: Mapping[str, object]) -> _ViewResult:
        _closed(request, {"view"})
        overview = self._query.overview(max_source_groups=100, gap_preview=50)
        meta = self._query.metadata
        gaps = overview.zero_point_sources
        payload: dict[str, object] = {
            "rtl_sources_without_points": {
                "total_sources": gaps.total_sources,
                "paths": list(gaps.paths),
                "omitted": max(0, gaps.total_sources - len(gaps.paths)),
                "query": {"view": "zero_point_sources", "limit": 50},
            },
            "coverage_record_id": meta.coverage_record_id,
            "target": {"identity": meta.target.identity, "selector": meta.target.selector},
            "collection": coverage_mapping_document(meta.collection),
            "normalization": {
                "status": meta.normalization["status"],
                "unrecognized_record_count": len(
                    cast(tuple[object, ...], meta.normalization["unrecognized_records"])
                ),
            },
            "evaluation": coverage_mapping_document(meta.evaluation),
            "rollups": [_rollup(rollup) for rollup in meta.rollups],
            "point_counts": dict(sorted(overview.point_counts.items())),
            "uncovered_eligible_by_metric": dict(
                sorted(overview.uncovered_eligible_by_metric.items())
            ),
            "uncovered_eligible_by_source": [
                {"source": source, "points": count}
                for source, count in overview.uncovered_eligible_by_source
            ],
            "uncovered_source_groups_omitted": overview.uncovered_source_groups_omitted,
            "tests": _tests(meta),
            "findings": [_finding(item) for item in meta.findings[:100]],
            "findings_omitted": max(0, len(meta.findings) - 100),
            "source_access": "verified" if self._sources is not None else "report_only",
        }
        return _ViewResult(payload, 0, [], {})

    def _zero_point_sources(self, request: Mapping[str, object]) -> _ViewResult:
        _closed(request, {"view", "limit", "cursor"})
        limit = _bounded_int(request.get("limit", 50), "limit", 1, MAX_POINT_LIMIT)
        offset = _cursor_offset(request)
        page = self._query.zero_point_sources(offset=offset, limit=limit)
        if offset > page.total_sources:
            raise CoverageEvidenceError("Points cursor is outside the result set")
        paths: list[str] = []
        for path in page.paths:
            if _encoded_size({"paths": [*paths, path]}) > MAX_RESPONSE_BYTES - 1024:
                break
            paths.append(path)
        if not paths and offset < page.total_sources:
            raise CoverageEvidenceError("One source path exceeds the response limit")
        end = offset + len(paths)
        payload: dict[str, object] = {
            "total_sources": page.total_sources,
            "paths": paths,
            "next_cursor": _cursor(request, end) if end < page.total_sources else None,
        }
        return _ViewResult(payload, len(paths), [], {})

    def _point_page(self, request: Mapping[str, object]) -> _ViewResult:
        allowed = {
            "view",
            "metric",
            "source",
            "covered",
            "disposition",
            "point_ids",
            "point_refs",
            "cursor",
            "limit",
        }
        _closed(request, allowed)
        _validate_point_filters(request)
        limit = _bounded_int(request.get("limit", 50), "limit", 1, MAX_POINT_LIMIT)
        point_ids = self._query_point_ids(request, MAX_POINT_LIMIT)
        offset = _cursor_offset(request)
        page = self._query.points(
            metric=cast("str | None", request.get("metric")),
            source=cast("str | None", request.get("source")),
            covered=cast("bool | None", request.get("covered")),
            disposition=cast("str | None", request.get("disposition")),
            point_ids=point_ids,
            order="id",
            offset=offset,
            limit=limit,
        )
        if offset > page.matched_points:
            raise CoverageEvidenceError("Points cursor is outside the result set")
        records, audited_ids, references, end = _bounded_records(
            page.items, offset, page.matched_points, self._encode_point
        )
        payload: dict[str, object] = {
            "matched_points": page.matched_points,
            "points": records,
            "next_cursor": _cursor(request, end) if end < page.matched_points else None,
        }
        return _ViewResult(payload, len(records), audited_ids, references)

    def _encode_point(self, item: IndexedCoveragePoint) -> dict[str, object]:
        record = self._with_line_digest(encode_coverage_point(item.point), item.point)
        record.pop("id", None)
        record["point_ref"] = _point_ref(item.ordinal)
        return record

    def _with_line_digest(
        self, record: dict[str, object], point: CoveragePoint
    ) -> dict[str, object]:
        if self._sources is not None:
            digest = self._sources.point_source_lines_sha256(point)
            if digest is not None:
                record["source_lines_sha256"] = digest
        return record

    def _source_excerpts(self, request: Mapping[str, object]) -> _ViewResult:
        _closed(request, {"view", "point_ids", "point_refs", "context_lines"})
        point_ids = self._query_point_ids(request, MAX_SOURCE_POINTS, required=True)
        assert point_ids is not None
        context = _bounded_int(
            request.get("context_lines", 8), "context_lines", 0, MAX_CONTEXT_LINES
        )
        view = self._query.source(point_ids, self._sources, context_lines=context)
        excerpts: list[dict[str, object]] = []
        audited_ids: list[str] = []
        references: dict[str, str] = {}
        for excerpt in view.excerpts:
            ref = _point_ref(excerpt.ordinal)
            item: dict[str, object] = {
                "path": excerpt.path,
                "sha256": excerpt.sha256,
                "start_line": excerpt.start_line,
                "end_line": excerpt.end_line,
                "text": excerpt.text,
                "point_ref": ref,
            }
            if excerpt.source_lines_sha256 is not None:
                item["source_lines_sha256"] = excerpt.source_lines_sha256
            excerpts.append(item)
            audited_ids.append(excerpt.point_id)
            references[ref] = excerpt.point_id
        payload: dict[str, object] = {"source_access": view.source_access, "excerpts": excerpts}
        return _ViewResult(payload, len(excerpts), audited_ids, references)

    def _query_point_ids(
        self, request: Mapping[str, object], maximum: int, *, required: bool = False
    ) -> list[str] | None:
        point_ids = _string_list(request.get("point_ids"), "point_ids", maximum)
        point_refs = _string_list(request.get("point_refs"), "point_refs", maximum)
        if point_ids is not None and point_refs is not None:
            raise CoverageEvidenceError("Use point_ids or point_refs, not both")
        if point_refs is not None:
            return [self._resolve_point_ref(value) for value in point_refs]
        if point_ids is None and required:
            raise CoverageEvidenceError("point_ids or point_refs is required")
        return point_ids

    def _resolve_point_ref(self, point_ref: str) -> str:
        point_id = self._delivered_references.get(point_ref)
        if point_id is None:
            raise CoverageEvidenceError("Unknown Coverage Point reference")
        return point_id

    def _deliver(self, view: str, view_result: _ViewResult) -> dict[str, object]:
        presented = view_result.payload
        encoded = _encoded_size(presented)
        if encoded > MAX_RESPONSE_BYTES and view == "overview":
            presented = _minimal_overview(presented)
            encoded = _encoded_size(presented)
        if encoded > MAX_RESPONSE_BYTES:
            raise CoverageEvidenceError("Evidence response is too large; narrow the query")
        if self._delivered_bytes + encoded > self._total_budget_bytes:
            self._budget_exhausted = True
            return {
                "error": "evidence_budget_exhausted",
                "delivered_bytes": self._delivered_bytes,
                "total_budget_bytes": self._total_budget_bytes,
            }
        self._delivered_bytes += encoded
        self._delivered_references.update(view_result.references)
        self._queries.append(
            {
                "view": view,
                "returned": view_result.returned,
                "point_ids": list(view_result.point_ids),
            }
        )
        return presented


def _closed(value: Mapping[str, object], allowed: set[str]) -> None:
    unknown = set(value) - allowed
    if unknown:
        raise CoverageEvidenceError(f"Unknown evidence query fields: {sorted(unknown)}")


def _bounded_int(value: object, field: str, minimum: int, maximum: int) -> int:
    number = require_int(value, field=field)
    if not minimum <= number <= maximum:
        raise CoverageEvidenceError(f"{field} must be between {minimum} and {maximum}")
    return number


def _string_list(
    value: object, field: str, maximum: int, *, required: bool = False
) -> list[str] | None:
    if value is None and not required:
        return None
    items = require_list(value, field=field)
    if not items or len(items) > maximum or any(not isinstance(item, str) for item in items):
        raise CoverageEvidenceError(f"{field} must contain 1-{maximum} strings")
    return list(items)


def _validate_point_filters(request: Mapping[str, object]) -> None:
    require_opt_str(request, "metric")
    require_opt_str(request, "source")
    disposition = require_opt_str(request, "disposition")
    if disposition is not None and disposition not in {"eligible", "waived", "unscored"}:
        raise CoverageEvidenceError("disposition must be eligible, waived, or unscored")
    if "covered" in request:
        require_bool(request, "covered")


def _query_fingerprint(request: Mapping[str, object]) -> str:
    filters = {key: value for key, value in request.items() if key not in {"cursor", "limit"}}
    raw = json.dumps(filters, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()[:12]


def _cursor(request: Mapping[str, object], offset: int) -> str:
    return f"{_query_fingerprint(request)}:{offset}"


def _cursor_offset(request: Mapping[str, object]) -> int:
    value = request.get("cursor")
    if value is None:
        return 0
    if not isinstance(value, str) or value.count(":") != 1:
        raise CoverageEvidenceError("Malformed points cursor")
    fingerprint, raw_offset = value.split(":")
    if fingerprint != _query_fingerprint(request):
        raise CoverageEvidenceError("Points cursor does not match this query")
    try:
        offset = int(raw_offset)
    except ValueError as exc:
        raise CoverageEvidenceError("Malformed points cursor") from exc
    if offset < 0:
        raise CoverageEvidenceError("Points cursor is outside the result set")
    return offset


def _bounded_records(
    items: Sequence[IndexedCoveragePoint],
    offset: int,
    matched_points: int,
    encode: Callable[[IndexedCoveragePoint], dict[str, object]],
) -> tuple[list[dict[str, object]], list[str], dict[str, str], int]:
    records: list[dict[str, object]] = []
    point_ids: list[str] = []
    references: dict[str, str] = {}
    for item in items:
        value = encode(item)
        if _encoded_size({"points": [*records, value]}) > MAX_RESPONSE_BYTES - 1024:
            break
        records.append(value)
        point_ids.append(item.point.id)
        references[_point_ref(item.ordinal)] = item.point.id
    if not records and offset < matched_points:
        raise CoverageEvidenceError("One Coverage Point exceeds the response limit")
    return records, point_ids, references, offset + len(records)


def _rollup(value: CoverageRollup) -> dict[str, object]:
    return {
        "metric": value.metric,
        "semantics": value.semantics,
        "total_points": value.total_points,
        "eligible_points": value.eligible_points,
        "covered_points": value.covered_points,
        "waived_points": value.waived_points,
        "percent": value.percent,
    }


def _tests(metadata: CoverageRecordMetadata) -> dict[str, object]:
    runs = [
        {
            "id": run.id,
            "test": run.test,
            "test_run": run.test_run,
            "simulation_verdict": run.simulation_verdict,
            "collection": run.collection,
        }
        for run in metadata.runs[:100]
    ]
    return {
        "declared_count": len(metadata.declared_tests),
        "selected_count": len(metadata.selected_tests),
        "runs": runs,
        "runs_omitted": max(0, len(metadata.runs) - 100),
    }


def _finding(value: CoverageFinding) -> dict[str, object]:
    return {
        "severity": value.severity,
        "code": value.code,
        "pointer": value.pointer,
        "message": value.message[:1000],
        "message_truncated": len(value.message) > 1000,
    }


def _encoded_size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode())


def _minimal_overview(value: Mapping[str, object]) -> dict[str, object]:
    """Retain decision-driving rollups when verbose diagnostics exceed one response."""
    tests = cast(Mapping[str, object], value.get("tests", {}))
    sources = cast(list[Mapping[str, object]], value.get("uncovered_eligible_by_source", []))
    source_groups_omitted = value.get("uncovered_source_groups_omitted", 0)
    runs_omitted = tests.get("runs_omitted", 0)
    return {
        "rtl_sources_without_points": {
            **cast(dict[str, object], value.get("rtl_sources_without_points", {})),
            "paths": [],
            "omitted": cast(dict[str, object], value.get("rtl_sources_without_points", {})).get(
                "total_sources", 0
            ),
        },
        "coverage_record_id": str(value.get("coverage_record_id", ""))[:256],
        "target": value.get("target"),
        "normalization": value.get("normalization"),
        "rollups": value.get("rollups"),
        "point_counts": value.get("point_counts"),
        "uncovered_eligible_by_metric": value.get("uncovered_eligible_by_metric"),
        "uncovered_eligible_by_source": [
            {"source": str(item.get("source", ""))[:1000], "points": item.get("points")}
            for item in sources[:20]
        ],
        "uncovered_source_groups_omitted": max(
            source_groups_omitted if isinstance(source_groups_omitted, int) else 0,
            len(sources) - 20,
        ),
        "tests": {
            "declared_count": tests.get("declared_count"),
            "selected_count": tests.get("selected_count"),
            "run_count": len(cast(list[object], tests.get("runs", [])))
            + (runs_omitted if isinstance(runs_omitted, int) else 0),
        },
        "source_access": value.get("source_access"),
        "overview_truncated": True,
        "overview_limitation": "Verbose collection, evaluation, or finding details omitted; query exact Coverage Points next.",
    }
