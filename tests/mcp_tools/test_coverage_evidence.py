"""Bounded model-facing views over one fully validated Coverage Record."""

import json
from dataclasses import replace

import pytest

from booley.core.boundary import BoundaryError
from booley.flows.sim.coverage_analysis_input import CoverageSourceClosure
from booley.flows.sim.coverage_evidence import (
    MAX_RESPONSE_BYTES,
    CoverageEvidenceSession,
    decode_coverage_evidence_audit,
)
from booley.flows.sim.coverage_json import freeze_coverage_mapping
from booley.flows.sim.coverage_record import DurableTargetIdentity
from tests.flows.sim.coverage_record_test_support import decode_document
from tests.flows.sim.test_coverage_record import _valid_document
from tests.mcp_tools.test_coverage_analyst import LINE_10_SHA256, TEN_LINE_RTL, source_project


def _coverage_record_with_waiver():
    document = _valid_document()
    document["points"][0]["hits_by_run"] = {}
    document["points"][0]["disposition"] = {
        "kind": "waived",
        "reason": "unreachable",
        "waiver_file": "coverage/waivers.toml",
        "waiver_fingerprint": "sha256:" + "8" * 64,
        "provenance": {
            "waiver_file": "coverage/waivers.toml",
            "point_id": document["points"][0]["id"],
            "target": None,
            "reason": "unreachable",
            "justification": "Reset prevents this state",
        },
    }
    document["rollups"][0].update(
        eligible_points=0, covered_points=0, waived_points=1, percent=None
    )
    return decode_document(document, DurableTargetIdentity(document["target"]["identity"]))


def test_points_view_keeps_complete_approved_waiver_disposition():
    coverage_record = _coverage_record_with_waiver()
    session = CoverageEvidenceSession(coverage_record, None)

    result = session.query({"view": "points", "disposition": "waived"})

    assert result["matched_points"] == 1
    disposition = result["points"][0]["disposition"]
    assert disposition["kind"] == "waived"
    assert disposition["reason"] == "unreachable"
    assert disposition["waiver_file"] == "coverage/waivers.toml"
    assert disposition["provenance"]["justification"] == "Reset prevents this state"


def test_overview_counts_waivers_without_expanding_every_point():
    session = CoverageEvidenceSession(_coverage_record_with_waiver(), None)

    result = session.query({"view": "overview"})

    assert result["point_counts"] == {"waived": 1}
    assert result["uncovered_eligible_by_metric"] == {}
    assert result["tests"]["runs"][0]["simulation_verdict"] == "pass"


def test_verbose_overview_falls_back_to_bounded_rollups():
    document = _valid_document()
    document["collection"]["diagnostics"] = ["x" * 100_000]
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )

    result = CoverageEvidenceSession(coverage_record, None).query({"view": "overview"})

    assert result["overview_truncated"] is True
    assert result["rollups"][0]["total_points"] == 1
    assert len(json.dumps(result).encode()) <= MAX_RESPONSE_BYTES


def test_points_filter_and_cursor_are_deterministic():
    coverage_record = _coverage_record_with_waiver()
    session = CoverageEvidenceSession(coverage_record, None)

    first = session.query({"view": "points", "disposition": "waived", "limit": 1})
    repeated = CoverageEvidenceSession(coverage_record, None).query(
        {"view": "points", "disposition": "waived", "limit": 1}
    )

    assert first == repeated
    assert first["next_cursor"] is None


def test_model_facing_points_use_stable_short_references_and_audit_exact_ids():
    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    session = CoverageEvidenceSession(coverage_record, None)

    first = session.query({"view": "points", "disposition": "waived"})
    repeated = session.query({"view": "points", "disposition": "waived"})

    assert first["points"][0]["point_ref"] == "point:1"
    assert "id" not in first["points"][0]
    assert repeated["points"][0]["point_ref"] == "point:1"
    assert session.analysis_scope()["point_references"] == {"point:1": point.id}


def test_complete_evidence_audit_is_validated_into_public_and_private_parts():
    coverage_record = _coverage_record_with_waiver()
    session = CoverageEvidenceSession(coverage_record, None)
    session.query({"view": "points", "disposition": "waived"})

    audit = decode_coverage_evidence_audit(session.analysis_scope())

    assert audit.analysis_scope["point_ids"] == (coverage_record.points[0].id,)
    assert audit.point_references == {"point:1": coverage_record.points[0].id}
    assert "point_references" not in audit.analysis_scope


