"""Bounded model-facing views over one fully validated Coverage Record."""

import itertools
import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import get_type_hints

import pytest

from booley.core.boundary import BoundaryError
from booley.flows.sim.coverage_analysis_input import (
    CoverageSourceClosure,
    coverage_sources,
    open_coverage_point_query,
    verified_source_snapshot,
)
from booley.flows.sim.coverage_evidence import (
    MAX_POINTS,
    MAX_RESPONSE_BYTES,
    CoverageEvidenceError,
    CoverageEvidenceSession,
    decode_coverage_evidence_audit,
)
from booley.flows.sim.coverage_json import freeze_coverage_mapping
from booley.flows.sim.coverage_point_query_contract import (
    CoveragePointQueryError,
    CoverageSourceView,
    IndexedCoveragePoint,
)
from booley.flows.sim.coverage_record import (
    CoverageCapability,
    DurableTargetIdentity,
    encode_coverage_point,
    encode_coverage_point_id,
)
from booley.flows.sim.coverage_sqlite import open_coverage_sqlite_query, publish_coverage_record
from tests.flows.sim.coverage_record_test_support import decode_document
from tests.flows.sim.test_coverage_record import _valid_document
from tests.mcp_tools.test_coverage_analyst import LINE_10_SHA256, TEN_LINE_RTL, source_project

_EVIDENCE_SEQ = itertools.count(1)


def _with_valid_id(point):
    identity_doc = encode_coverage_point(point)["identity"]
    assert isinstance(identity_doc, dict)
    return replace(point, id=encode_coverage_point_id(identity_doc))


def _variant_point(point, suffix: str, **updates):
    collector = {
        **point.identity.collector,
        "native_key": f"{point.identity.collector['native_key']}-{suffix}",
    }
    identity = replace(point.identity, collector=freeze_coverage_mapping(collector))
    return _with_valid_id(replace(point, identity=identity, **updates))


@contextmanager
def _open_query(tmp_path: Path, coverage_record):
    paths = publish_coverage_record(tmp_path / f"ev_{next(_EVIDENCE_SEQ)}", coverage_record)
    with open_coverage_sqlite_query(paths.coverage_record) as query:
        yield query


@contextmanager
def _open_session(tmp_path: Path, coverage_record, sources=None, **kwargs):
    with _open_query(tmp_path, coverage_record) as query:
        yield CoverageEvidenceSession(query, sources, **kwargs)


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


def test_points_view_keeps_complete_approved_waiver_disposition(tmp_path):
    coverage_record = _coverage_record_with_waiver()
    with _open_session(tmp_path, coverage_record, None) as session:
        result = session.query({"view": "points", "disposition": "waived"})

    assert result["matched_points"] == 1
    disposition = result["points"][0]["disposition"]
    assert disposition["kind"] == "waived"
    assert disposition["reason"] == "unreachable"
    assert disposition["waiver_file"] == "coverage/waivers.toml"
    assert disposition["provenance"]["justification"] == "Reset prevents this state"


def test_overview_counts_waivers_without_expanding_every_point(tmp_path):
    with _open_session(tmp_path, _coverage_record_with_waiver(), None) as session:
        result = session.query({"view": "overview"})

    assert result["point_counts"] == {"waived": 1}
    assert result["uncovered_eligible_by_metric"] == {}
    assert result["tests"]["runs"][0]["simulation_verdict"] == "pass"


def test_verbose_overview_falls_back_to_bounded_rollups(tmp_path):
    document = _valid_document()
    document["collection"]["diagnostics"] = ["x" * 100_000]
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )

    with _open_session(tmp_path, coverage_record, None) as session:
        result = session.query({"view": "overview"})

    assert result["overview_truncated"] is True
    assert result["rollups"][0]["total_points"] == 1
    assert len(json.dumps(result).encode()) <= MAX_RESPONSE_BYTES


def test_points_filter_and_cursor_are_deterministic(tmp_path):
    coverage_record = _coverage_record_with_waiver()
    with _open_session(tmp_path, coverage_record, None) as session:
        first = session.query({"view": "points", "disposition": "waived", "limit": 1})
    with _open_session(tmp_path, coverage_record, None) as session:
        repeated = session.query({"view": "points", "disposition": "waived", "limit": 1})

    assert first == repeated
    assert first["next_cursor"] is None


