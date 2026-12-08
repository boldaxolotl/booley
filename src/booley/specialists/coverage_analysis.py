"""Advisory interpretation of immutable native Coverage Record evidence."""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, cast

from booley.core.boundary import BoundaryError, as_str, require_dict, require_list, require_str
from booley.flows.sim.coverage_analysis_input import (
    CoverageAnalysisError,
    CoverageSourceClosure,
    verified_source_snapshot,
)
from booley.flows.sim.coverage_evidence import is_coverage_point_reference
from booley.flows.sim.coverage_json import (
    SHA256_PREFIX,
    FrozenJson,
    content_digest,
    coverage_mapping_document,
    freeze_coverage_mapping,
)
from booley.flows.sim.coverage_point_query import (
    COVERAGE_POINT_QUERY_CONTRACT,
    CoveragePointQuery,
    CoverageRecordMetadata,
)
from booley.flows.sim.coverage_record import (
    DOCUMENT_SCHEMA,
    CoveragePoint,
    CoverageRecord,
    decode_coverage_point_id,
    encode_coverage_point,
    encode_coverage_record,
)
from booley.flows.sim.coverage_record_store import COVERAGE_RECORD_SCHEMA, CoverageRecordSummary
from booley.flows.sim.coverage_waivers import waivable_point_problem


@dataclass(frozen=True)
class CoverageAnalysisReport:
    """Versioned advisory output, with immutable observations and hypotheses."""

    document: Mapping[str, FrozenJson]

    def to_dict(self) -> dict[str, object]:
        return coverage_mapping_document(self.document)


@dataclass(frozen=True)
class CoverageModelResult:
    """Validated-model candidate plus deterministic evidence-tool audit data."""

    response: object
    analysis_scope: Mapping[str, FrozenJson]
    point_references: Mapping[str, str]


@dataclass(frozen=True)
class _AnalysisEnvelope:
    schema: str
    model_coverage_record: Mapping[str, object]
    observed_evidence: object


class _CollectorFormat(Protocol):
    @property
    def native_format(self) -> Mapping[str, FrozenJson]: ...


class _EligibilityMetadata(Protocol):
    @property
    def collector(self) -> _CollectorFormat: ...
    @property
    def collection(self) -> Mapping[str, FrozenJson]: ...
    @property
    def normalization(self) -> Mapping[str, FrozenJson]: ...
    @property
    def total_points(self) -> int: ...


def _metadata_from_record(
    coverage_record: CoverageRecord, summary: CoverageRecordSummary | None
) -> CoverageRecordMetadata:
    return CoverageRecordMetadata(
        coverage_record.coverage_record_id,
        coverage_record.invocation,
        coverage_record.target,
        coverage_record.collector,
        coverage_record.build,
        coverage_record.coverage_window,
        coverage_record.fingerprints,
        coverage_record.source_closure,
        coverage_record.declared_tests,
        coverage_record.selected_tests,
        coverage_record.runs,
        coverage_record.artifacts,
        coverage_record.normalization,
        coverage_record.rollups,
        coverage_record.collection,
        coverage_record.findings,
        coverage_record.evaluation,
        len(coverage_record.points),
        summary,
    )


def _query_analysis_envelope_from_metadata(
    metadata: CoverageRecordMetadata,
) -> tuple[_AnalysisEnvelope, dict[str, object]]:
    summary = metadata.summary
    if (
        summary is None
        or summary.source_schema != COVERAGE_RECORD_SCHEMA
        or summary.point_store is None
    ):
        raise CoverageAnalysisError(
            "Bounded Coverage Analysis requires a persisted Coverage Record summary"
        )
    target: dict[str, object] = {
        "identity": metadata.target.identity,
        "selector": metadata.target.selector,
    }
    manifest = coverage_mapping_document(summary.document)
    point_store = manifest.get("point_store")
    reference = {
        "coverage_record_reference": {
            "coverage_record_id": metadata.coverage_record_id,
            "target": target,
            "point_count": metadata.total_points,
            "storage_schema": summary.source_schema,
            **({"point_store": point_store} if point_store is not None else {}),
        }
    }
    return (
        _AnalysisEnvelope(
            "booley.coverage-analysis/v4",
            reference,
            {
                "coverage_record_manifest": manifest,
                "point_store_sha256": summary.point_store.sha256,
            },
        ),
        target,
    )