@pytest.mark.parametrize(
    ("field", "invalid"),
    [("total_points", True), ("budget_exhausted", "false"), ("queries", [{}]), ("point_ids", [7])],
)
def test_evidence_audit_rejects_invalid_persisted_fields(field, invalid):
    session = CoverageEvidenceSession(_coverage_record_with_waiver(), None)
    session.query({"view": "points", "disposition": "waived"})
    audit = session.analysis_scope()
    audit[field] = invalid

    with pytest.raises(BoundaryError):
        decode_coverage_evidence_audit(audit)


def test_rejected_delivery_does_not_authorize_point_reference():
    coverage_record = _coverage_record_with_waiver()
    session = CoverageEvidenceSession(coverage_record, None, total_budget_bytes=1)

    result = session.query({"view": "points", "disposition": "waived"})

    assert result["error"] == "evidence_budget_exhausted"
    assert session.analysis_scope()["point_references"] == {}
    with pytest.raises(ValueError, match="Unknown Coverage Point reference"):
        session.query({"view": "points", "point_refs": ["point:1"]})


def test_oversized_response_does_not_authorize_point_reference():
    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    identity = replace(
        point.identity,
        collector=freeze_coverage_mapping(
            {"record_type": "line", "native_key": "x" * (MAX_RESPONSE_BYTES + 1)}
        ),
    )
    session = CoverageEvidenceSession(
        replace(coverage_record, points=(replace(point, identity=identity),)), None
    )

    with pytest.raises(ValueError, match="exceeds the response limit"):
        session.query({"view": "points", "limit": 1})

    assert session.analysis_scope()["point_references"] == {}


def test_points_cursor_advances_within_the_same_filtered_query():
    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    coverage_record = replace(
        coverage_record, points=(point, replace(point, id=f"{point.id}-second"))
    )
    session = CoverageEvidenceSession(coverage_record, None)

    first = session.query({"view": "points", "disposition": "waived", "limit": 1})
    second = session.query(
        {"view": "points", "disposition": "waived", "limit": 1, "cursor": first["next_cursor"]}
    )

    assert first["points"][0]["point_ref"] != second["points"][0]["point_ref"]
    assert "id" not in first["points"][0]
    assert "id" not in second["points"][0]
    assert second["next_cursor"] is None


def test_points_cursor_cannot_be_reused_with_different_filters():
    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    coverage_record = replace(
        coverage_record, points=(point, replace(point, id=f"{point.id}-second"))
    )
    session = CoverageEvidenceSession(coverage_record, None)
    first = session.query({"view": "points", "disposition": "waived", "limit": 1})

    with pytest.raises(ValueError, match="does not match this query"):
        session.query(
            {
                "view": "points",
                "disposition": "eligible",
                "limit": 1,
                "cursor": first["next_cursor"],
            }
        )


def test_points_encode_only_returned_pages_and_reuse_filtered_selection(monkeypatch):
    from booley.flows.sim import coverage_evidence

    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    coverage_record = replace(
        coverage_record, points=(point, replace(point, id=f"{point.id}-second"))
    )
    match_calls = 0
    encode_calls = 0
    # The test proves the filter runs once per query, so it counts calls to the filter itself.
    match = coverage_evidence._matches
    encode = coverage_evidence.encode_coverage_point

    def counted_match(point, request):
        nonlocal match_calls
        match_calls += 1
        return match(point, request)

    def counted_encode(point):
        nonlocal encode_calls
        encode_calls += 1
        return encode(point)

    monkeypatch.setattr(coverage_evidence, "_matches", counted_match)
    monkeypatch.setattr(coverage_evidence, "encode_coverage_point", counted_encode)
    session = CoverageEvidenceSession(coverage_record, None)

    first = session.query({"view": "points", "disposition": "waived", "limit": 1})
    after_first = match_calls
    second = session.query(
        {"view": "points", "disposition": "waived", "limit": 1, "cursor": first["next_cursor"]}
    )

    assert after_first == len(coverage_record.points)
    assert match_calls == after_first
    assert encode_calls == len(first["points"]) + len(second["points"])