def test_model_facing_points_use_stable_short_references_and_audit_exact_ids(tmp_path):
    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    with _open_session(tmp_path, coverage_record, None) as session:
        first = session.query({"view": "points", "disposition": "waived"})
        repeated = session.query({"view": "points", "disposition": "waived"})

        assert first["points"][0]["point_ref"] == "point:1"
        assert "id" not in first["points"][0]
        assert repeated["points"][0]["point_ref"] == "point:1"
        assert session.analysis_scope()["point_references"] == {"point:1": point.id}


def test_complete_evidence_audit_is_validated_into_public_and_private_parts(tmp_path):
    coverage_record = _coverage_record_with_waiver()
    with _open_session(tmp_path, coverage_record, None) as session:
        session.query({"view": "points", "disposition": "waived"})
        audit = decode_coverage_evidence_audit(session.analysis_scope())

    assert audit.analysis_scope["point_ids"] == (coverage_record.points[0].id,)
    assert audit.point_references == {"point:1": coverage_record.points[0].id}
    assert "point_references" not in audit.analysis_scope


@pytest.mark.parametrize(
    ("field", "invalid"),
    [("total_points", True), ("budget_exhausted", "false"), ("queries", [{}]), ("point_ids", [7])],
)
def test_evidence_audit_rejects_invalid_persisted_fields(tmp_path, field, invalid):
    with _open_session(tmp_path, _coverage_record_with_waiver(), None) as session:
        session.query({"view": "points", "disposition": "waived"})
        audit = session.analysis_scope()
    audit[field] = invalid

    with pytest.raises(BoundaryError):
        decode_coverage_evidence_audit(audit)


def test_rejected_delivery_does_not_authorize_point_reference(tmp_path):
    coverage_record = _coverage_record_with_waiver()
    with _open_session(tmp_path, coverage_record, None, total_budget_bytes=1) as session:
        result = session.query({"view": "points", "disposition": "waived"})

        assert result["error"] == "evidence_budget_exhausted"
        assert session.analysis_scope()["point_references"] == {}
        with pytest.raises(ValueError, match="Unknown Coverage Point reference"):
            session.query({"view": "points", "point_refs": ["point:1"]})


def test_oversized_response_does_not_authorize_point_reference(tmp_path):
    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    identity = replace(
        point.identity,
        collector=freeze_coverage_mapping(
            {"record_type": "line", "native_key": "x" * (MAX_RESPONSE_BYTES + 1)}
        ),
    )
    oversized = replace(
        coverage_record, points=(_with_valid_id(replace(point, identity=identity)),)
    )
    with _open_session(tmp_path, oversized, None) as session:
        with pytest.raises(ValueError, match="exceeds the response limit"):
            session.query({"view": "points", "limit": 1})

        assert session.analysis_scope()["point_references"] == {}


def test_points_cursor_advances_within_the_same_filtered_query(tmp_path):
    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    coverage_record = replace(coverage_record, points=(point, _variant_point(point, "second")))
    with _open_session(tmp_path, coverage_record, None) as session:
        first = session.query({"view": "points", "disposition": "waived", "limit": 1})
        second = session.query(
            {"view": "points", "disposition": "waived", "limit": 1, "cursor": first["next_cursor"]}
        )

    assert first["points"][0]["point_ref"] != second["points"][0]["point_ref"]
    assert "id" not in first["points"][0]
    assert "id" not in second["points"][0]
    assert second["next_cursor"] is None


def test_points_cursor_cannot_be_reused_with_different_filters(tmp_path):
    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    coverage_record = replace(coverage_record, points=(point, _variant_point(point, "second")))
    with _open_session(tmp_path, coverage_record, None) as session:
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


def test_points_encode_only_returned_pages(tmp_path, monkeypatch):
    from booley.flows.sim import coverage_evidence

    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    coverage_record = replace(coverage_record, points=(point, _variant_point(point, "second")))
    encode_calls = 0
    # Counts point encodings directly to prove unreturned pages are never encoded.
    encode = coverage_evidence.encode_coverage_point

    def counted_encode(item):
        nonlocal encode_calls
        encode_calls += 1
        return encode(item)

    monkeypatch.setattr(coverage_evidence, "encode_coverage_point", counted_encode)
    with _open_session(tmp_path, coverage_record, None) as session:
        first = session.query(
            {"view": "points", "covered": False, "disposition": "waived", "limit": 1}
        )
        assert encode_calls == len(first["points"])
        second = session.query(
            {
                "view": "points",
                "covered": False,
                "disposition": "waived",
                "limit": 1,
                "cursor": first["next_cursor"],
            }
        )

    assert encode_calls == len(first["points"]) + len(second["points"])