def _lookup_record_points(
    points: Sequence[CoveragePoint], point_ids: Sequence[str]
) -> dict[str, CoveragePoint]:
    if not point_ids:
        return {}
    wanted = set(point_ids)
    return {point.id: point for point in points if point.id in wanted}


def _record_analysis_envelope(
    coverage_record: CoverageRecord, summary: CoverageRecordSummary | None
) -> tuple[_AnalysisEnvelope, dict[str, object]]:
    target: dict[str, object] = {
        "identity": coverage_record.target.identity,
        "selector": coverage_record.target.selector,
    }
    storage_schema = DOCUMENT_SCHEMA if summary is None else summary.source_schema
    point_store = (
        None if summary is None else coverage_mapping_document(summary.document).get("point_store")
    )
    reference = {
        "coverage_record_reference": {
            "coverage_record_id": coverage_record.coverage_record_id,
            "target": target,
            "point_count": len(coverage_record.points),
            "storage_schema": storage_schema,
            **({"point_store": point_store} if point_store is not None else {}),
        }
    }
    observed = encode_coverage_record(coverage_record)
    return _AnalysisEnvelope("booley.coverage-analysis/v3", reference, observed), target


class CoverageAnalyzer:
    """Compose analysis with one external, text-only model call."""

    def __init__(self, model: Callable[[str], object]) -> None:
        self._model = model

    def analyze_coverage_query(
        self, query: CoveragePointQuery, sources: CoverageSourceClosure | None, instruction: str
    ) -> CoverageAnalysisReport:
        """Analyze one persisted Coverage Record through a caller-owned open query."""
        metadata = query.metadata
        envelope, target = _query_analysis_envelope_from_metadata(metadata)
        return self._analyze(
            metadata,
            lambda ids: _fetch_points_by_id(query, ids),
            sources,
            instruction,
            envelope=envelope,
            target=target,
        )

    def analyze_coverage_record(
        self,
        coverage_record: CoverageRecord,
        sources: CoverageSourceClosure | None,
        instruction: str,
        *,
        summary: CoverageRecordSummary | None = None,
    ) -> CoverageAnalysisReport:
        metadata = _metadata_from_record(coverage_record, summary)
        if summary is not None and summary.source_schema == COVERAGE_RECORD_SCHEMA:
            envelope, target = _query_analysis_envelope_from_metadata(metadata)
        else:
            envelope, target = _record_analysis_envelope(coverage_record, summary)
        return self._analyze(
            metadata,
            lambda ids: _lookup_record_points(coverage_record.points, ids),
            sources,
            instruction,
            envelope=envelope,
            target=target,
        )

    def _analyze(
        self,
        metadata: CoverageRecordMetadata,
        fetch_points: Callable[[Sequence[str]], dict[str, CoveragePoint]],
        sources: CoverageSourceClosure | None,
        instruction: str,
        *,
        envelope: _AnalysisEnvelope,
        target: dict[str, object],
    ) -> CoverageAnalysisReport:
        eligibility, limitations = _eligibility(metadata)
        sources = verified_source_snapshot(metadata, sources)
        if sources is None:
            limitations.append(
                "Sources unavailable, unsafe, or stale; analysis uses normalized report evidence only."
            )
        model_result = self._model(_analysis_prompt(envelope, sources, instruction))
        points = fetch_points(_candidate_point_ids(model_result))
        response, analysis_scope = _model_response(
            model_result, metadata.total_points, set(points), _CANDIDATE_FIELDS
        )
        response = _validate_response(response, points)
        response["waiver_candidates"] = _screen_candidates(
            response["waiver_candidates"], metadata, points, sources
        )
        report = {
            "$schema": envelope.schema,
            "coverage_record_id": metadata.coverage_record_id,
            "target": target,
            "eligibility": eligibility,
            "source_access": "report_only" if sources is None else "verified",
            "limitations": limitations,
            "closure_recommendation": _RECOMMENDATIONS[str(metadata.evaluation["status"])],
            "observed_evidence": envelope.observed_evidence,
            **response,
        }
        if analysis_scope is not None:
            report["analysis_scope"] = analysis_scope
        return CoverageAnalysisReport(freeze_coverage_mapping(report))