def test_points_covered_false_filter_is_not_treated_as_unfiltered():
    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    covered = replace(point, id=f"{point.id}-covered", hits_by_run={"run:reset": 1})
    uncovered = replace(point, id=f"{point.id}-uncovered", hits_by_run={})
    coverage_record = replace(coverage_record, points=(covered, uncovered))
    session = CoverageEvidenceSession(coverage_record, None)

    result = session.query({"view": "points", "covered": False})

    assert result["matched_points"] == 1
    assert session.analysis_scope()["point_ids"] == [uncovered.id]


def test_source_view_is_limited_to_exact_coverage_record_point_ids():
    document = _valid_document()
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    source = "\n".join(f"line {line}" for line in range(1, 21)) + "\n"
    point = coverage_record.points[0]
    point = replace(
        point,
        identity=replace(
            point.identity,
            location=freeze_coverage_mapping(
                {
                    "source": "rtl/counter.sv",
                    "start": {"line": 10, "column": 3},
                    "end": {"line": 10, "column": 28},
                }
            ),
        ),
    )
    coverage_record = replace(coverage_record, points=(point,))
    sources = CoverageSourceClosure(
        coverage_record.target.identity,
        freeze_coverage_mapping(
            {"rtl/counter.sv": {"category": "rtl", "sha256": "sha256:" + "6" * 64, "text": source}}
        ),
    )
    session = CoverageEvidenceSession(coverage_record, sources)

    result = session.query({"view": "source", "point_ids": [point.id], "context_lines": 2})

    assert result["excerpts"][0]["start_line"] == 8
    assert result["excerpts"][0]["end_line"] == 12
    assert "line 10" in result["excerpts"][0]["text"]


def test_source_view_resolves_only_previously_delivered_point_references():
    document = _valid_document()
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    source = "\n".join(f"line {line}" for line in range(1, 21)) + "\n"
    sources = CoverageSourceClosure(
        coverage_record.target.identity,
        freeze_coverage_mapping(
            {"rtl/counter.sv": {"category": "rtl", "sha256": "sha256:" + "6" * 64, "text": source}}
        ),
    )
    session = CoverageEvidenceSession(coverage_record, sources)

    with pytest.raises(ValueError, match="Unknown Coverage Point reference"):
        session.query({"view": "source", "point_refs": ["point:1"]})
    points = session.query({"view": "points", "limit": 1})
    point_ref = points["points"][0]["point_ref"]
    result = session.query({"view": "source", "point_refs": [point_ref]})

    assert result["excerpts"][0]["point_ref"] == point_ref
    assert "point_id" not in result["excerpts"][0]


def test_source_view_preserves_requested_order_and_duplicates():
    document = _valid_document()
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    first = coverage_record.points[0]
    second = replace(first, id=f"{first.id}-second")
    coverage_record = replace(coverage_record, points=(first, second))
    sources = CoverageSourceClosure(
        coverage_record.target.identity,
        freeze_coverage_mapping(
            {
                "rtl/counter.sv": {
                    "category": "rtl",
                    "sha256": "sha256:" + "6" * 64,
                    "text": "module counter; endmodule\n",
                }
            }
        ),
    )
    session = CoverageEvidenceSession(coverage_record, sources)

    session.query({"view": "source", "point_ids": [second.id, first.id, second.id]})

    assert session.analysis_scope()["queries"][-1]["point_ids"] == [second.id, first.id, second.id]


def test_source_view_unknown_id_depends_on_verified_source_access():
    coverage_record = _coverage_record_with_waiver()

    assert CoverageEvidenceSession(coverage_record, None).query(
        {"view": "source", "point_ids": ["unknown"]}
    ) == {"source_access": "report_only", "excerpts": []}

    sources = CoverageSourceClosure(
        coverage_record.target.identity,
        freeze_coverage_mapping(
            {
                "rtl/counter.sv": {
                    "category": "rtl",
                    "sha256": "sha256:" + "6" * 64,
                    "text": "module counter; endmodule\n",
                }
            }
        ),
    )
    with pytest.raises(ValueError, match="Unknown Coverage Point"):
        CoverageEvidenceSession(coverage_record, sources).query(
            {"view": "source", "point_ids": ["unknown"]}
        )