def test_points_covered_false_filter_is_not_treated_as_unfiltered(tmp_path):
    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    covered = _variant_point(point, "covered", hits_by_run={"run:reset": 1})
    uncovered = _variant_point(point, "uncovered", hits_by_run={})
    coverage_record = replace(coverage_record, points=(covered, uncovered))
    with _open_session(tmp_path, coverage_record, None) as session:
        result = session.query({"view": "points", "covered": False})
        assert result["matched_points"] == 1
        assert session.analysis_scope()["point_ids"] == [uncovered.id]


def test_source_view_is_limited_to_exact_coverage_record_point_ids(tmp_path):
    document = _valid_document()
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    source = "\n".join(f"line {line}" for line in range(1, 21)) + "\n"
    point = coverage_record.points[0]
    point = _with_valid_id(
        replace(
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
    )
    coverage_record = replace(coverage_record, points=(point,))
    sources = CoverageSourceClosure(
        coverage_record.target.identity,
        freeze_coverage_mapping(
            {"rtl/counter.sv": {"category": "rtl", "sha256": "sha256:" + "6" * 64, "text": source}}
        ),
    )
    with _open_session(tmp_path, coverage_record, sources) as session:
        result = session.query({"view": "source", "point_ids": [point.id], "context_lines": 2})

    assert result["excerpts"][0]["start_line"] == 8
    assert result["excerpts"][0]["end_line"] == 12
    assert "line 10" in result["excerpts"][0]["text"]


def test_source_view_resolves_only_previously_delivered_point_references(tmp_path):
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
    with _open_session(tmp_path, coverage_record, sources) as session:
        with pytest.raises(ValueError, match="Unknown Coverage Point reference"):
            session.query({"view": "source", "point_refs": ["point:1"]})
        points = session.query({"view": "points", "limit": 1})
        point_ref = points["points"][0]["point_ref"]
        result = session.query({"view": "source", "point_refs": [point_ref]})

    assert result["excerpts"][0]["point_ref"] == point_ref
    assert "point_id" not in result["excerpts"][0]


def test_source_view_preserves_requested_order_and_duplicates(tmp_path):
    document = _valid_document()
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    first = coverage_record.points[0]
    second = _variant_point(first, "second")
    coverage_record = replace(coverage_record, points=(first, second))
    sources = CoverageSourceClosure(
        coverage_record.target.identity,
        freeze_coverage_mapping(
            {
                "rtl/counter.sv": {
                    "category": "rtl",
                    "sha256": "sha256:" + "6" * 64,
                    "text": TEN_LINE_RTL.decode("utf-8"),
                }
            }
        ),
    )
    with _open_session(tmp_path, coverage_record, sources) as session:
        session.query({"view": "source", "point_ids": [second.id, first.id, second.id]})
        assert session.analysis_scope()["queries"][-1]["point_ids"] == [
            second.id,
            first.id,
            second.id,
        ]


def test_source_view_unknown_id_depends_on_verified_source_access(tmp_path):
    coverage_record = _coverage_record_with_waiver()

    with _open_session(tmp_path, coverage_record, None) as session:
        assert session.query({"view": "source", "point_ids": ["unknown"]}) == {
            "source_access": "report_only",
            "excerpts": [],
        }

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
    with (
        _open_session(tmp_path, coverage_record, sources) as session,
        pytest.raises(ValueError, match="Unknown Coverage Point"),
    ):
        session.query({"view": "source", "point_ids": ["unknown"]})


def test_session_enforces_the_persisted_point_ceiling(tmp_path, monkeypatch):
    from booley.flows.sim import coverage_evidence

    coverage_record = _coverage_record_with_waiver()
    point = coverage_record.points[0]
    coverage_record = replace(coverage_record, points=(point, _variant_point(point, "second")))
    monkeypatch.setattr(coverage_evidence, "MAX_POINTS", 1)

    with (
        _open_query(tmp_path, coverage_record) as query,
        pytest.raises(ValueError, match="session limit"),
    ):
        CoverageEvidenceSession(query, None)


def test_cumulative_budget_stops_unbounded_model_retrieval(tmp_path):
    coverage_record = _coverage_record_with_waiver()
    with _open_session(tmp_path, coverage_record, None, total_budget_bytes=1_500) as session:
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
    point_path = coverage_record_path.with_name("coverage.sqlite")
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
    rtl_entries = [
        *({"path": p, "sha256": "sha256:" + "a" * 64} for p in paths),
        {"path": "rtl/counter.sv", "sha256": "sha256:" + "6" * 64},
    ]
    closure = freeze_coverage_mapping({"rtl": rtl_entries, "testbench": []})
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


def test_zero_point_sources_are_fully_pageable_without_source_access_or_point_references(tmp_path):
    coverage_record, paths = _coverage_record_with_source_gaps()
    with _open_session(tmp_path, coverage_record, None) as session:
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


def test_zero_point_sources_cursor_and_budget_preserve_audit_contract(tmp_path):
    coverage_record, _paths = _coverage_record_with_source_gaps()
    with _open_session(tmp_path, coverage_record, None, total_budget_bytes=1) as session:
        assert (
            session.query({"view": "zero_point_sources"})["error"] == "evidence_budget_exhausted"
        )
        decode_coverage_evidence_audit(session.analysis_scope())
    with _open_session(tmp_path, coverage_record, None) as session:
        first = session.query({"view": "zero_point_sources", "limit": 10})
        with pytest.raises(ValueError, match="cursor"):
            session.query(
                {
                    "view": "zero_point_sources",
                    "limit": 20,
                    "cursor": "wrong:" + first["next_cursor"].split(":")[1],
                }
            )


def test_minimal_overview_retains_count(tmp_path, monkeypatch):
    from booley.flows.sim import coverage_evidence as module

    coverage_record, paths = _coverage_record_with_source_gaps()
    with _open_session(tmp_path, coverage_record, None) as session:
        full = len(json.dumps(session.query({"view": "overview"}), separators=(",", ":")))
    # Only an overview too large for one response is cut down to its rollups.
    monkeypatch.setattr(module, "MAX_RESPONSE_BYTES", full - 1)

    with _open_session(tmp_path, coverage_record, None) as session:
        minimal = session.query({"view": "overview"})["rtl_sources_without_points"]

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
    closure = freeze_coverage_mapping(
        {
            "rtl": [
                {"path": "rtl/a.sv", "sha256": "sha256:" + "6" * 64},
                {"path": "rtl/b.sv", "sha256": "sha256:" + "7" * 64},
            ],
            "testbench": coverage_record.source_closure["testbench"],
        }
    )
    branch_cap = CoverageCapability(
        record_class="branch",
        status="reported",
        attributes=freeze_coverage_mapping({"collection": "supported", "scoring": "scored_v1"}),
    )
    collector = replace(
        coverage_record.collector,
        capabilities=(*coverage_record.collector.capabilities, branch_cap),
    )
    return replace(coverage_record, points=points, source_closure=closure, collector=collector)


@pytest.mark.parametrize(
    "filters",
    [{}, {"metric": "branch"}, {"source": "rtl/a.sv"}, {"metric": "line", "source": "rtl/b.sv"}],
    ids=["none", "metric", "source", "both"],
)
def test_evidence_points_and_uncovered_command_select_the_same_points(tmp_path, filters):
    from booley.harness.coverage_cli import _iter_uncovered_points

    coverage_record = _mixed_coverage_record()
    with _open_query(tmp_path, coverage_record) as query:
        session = CoverageEvidenceSession(query, None)
        result = session.query(
            {
                "view": "points",
                "covered": False,
                "disposition": "eligible",
                "limit": 100,
                **filters,
            }
        )
        references = session.analysis_scope()["point_references"]
        evidence_ids = {references[point["point_ref"]] for point in result["points"]}
        command_ids = {
            point.id
            for point in _iter_uncovered_points(
                query, metric=filters.get("metric"), source=filters.get("source")
            )
        }
    assert evidence_ids == command_ids
    assert result["matched_points"] == len(command_ids)
    assert command_ids


def test_evidence_tool_keeps_no_copy_of_the_point_rules():
    """The covered rule and the four point filters are left to the point query."""
    import ast
    from pathlib import Path

    from booley.flows.sim import coverage_evidence
    from booley.mcp import coverage_evidence as mcp_coverage_evidence

    tree = ast.parse(Path(coverage_evidence.__file__).read_text(encoding="utf-8"))
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    comparisons = [ast.unparse(node) for node in ast.walk(tree) if isinstance(node, ast.Compare)]
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    mcp_tree = ast.parse(Path(mcp_coverage_evidence.__file__).read_text(encoding="utf-8"))
    mcp_imported = {
        alias.name
        for node in ast.walk(mcp_tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }

    assert "hits_by_run" not in attributes
    assert not [
        text
        for text in comparisons
        if "identity.metric" in text or "identity.source" in text or '["kind"]' in text
    ]
    assert {"CoveragePointQuery", "COVERAGE_POINT_QUERY_CONTRACT"} <= imported
    assert "coverage_point_query_from_record" not in imported
    assert "CoverageRecord" not in imported
    assert "coverage_point_matches" not in imported
    assert "open_coverage_point_query" in mcp_imported


class _SpyPointQuery:
    """Thin CoveragePointQuery spy with remapped ordinals and call tracking."""

    def __init__(self, inner, *, ordinal=42, total_points_override=None):
        self._inner = inner
        self._ordinal = ordinal
        self._total_points_override = total_points_override
        self.calls = {"overview": 0, "points": 0, "source": 0, "zero_point_sources": 0, "close": 0}
        self.metadata_reads = 0
        self.fail_next = None

    @property
    def metadata(self):
        self.metadata_reads += 1
        meta = self._inner.metadata
        if self._total_points_override is not None:
            return replace(meta, total_points=self._total_points_override)
        return meta

    def _maybe_fail(self):
        if self.fail_next is not None:
            message, self.fail_next = self.fail_next, None
            raise CoveragePointQueryError(message)

    def overview(self, *, max_source_groups=100, gap_preview=50):
        self.calls["overview"] += 1
        self._maybe_fail()
        return self._inner.overview(max_source_groups=max_source_groups, gap_preview=gap_preview)

    def points(self, **kwargs):
        self.calls["points"] += 1
        self._maybe_fail()
        page = self._inner.points(**kwargs)
        items = tuple(IndexedCoveragePoint(self._ordinal, item.point) for item in page.items)
        return replace(page, items=items)

    def source(self, point_ids, sources, *, context_lines=8):
        self.calls["source"] += 1
        self._maybe_fail()
        view = self._inner.source(point_ids, sources, context_lines=context_lines)
        excerpts = tuple(replace(e, ordinal=self._ordinal) for e in view.excerpts)
        return CoverageSourceView(view.source_access, excerpts)

    def zero_point_sources(self, *, offset=0, limit=50):
        self.calls["zero_point_sources"] += 1
        self._maybe_fail()
        return self._inner.zero_point_sources(offset=offset, limit=limit)

    def close(self):
        self.calls["close"] += 1
        self._inner.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


def test_session_queries_through_bounded_point_query_and_closes(tmp_path):
    document = _valid_document()
    record = decode_document(document, DurableTargetIdentity(document["target"]["identity"]))
    point = record.points[0]
    sources = CoverageSourceClosure(
        record.target.identity,
        freeze_coverage_mapping(
            {
                "rtl/counter.sv": {
                    "category": "rtl",
                    "sha256": "sha256:" + "6" * 64,
                    "text": TEN_LINE_RTL.decode("utf-8"),
                }
            }
        ),
    )
    with _open_query(tmp_path, record) as inner:
        spy = _SpyPointQuery(inner, ordinal=42)
        assert not hasattr(spy.metadata, "points")
        session = CoverageEvidenceSession(spy, sources)

        assert session.query({"view": "overview"})["source_access"] == "verified"
        page = session.query({"view": "points", "limit": 1})
        assert page["points"][0]["point_ref"] == "point:42"
        assert "id" not in page["points"][0]
        src = session.query({"view": "source", "point_refs": ["point:42"]})
        assert src["excerpts"][0]["point_ref"] == "point:42"
        assert "point_id" not in src["excerpts"][0]
        assert session.query({"view": "zero_point_sources"})["paths"] == []
        assert spy.calls == {
            "overview": 1,
            "points": 1,
            "source": 1,
            "zero_point_sources": 1,
            "close": 0,
        }

        spy.fail_next = "query boom"
        with pytest.raises(CoverageEvidenceError, match="query boom"):
            session.query({"view": "overview"})

        session.close()
        assert spy.calls["close"] == 1
        with pytest.raises(CoverageEvidenceError, match="closed"):
            session.query({"view": "overview"})
        reads_before = spy.metadata_reads
        scope = session.analysis_scope()
        assert spy.metadata_reads == reads_before
        assert scope["total_points"] == 1
        assert scope["point_references"] == {"point:42": point.id}
        assert decode_coverage_evidence_audit(scope).analysis_scope["total_points"] == 1


def _make_tracked_open(events: list[tuple[str, int]], inflate: list[bool]):
    counter = 0

    def tracked_open(path):
        nonlocal counter
        counter += 1
        query_id = counter
        events.append(("open", query_id))
        inner = open_coverage_point_query(path)
        spy = _SpyPointQuery(inner, total_points_override=MAX_POINTS + 1 if inflate[0] else None)
        orig_close = spy.close

        def record_close():
            events.append(("close", query_id))
            orig_close()

        spy.close = record_close
        return spy

    return tracked_open


def test_bound_tool_closes_queries_on_setup_error_and_key_switch(
    tmp_path, monkeypatch, fresh_evidence_session
):
    from booley.mcp import coverage_evidence as mcp_coverage_evidence

    record_path = source_project(tmp_path, TEN_LINE_RTL)
    events: list[tuple[str, int]] = []
    inflate = [False]
    # Wraps open_coverage_point_query to observe handle open/close ordering across key switches.
    monkeypatch.setattr(
        mcp_coverage_evidence, "open_coverage_point_query", _make_tracked_open(events, inflate)
    )
    monkeypatch.setenv("BOOLEY_COVERAGE_RECORD", str(record_path))
    monkeypatch.setenv("BOOLEY_COVERAGE_PROJECT", str(tmp_path))
    monkeypatch.setenv("BOOLEY_COVERAGE_AUDIT", str(tmp_path / "audit1.json"))
    mcp_coverage_evidence.query_active_coverage_evidence({"view": "overview"})
    assert events == [("open", 1)]

    monkeypatch.setenv("BOOLEY_COVERAGE_AUDIT", str(tmp_path / "audit2.json"))
    mcp_coverage_evidence.query_active_coverage_evidence({"view": "overview"})
    assert events == [("open", 1), ("close", 1), ("open", 2)]

    inflate[0] = True
    monkeypatch.setenv("BOOLEY_COVERAGE_AUDIT", str(tmp_path / "audit3.json"))
    with pytest.raises(CoverageEvidenceError, match="session limit"):
        mcp_coverage_evidence.query_active_coverage_evidence({"view": "overview"})
    assert events == [
        ("open", 1),
        ("close", 1),
        ("open", 2),
        ("close", 2),
        ("open", 3),
        ("close", 3),
    ]

    inflate[0] = False
    bad_snapshot = tmp_path / "bad-snapshot.json"
    bad_snapshot.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("BOOLEY_COVERAGE_SOURCE_SNAPSHOT", str(bad_snapshot))
    monkeypatch.setenv("BOOLEY_COVERAGE_AUDIT", str(tmp_path / "audit4.json"))
    with pytest.raises(ValueError):
        mcp_coverage_evidence.query_active_coverage_evidence({"view": "overview"})
    assert events[-2:] == [("open", 4), ("close", 4)]

    monkeypatch.delenv("BOOLEY_COVERAGE_SOURCE_SNAPSHOT")
    audit5 = tmp_path / "audit5.json"
    monkeypatch.setenv("BOOLEY_COVERAGE_AUDIT", str(audit5))
    mcp_coverage_evidence.query_active_coverage_evidence({"view": "overview"})
    with pytest.raises(CoverageEvidenceError, match="view must be overview"):
        mcp_coverage_evidence.query_active_coverage_evidence({"view": "bad"})
    assert events[-2:] == [("open", 5), ("close", 5)]
    terminal_audit = json.loads(audit5.read_text(encoding="utf-8"))
    assert terminal_audit["total_points"] == 1
    assert "view must be overview" in terminal_audit["terminal_error"]


def test_mcp_dispatch_points_page_stays_within_response_budget(
    tmp_path, monkeypatch, fresh_evidence_session
):
    from booley.flows.sim.coverage_record import (
        CoverageRecord,
        encode_coverage_point,
        encode_coverage_point_id,
    )
    from booley.flows.sim.coverage_sqlite import (
        open_coverage_sqlite_query,
        publish_coverage_record,
    )
    from booley.mcp._protocol_handlers import dispatch_coverage_evidence

    record_path = source_project(tmp_path, TEN_LINE_RTL)
    with open_coverage_sqlite_query(record_path) as query:
        meta = query.metadata
        base_point = query.points(limit=1).items[0].point
    base_identity_doc = encode_coverage_point(base_point)["identity"]
    assert isinstance(base_identity_doc, dict)
    padded_key = "k" * 200
    points = []
    for index in range(100):
        collector = {**base_point.identity.collector, "native_key": f"{padded_key}-{index:03d}"}
        identity = replace(base_point.identity, collector=freeze_coverage_mapping(collector))
        point_id = encode_coverage_point_id({**base_identity_doc, "collector": collector})
        points.append(replace(base_point, id=point_id, identity=identity))
    rollups = tuple(
        replace(rollup, total_points=100, eligible_points=100, covered_points=100)
        for rollup in meta.rollups
    )
    record = CoverageRecord(
        coverage_record_id=meta.coverage_record_id,
        invocation=meta.invocation,
        target=meta.target,
        collector=meta.collector,
        build=meta.build,
        coverage_window=meta.coverage_window,
        fingerprints=meta.fingerprints,
        source_closure=meta.source_closure,
        declared_tests=meta.declared_tests,
        selected_tests=meta.selected_tests,
        runs=meta.runs,
        artifacts=meta.artifacts,
        normalization=meta.normalization,
        points=tuple(points),
        rollups=rollups,
        collection=meta.collection,
        findings=meta.findings,
        evaluation=meta.evaluation,
    )
    target_dir = record_path.parent
    record_path.unlink()
    (target_dir / "coverage.sqlite").unlink()
    record_path = publish_coverage_record(target_dir, record).coverage_record
    audit_path = tmp_path / "audit.json"
    monkeypatch.setenv("BOOLEY_COVERAGE_RECORD", str(record_path))
    monkeypatch.setenv("BOOLEY_COVERAGE_PROJECT", str(tmp_path))
    monkeypatch.setenv("BOOLEY_COVERAGE_AUDIT", str(audit_path))

    content = dispatch_coverage_evidence({"view": "points", "limit": 100})
    wire_bytes = len(content[0].text.encode("utf-8"))
    parsed = json.loads(content[0].text)
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    assert len(parsed["points"]) == 100
    assert len(json.dumps(parsed, sort_keys=True).encode("utf-8")) > MAX_RESPONSE_BYTES
    assert wire_bytes <= MAX_RESPONSE_BYTES
    assert wire_bytes == audit["evidence_bytes_delivered"]


def test_source_closure_helpers_accept_metadata_without_points(tmp_path):
    record_path = source_project(tmp_path, TEN_LINE_RTL)
    query = open_coverage_point_query(record_path)
    metadata = query.metadata
    query.close()

    assert not hasattr(metadata, "points")
    closure = coverage_sources(metadata, tmp_path)
    assert closure is not None
    assert verified_source_snapshot(metadata, closure) is not None
    tampered = CoverageSourceClosure(
        closure.target_identity,
        freeze_coverage_mapping(
            {
                name: {**entry, "sha256": "sha256:" + "0" * 64}
                for name, entry in closure.files.items()
            }
        ),
    )
    assert verified_source_snapshot(metadata, tampered) is None

    record = _coverage_record_with_waiver()
    for fn in (coverage_sources, verified_source_snapshot):
        hint = get_type_hints(fn)["coverage_record"]
        assert isinstance(metadata, hint)
        assert isinstance(record, hint)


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