def _add_candidate_point_id(value: object, seen: set[str], collected: list[str]) -> None:
    if (
        isinstance(value, str)
        and value
        and value not in seen
        and decode_coverage_point_id(value) is not None
    ):
        seen.add(value)
        collected.append(value)


def _collect_entry_point_ids(
    entries: object,
    keys: tuple[str, ...],
    *,
    nested_lists: bool,
    seen: set[str],
    collected: list[str],
) -> None:
    if not isinstance(entries, list):
        return
    for entry in cast(list[object], entries):
        if not isinstance(entry, Mapping):
            continue
        entry_map = cast(Mapping[object, object], entry)
        for key in keys:
            value = entry_map.get(key)
            if nested_lists:
                if isinstance(value, list):
                    for item in cast(list[object], value):
                        _add_candidate_point_id(item, seen, collected)
            else:
                _add_candidate_point_id(value, seen, collected)


def _candidate_point_ids(model_result: object) -> tuple[str, ...]:
    seen: set[str] = set()
    collected: list[str] = []
    response: object = model_result
    if isinstance(model_result, CoverageModelResult):
        if isinstance(model_result.point_references, Mapping):
            for point_id in model_result.point_references.values():
                _add_candidate_point_id(point_id, seen, collected)
        response = model_result.response
    if not isinstance(response, Mapping):
        return tuple(collected)
    response_map = cast(Mapping[object, object], response)
    for category in ("hypotheses", "recommendations"):
        _collect_entry_point_ids(
            response_map.get(category),
            ("point_ids", "point_refs"),
            nested_lists=True,
            seen=seen,
            collected=collected,
        )
    _collect_entry_point_ids(
        response_map.get("waiver_candidates"),
        ("point_id", "point_ref"),
        nested_lists=False,
        seen=seen,
        collected=collected,
    )
    return tuple(collected)


def _fetch_points_by_id(
    query: CoveragePointQuery, point_ids: Sequence[str]
) -> dict[str, CoveragePoint]:
    if not point_ids:
        return {}
    batch_size = COVERAGE_POINT_QUERY_CONTRACT.max_point_limit
    fetched: dict[str, CoveragePoint] = {}
    for start in range(0, len(point_ids), batch_size):
        batch = point_ids[start : start + batch_size]
        page = query.points(point_ids=batch, offset=0, limit=len(batch))
        for item in page.items:
            fetched[item.point.id] = item.point
    return fetched


def _analysis_prompt(
    envelope: _AnalysisEnvelope, sources: CoverageSourceClosure | None, instruction: str
) -> str:
    return json.dumps(
        coverage_mapping_document(
            {
                **envelope.model_coverage_record,
                "evidence_access": (
                    "Use the coverage_evidence tool for overview, zero_point_sources, points, and verified source "
                    "excerpts. Begin with overview, retrieve only evidence needed for the "
                    "analysis, and cite only point_ref values returned by the tool."
                ),
                "source_access": "verified" if sources is not None else "report_only",
                "instruction": instruction,
            }
        )
    )


_CANDIDATE_FIELDS = {"reason", "evidence"}