def test_session_enforces_the_persisted_point_ceiling(monkeypatch):
    from booley.flows.sim import coverage_evidence

    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    coverage_record = replace(
        coverage_record, points=(point, replace(point, id=f"{point.id}-second"))
    )
    monkeypatch.setattr(coverage_evidence, "MAX_POINTS", 1)

    with pytest.raises(ValueError, match="session limit"):
        CoverageEvidenceSession(coverage_record, None)


def test_cumulative_budget_stops_unbounded_model_retrieval():
    coverage_record = _coverage_record_with_waiver()
    session = CoverageEvidenceSession(coverage_record, None, total_budget_bytes=1_500)

    first = session.query({"view": "points", "disposition": "waived"})
    second = session.query({"view": "points", "disposition": "waived"})

    assert first["points"]
    assert second == {
        "error": "evidence_budget_exhausted",
        "delivered_bytes": session.delivered_bytes,
        "total_budget_bytes": 1_500,
    }


def test_bound_tool_deep_loads_coverage_record_and_publishes_audit(
    tmp_path, monkeypatch, fresh_evidence_session
):
    from booley.mcp import coverage_evidence
    from tests.mcp_tools.test_coverage_analyst import source_project

    coverage_record_path = source_project(tmp_path)
    audit_path = tmp_path / "audit.json"
    monkeypatch.setenv("BOOLEY_COVERAGE_RECORD", str(coverage_record_path))
    monkeypatch.setenv("BOOLEY_COVERAGE_PROJECT", str(tmp_path))
    monkeypatch.setenv("BOOLEY_COVERAGE_AUDIT", str(audit_path))

    result = coverage_evidence.query_active_coverage_evidence({"view": "overview"})

    assert result["coverage_record_id"] == _valid_document()["coverage_record_id"]
    audit = json.loads(audit_path.read_text())
    assert audit["queries"] == [{"point_ids": [], "returned": 0, "view": "overview"}]
    assert audit["point_references"] == {}
    assert audit["evidence_bytes_delivered"] > 0


def test_bound_tool_uses_audit_path_as_session_identity(
    tmp_path, monkeypatch, fresh_evidence_session
):
    from booley.mcp import coverage_evidence
    from tests.mcp_tools.test_coverage_analyst import source_project

    coverage_record_path = source_project(tmp_path)
    monkeypatch.setenv("BOOLEY_COVERAGE_RECORD", str(coverage_record_path))
    monkeypatch.setenv("BOOLEY_COVERAGE_PROJECT", str(tmp_path))
    monkeypatch.setenv("BOOLEY_COVERAGE_AUDIT", str(tmp_path / "first-audit.json"))
    result = coverage_evidence.query_active_coverage_evidence({"view": "points", "limit": 1})
    point_ref = result["points"][0]["point_ref"]

    monkeypatch.setenv("BOOLEY_COVERAGE_AUDIT", str(tmp_path / "second-audit.json"))
    with pytest.raises(ValueError, match="Unknown Coverage Point reference"):
        coverage_evidence.query_active_coverage_evidence(
            {"view": "source", "point_refs": [point_ref]}
        )


def test_bound_tool_exposes_nothing_when_final_point_storage_is_corrupt(
    tmp_path, monkeypatch, fresh_evidence_session
):
    from booley.mcp import coverage_evidence
    from tests.mcp_tools.test_coverage_analyst import source_project

    coverage_record_path = source_project(tmp_path)
    point_path = coverage_record_path.with_name("coverage-points.jsonl.gz")
    stored = bytearray(point_path.read_bytes())
    stored[-1] ^= 1
    point_path.write_bytes(stored)
    monkeypatch.setenv("BOOLEY_COVERAGE_RECORD", str(coverage_record_path))
    monkeypatch.setenv("BOOLEY_COVERAGE_PROJECT", str(tmp_path))

    with pytest.raises(ValueError, match="COV_POINT_FORMAT"):
        coverage_evidence.query_active_coverage_evidence({"view": "overview"})