def _model_response(
    model_result: object, total_points: int, known_points: set[str], fields: set[str]
) -> tuple[object, dict[str, object] | None]:
    if not isinstance(model_result, CoverageModelResult):
        return model_result, None
    scope = {
        "total_points": total_points,
        "points_retrieved": 0,
        "point_ids": [],
        "queries": [],
        **model_result.analysis_scope,
    }
    response = _normalize_scoped_response(
        model_result.response, known_points, model_result.point_references, scope, fields
    )
    return response, scope


@dataclass(frozen=True)
class _ReferenceIssue:
    pointer: str
    category: str
    fingerprint: str


def _normalize_scoped_response(
    value: object,
    points: set[str],
    point_references: Mapping[str, str],
    analysis_scope: Mapping[str, object],
    fields: set[str],
) -> dict[str, object]:
    try:
        response = require_dict(value)
        if set(response) != {"hypotheses", "recommendations", "waiver_candidates"}:
            raise CoverageAnalysisError(
                "Model must return only hypotheses, recommendations and waiver_candidates"
            )
        delivered = set(cast(list[str], analysis_scope.get("point_ids", [])))
        references = _validated_reference_map(point_references, points, delivered)
        issues: list[_ReferenceIssue] = []
        normalized: dict[str, object] = {}
        for category, text_key in (("hypotheses", "explanation"), ("recommendations", "action")):
            normalized[category] = _normalize_scoped_records(
                response[category], category, text_key, references, points, delivered, issues
            )
        normalized["waiver_candidates"] = _normalize_scoped_candidates(
            response["waiver_candidates"], references, points, delivered, issues, fields
        )
        _raise_reference_issues(issues)
        return normalized
    except BoundaryError as exc:
        raise CoverageAnalysisError(f"Malformed model response: {exc}") from exc


def _validated_reference_map(
    references: Mapping[str, str], points: set[str], delivered: set[str]
) -> dict[str, str]:
    # A point_ref is usable only after its exact point was delivered within the
    # evidence budgets: the model must never invent or guess a point ID.
    valid = {}
    for point_ref, point_id in references.items():
        if (
            not is_coverage_point_reference(point_ref)
            or not isinstance(point_id, str)
            or point_id not in points
            or point_id not in delivered
        ):
            raise CoverageAnalysisError("Malformed Coverage Point reference audit")
        valid[point_ref] = point_id
    return valid


def _normalize_scoped_records(
    value: object,
    category: str,
    text_key: str,
    references: Mapping[str, str],
    points: set[str],
    delivered: set[str],
    issues: list[_ReferenceIssue],
) -> list[dict[str, object]]:
    normalized = []
    for index, item in enumerate(require_list(value)):
        record = require_dict(item)
        reference_key = _model_reference_key(record, text_key)
        if reference_key is None:
            raise CoverageAnalysisError(f"Malformed model {category}")
        text = require_str(record, text_key)
        pointer = f"/{category}/{index}/{reference_key}"
        point_ids = _resolve_references(
            record[reference_key], pointer, references, points, delivered, issues
        )
        normalized.append({"point_ids": point_ids, text_key: text})
    return normalized


def _model_reference_key(record: Mapping[str, object], text_key: str) -> str | None:
    for reference_key in ("point_refs", "point_ids"):
        if set(record) == {reference_key, text_key}:
            return reference_key
    return None


def _normalize_scoped_candidates(
    value: object,
    references: Mapping[str, str],
    points: set[str],
    delivered: set[str],
    issues: list[_ReferenceIssue],
    fields: set[str],
) -> list[dict[str, object]]:
    normalized = []
    for index, item in enumerate(require_list(value)):
        record = require_dict(item)
        reference_key = next(
            (key for key in ("point_ref", "point_id") if set(record) == fields | {key}), None
        )
        if reference_key is None:
            raise CoverageAnalysisError("Malformed waiver candidate")
        values = _candidate_strings(record, fields)
        point_ids = _resolve_references(
            [record[reference_key]],
            f"/waiver_candidates/{index}/{reference_key}",
            references,
            points,
            delivered,
            issues,
        )
        normalized.append({"point_id": point_ids[0] if point_ids else "", **values})
    return normalized