def test_bound_tool_audits_terminal_query_rejection(tmp_path, monkeypatch, fresh_evidence_session):
    from booley.mcp import coverage_evidence
    from tests.mcp_tools.test_coverage_analyst import source_project

    coverage_record_path = source_project(tmp_path)
    audit_path = tmp_path / "audit.json"
    monkeypatch.setenv("BOOLEY_COVERAGE_RECORD", str(coverage_record_path))
    monkeypatch.setenv("BOOLEY_COVERAGE_PROJECT", str(tmp_path))
    monkeypatch.setenv("BOOLEY_COVERAGE_AUDIT", str(audit_path))

    with pytest.raises(ValueError, match="Unknown evidence query fields"):
        coverage_evidence.query_active_coverage_evidence({"view": "points", "unsupported": True})

    audit = json.loads(audit_path.read_text())
    assert "Unknown evidence query fields" in audit["terminal_error"]
    with pytest.raises(ValueError, match="Evidence session already failed"):
        coverage_evidence.query_active_coverage_evidence({"view": "overview"})
    assert "Unknown evidence query fields" in json.loads(audit_path.read_text())["terminal_error"]


def _coverage_record_with_source_gaps(count=157):
    from booley.flows.sim.coverage_record import CoverageFinding
    from booley.flows.sim.coverage_source_gaps import GAP_CODE

    coverage_record = _coverage_record_with_waiver()
    paths = [f"rtl/file_{index:04d}.sv" for index in range(count)]
    closure = freeze_coverage_mapping(
        {"rtl": [{"path": p, "sha256": "sha256:" + "a" * 64} for p in paths], "testbench": []}
    )
    unrelated = tuple(
        CoverageFinding("warning", "OTHER", "/collection", "unrelated") for _ in range(130)
    )
    gaps = tuple(
        CoverageFinding(
            "warning", GAP_CODE, f"/source_closure/rtl/{i}/path", "not used for attribution"
        )
        for i in range(count)
    )
    return replace(coverage_record, source_closure=closure, findings=(*unrelated, *gaps)), paths


def test_zero_point_sources_are_fully_pageable_without_source_access_or_point_references():
    coverage_record, paths = _coverage_record_with_source_gaps()
    session = CoverageEvidenceSession(coverage_record, None)
    overview = session.query({"view": "overview"})["rtl_sources_without_points"]
    assert overview["total_sources"] == len(paths)
    assert overview["omitted"] == len(paths) - 50
    assert overview["paths"] == paths[:50]
    retrieved, cursor = [], None
    for _ in range(4):
        request = {"view": "zero_point_sources", "limit": 50}
        if cursor:
            request["cursor"] = cursor
        page = session.query(request)
        retrieved.extend(page["paths"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert retrieved == paths
    removed = {"discovery_status", "comparison_status", "unusable_findings"}
    assert not removed & overview.keys() and not removed & page.keys()
    audit = session.analysis_scope()
    decoded = decode_coverage_evidence_audit(audit)
    assert decoded.analysis_scope["points_retrieved"] == 0
    assert sum(
        q["returned"]
        for q in decoded.analysis_scope["queries"]
        if q["view"] == "zero_point_sources"
    ) == len(paths)
    assert all(not q["point_ids"] for q in audit["queries"])


def test_zero_point_sources_cursor_and_budget_preserve_audit_contract():
    coverage_record, _paths = _coverage_record_with_source_gaps()
    session = CoverageEvidenceSession(coverage_record, None, total_budget_bytes=1)
    assert session.query({"view": "zero_point_sources"})["error"] == "evidence_budget_exhausted"
    decode_coverage_evidence_audit(session.analysis_scope())
    session = CoverageEvidenceSession(coverage_record, None)
    first = session.query({"view": "zero_point_sources", "limit": 10})
    with pytest.raises(ValueError, match="cursor"):
        session.query(
            {
                "view": "zero_point_sources",
                "limit": 20,
                "cursor": "wrong:" + first["next_cursor"].split(":")[1],
            }
        )


def test_minimal_overview_retains_count(monkeypatch):
    from booley.flows.sim import coverage_evidence as module

    coverage_record, paths = _coverage_record_with_source_gaps()
    session = CoverageEvidenceSession(coverage_record, None)
    full = len(json.dumps(session.query({"view": "overview"}), separators=(",", ":")))
    # Only an overview too large for one response is cut down to its rollups.
    monkeypatch.setattr(module, "MAX_RESPONSE_BYTES", full - 1)

    minimal = CoverageEvidenceSession(coverage_record, None).query({"view": "overview"})[
        "rtl_sources_without_points"
    ]

    assert minimal["total_sources"] == len(paths)
    assert minimal["omitted"] == len(paths)
    assert minimal["query"]["view"] == "zero_point_sources"


def test_malformed_source_gap_pointers_are_skipped():
    from booley.flows.sim.coverage_record import CoverageFinding
    from booley.flows.sim.coverage_source_gaps import GAP_CODE, source_gap_paths

    coverage_record, paths = _coverage_record_with_source_gaps(1)
    coverage_record = replace(
        coverage_record,
        findings=(
            *coverage_record.findings,
            CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/999/path", "bad"),
            coverage_record.findings[-1],
        ),
    )
    assert source_gap_paths(coverage_record) == tuple(paths)


def _mixed_coverage_record():
    """A Coverage Record with eligible, waived, unscored, hit and never-hit points over two sources."""
    from tests.flows.sim.test_coverage_point_query import _point

    coverage_record = _coverage_record_with_waiver()
    points = (
        _point("rtl/b.sv", 5),
        _point("rtl/a.sv", 7),
        _point("rtl/a.sv", 7, "branch", subject={"outcome": "else"}),
        _point("rtl/a.sv", 2, hits={"run:reset": 1}),
        _point("rtl/a.sv", 31, kind="waived"),
        _point("rtl/b.sv", 3, "branch", subject={"outcome": "if"}),
        _point("tb/tb.sv", 4, kind="unscored"),
    )
    return replace(coverage_record, points=points)


@pytest.mark.parametrize(
    "filters",
    [{}, {"metric": "branch"}, {"source": "rtl/a.sv"}, {"metric": "line", "source": "rtl/b.sv"}],
    ids=["none", "metric", "source", "both"],
)
def test_evidence_points_and_uncovered_command_select_the_same_points(filters):
    from booley.flows.sim.coverage_point_query import (
        COVERAGE_POINT_QUERY_CONTRACT,
        coverage_point_query_from_record,
    )

    coverage_record = _mixed_coverage_record()
    session = CoverageEvidenceSession(coverage_record, None)

    result = session.query(
        {"view": "points", "covered": False, "disposition": "eligible", "limit": 100, **filters}
    )

    references = session.analysis_scope()["point_references"]
    evidence_ids = {references[point["point_ref"]] for point in result["points"]}
    with coverage_point_query_from_record(coverage_record) as query:
        page = query.points(
            covered=False,
            disposition="eligible",
            order="listing",
            limit=COVERAGE_POINT_QUERY_CONTRACT.max_point_limit,
            **filters,
        )
    command_ids = {item.point.id for item in page.items}
    assert evidence_ids == command_ids
    assert result["matched_points"] == len(command_ids)
    assert page.matched_points == len(command_ids)
    assert command_ids


def test_evidence_tool_keeps_no_copy_of_the_point_rules():
    """The covered rule and the four point filters live only in coverage_point_query."""
    import ast
    from pathlib import Path

    from booley.flows.sim import coverage_evidence

    tree = ast.parse(Path(coverage_evidence.__file__).read_text(encoding="utf-8"))
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    comparisons = [ast.unparse(node) for node in ast.walk(tree) if isinstance(node, ast.Compare)]
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }

    assert "hits_by_run" not in attributes
    assert not [
        text
        for text in comparisons
        if "identity.metric" in text or "identity.source" in text or '["kind"]' in text
    ]
    assert "coverage_point_matches" in imported


@pytest.mark.parametrize("sources", ["verified", "stale"])
def test_points_view_shows_the_source_line_digest_only_for_verified_sources(
    tmp_path, monkeypatch, fresh_evidence_session, sources
):
    from booley.mcp.coverage_evidence import query_active_coverage_evidence

    path = source_project(tmp_path, TEN_LINE_RTL)
    if sources == "stale":
        (tmp_path / "rtl/counter.sv").write_bytes(TEN_LINE_RTL + b"// edited\n")
    monkeypatch.setenv("BOOLEY_COVERAGE_RECORD", str(path))
    monkeypatch.setenv("BOOLEY_COVERAGE_PROJECT", str(tmp_path))

    point = query_active_coverage_evidence({"view": "points"})["points"][0]

    expected = LINE_10_SHA256 if sources == "verified" else None
    assert point.get("source_lines_sha256") == expected
    excerpts = query_active_coverage_evidence(
        {"view": "source", "point_refs": [point["point_ref"]]}
    )["excerpts"]
    assert [item.get("source_lines_sha256") for item in excerpts] == (
        [LINE_10_SHA256] if sources == "verified" else []
    )