def _candidate_strings(record: Mapping[str, object], keys: set[str]) -> dict[str, str]:
    values = {key: as_str(record.get(key)) for key in keys}
    if any(value is None for value in values.values()):
        raise CoverageAnalysisError("Candidate fields must be strings")
    return cast(dict[str, str], values)


def _resolve_references(
    value: object,
    pointer: str,
    references: Mapping[str, str],
    points: set[str],
    delivered: set[str] | None,
    issues: list[_ReferenceIssue],
) -> list[str]:
    resolved = []
    values = require_list(value)
    for index, reference in enumerate(values):
        point_id, category = _resolve_reference(reference, references, points, delivered)
        if category is None:
            assert point_id is not None
            resolved.append(point_id)
        else:
            item_pointer = (
                pointer
                if len(values) == 1 and pointer.endswith("point_ref")
                else f"{pointer}/{index}"
            )
            issues.append(
                _ReferenceIssue(item_pointer, category, _reference_fingerprint(reference))
            )
    return resolved


def _resolve_reference(
    value: object, references: Mapping[str, str], points: set[str], delivered: set[str] | None
) -> tuple[str | None, str | None]:
    point_id = None
    category = None
    if not isinstance(value, str):
        category = "non_string_reference"
    elif value.startswith("point:"):
        if not is_coverage_point_reference(value):
            category = "malformed_point_ref"
        elif value in references:
            point_id = references[value]
        else:
            category = "unknown_point_ref"
    elif value.startswith("cp1:"):
        if decode_coverage_point_id(value) is None:
            category = "malformed_cp1"
        elif value not in points:
            category = "cp1_not_in_record"
        elif delivered is not None and value not in delivered:
            category = "cp1_not_delivered"
        else:
            point_id = value
    else:
        category = "malformed_point_ref"
    return point_id, category


def _reference_fingerprint(value: object) -> str:
    raw = value.encode() if isinstance(value, str) else type(value).__name__.encode()
    return content_digest(raw)[: len(SHA256_PREFIX) + 12]


def _raise_reference_issues(issues: list[_ReferenceIssue]) -> None:
    if not issues:
        return
    detail = "; ".join(
        f"{issue.pointer}: {issue.category} ({issue.fingerprint})" for issue in issues
    )
    raise CoverageAnalysisError(f"Invalid Coverage Point references: {detail}")


_RECOMMENDATIONS = {
    "pass": "coverage_ready",
    "fail": "coverage_not_ready",
    "blocked": "coverage_evidence_blocked",
    "not_requested": "ungated_no_recommendation",
}


def _eligibility(metadata: _EligibilityMetadata) -> tuple[str, list[str]]:
    if metadata.collector.native_format.get("compatibility") != "compatible":
        raise CoverageAnalysisError("Incompatible native evidence cannot be analyzed")
    if metadata.collection["status"] not in {"complete", "incomplete"}:
        reason = metadata.collection["status"]
        raise CoverageAnalysisError(
            f"Coverage Record scoring is invalid because collection status is {reason!r}; "
            "repair the collector failure and recollect coverage"
        )
    if metadata.normalization["status"] not in {
        "complete",
        "complete_with_unknown_records",
        "partial",
    }:
        raise CoverageAnalysisError("Coverage Record normalization is not usable")
    if metadata.total_points <= 0:
        raise CoverageAnalysisError("Coverage Record has no normalized Coverage Points")
    limitations = []
    if (
        metadata.collection["status"] != "complete"
        or metadata.normalization["status"] == "partial"
    ):
        limitations.append("Collection is incomplete; gaps may reflect missing evidence.")
    if metadata.normalization.get("unrecognized_records"):
        limitations.append("Unknown native records are retained but cannot be interpreted.")
    return ("eligible_with_limits" if limitations else "eligible"), limitations


def _validate_response(value: object, points: Mapping[str, CoveragePoint]) -> dict[str, object]:
    try:
        response = require_dict(value)
        if set(response) != {"hypotheses", "recommendations", "waiver_candidates"}:
            raise CoverageAnalysisError(
                "Model must return only hypotheses, recommendations and waiver_candidates"
            )
        known_points = set(points)
        issues: list[_ReferenceIssue] = []
        for category, text_key in (("hypotheses", "explanation"), ("recommendations", "action")):
            for item_index, item in enumerate(require_list(response[category])):
                record = require_dict(item)
                if set(record) != {"point_ids", text_key}:
                    raise CoverageAnalysisError(f"Malformed model {category}")
                require_str(record, text_key)
                references = require_list(record["point_ids"])
                _resolve_references(
                    references,
                    f"/{category}/{item_index}/point_ids",
                    {},
                    known_points,
                    None,
                    issues,
                )
        _raise_reference_issues(issues)
        require_list(response["waiver_candidates"])
        return dict(response)
    except BoundaryError as exc:
        raise CoverageAnalysisError(f"Malformed model response: {exc}") from exc


def _screen_candidates(
    value: object,
    metadata: CoverageRecordMetadata,
    points: Mapping[str, CoveragePoint],
    sources: CoverageSourceClosure | None,
) -> list[dict[str, object]]:
    rtl = {
        record["path"]: record["sha256"]
        for record in cast(tuple[Mapping[str, str], ...], metadata.source_closure["rtl"])
    }
    screened = []
    seen = set()
    for value_item in require_list(value):
        item = _candidate_item(value_item, _CANDIDATE_FIELDS | {"point_id"})
        point = points.get(item["point_id"])
        screening, detail = _candidate_screen(item, point, rtl, sources)
        if item["point_id"] in seen:
            screening, detail = "forbidden", "Duplicate candidate for the same exact point"
        seen.add(item["point_id"])
        screened.append(
            {
                **item,
                "target_identity": metadata.target.identity,
                "point_identity": encode_coverage_point(point)["identity"] if point else None,
                "source_fingerprint": rtl.get(point.identity.source) if point else None,
                "screening": screening,
                "screening_reason": detail,
                **_candidate_status(point, sources),
            }
        )
    return screened


def _candidate_item(value: object, fields: set[str]) -> dict[str, str]:
    try:
        item = require_dict(value)
        if set(item) != fields:
            raise CoverageAnalysisError("Malformed waiver candidate")
        if any(not isinstance(field, str) for field in item.values()):
            raise CoverageAnalysisError("Candidate fields must be strings")
    except BoundaryError as exc:
        raise CoverageAnalysisError(f"Malformed waiver candidate: {exc}") from exc
    return cast(dict[str, str], item)


def _candidate_status(
    point: CoveragePoint | None, sources: CoverageSourceClosure | None
) -> dict[str, str | None]:
    digest = None
    if point is not None and sources is not None:
        digest = sources.point_source_lines_sha256(point)
    return {"source_lines_sha256": digest}


def _candidate_screen(item, point, rtl, sources) -> tuple[str, str]:
    problem = waivable_point_problem([] if point is None else [point], rtl)
    if point is None or (problem is not None and problem != "ineligible"):
        return "forbidden", "Candidate must identify an exact RTL Coverage Point"
    if problem == "ineligible" or item["reason"] not in {"excluded", "unreachable"}:
        return "forbidden", "Point is not eligible or reason is not an allowed waiver reason"
    if sources is None or not item["evidence"].strip():
        return (
            "investigate",
            "Verified sources and supporting evidence are required before writing a waiver entry",
        )
    if item["reason"] == "unreachable" and sum(point.hits_by_run.values()) > 0:
        return "investigate", "Unreachability is contradicted by observed hits"
    return (
        "ready_for_human_review",
        "A person or the Developer Agent may write this waiver entry",
    )
