"""Cases from ``test_coverage_sqlite.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from booley.flows.sim import coverage_point_query as cpq
from booley.flows.sim.coverage_analysis_input import CoverageSourceClosure
from booley.flows.sim.coverage_evidence import CoverageEvidenceSession
from booley.flows.sim.coverage_policy import evaluate_coverage_record
from booley.flows.sim.coverage_record import CoverageRecord
from tests.flows.sim.test_coverage_point_query import _INVALID_QUERY_CASES
from tests.flows.sim.test_coverage_sqlite import _CRIT50, _ew, _pt, _rec, _rewrite, _rich


def _parity_case(tmp_path: Path, name: str) -> tuple[CoverageRecord, CoverageSourceClosure]:
    rich, sources = _rich(tmp_path / f"src_{name}")
    ew = _ew(tmp_path)
    if name in {"rich_waived_and_stale", "scored_pass_and_tampered_derived"}:
        return rich, sources
    if name == "incomplete_collection":
        return evaluate_coverage_record(
            _rec(
                rich.points[:2], rtl=("rtl/counter.sv", "rtl/aux.sv"), col_status="collector_error"
            ),
            _CRIT50,
            ew,
        ), sources
    if name == "empty_denominator":
        w = replace(rich.points[0], disposition=rich.points[1].disposition)
        return evaluate_coverage_record(_rec((w,), rtl=("rtl/counter.sv",)), _CRIT50, ew), sources
    if name == "suite_mismatch":
        return evaluate_coverage_record(
            _rec(rich.points[:2], rtl=("rtl/counter.sv",), selected=("reset",)), _CRIT50, ew
        ), sources
    return _rec(
        rich.points,
        rtl=("rtl/counter.sv", "rtl/aux.sv", "rtl/gap_a.sv", "rtl/gap_z.sv"),
        findings=rich.findings,
    ), sources


@pytest.mark.parametrize(
    "fixture_name",
    [
        "rich_waived_and_stale",
        "scored_pass_and_tampered_derived",
        "incomplete_collection",
        "empty_denominator",
        "suite_mismatch",
        "not_requested",
    ],
)
def test_sqlite_query_and_evidence_session_across_record_states(
    tmp_path: Path, fixture_name: str
) -> None:
    from booley.flows.sim import coverage_sqlite as sq

    record, sources = _parity_case(tmp_path, fixture_name)
    sq_p = sq.publish_coverage_sqlite_record(tmp_path / f"sq_{fixture_name}", record)
    if fixture_name == "scored_pass_and_tampered_derived":
        _rewrite(
            sq_p.coverage_record,
            lambda d: d.update(rollups=[], evaluation={**d["evaluation"], "status": "fail"}),
        )

    with sq.open_coverage_sqlite_query(sq_p.coverage_record) as sq_q:
        assert sq_q.metadata.total_points == len(record.points)
        assert sq_q.metadata.findings == record.findings
        if fixture_name == "scored_pass_and_tampered_derived":
            assert sq_q.metadata.rollups == record.rollups
            assert sq_q.metadata.evaluation["status"] == "pass"
        elif fixture_name == "incomplete_collection":
            assert sq_q.metadata.rollups == ()
        else:
            assert sq_q.metadata.rollups == record.rollups
            assert sq_q.metadata.evaluation == record.evaluation
        _assert_sqlite_views_and_session(sq_q, record, sources, fixture_name)
    sq_q.close()
    assert sq_q.metadata.coverage_record_id == record.coverage_record_id
    with pytest.raises(cpq.CoveragePointQueryError, match="closed"):
        sq_q.points()
    if fixture_name == "not_requested":
        _check_unsorted_subject_listing(tmp_path)


def _assert_sqlite_views_and_session(
    sq_q: cpq.CoveragePointQuery, record: Any, sources: CoverageSourceClosure, fixture_name: str
) -> None:
    ov = sq_q.overview(max_source_groups=100, gap_preview=50)
    assert sum(ov.point_counts.values()) == len(record.points)
    assert sq_q.overview(max_source_groups=0, gap_preview=0).uncovered_eligible_by_source == ()
    assert sq_q.zero_point_sources(offset=2**63, limit=5).paths == ()
    page_id = sq_q.points(order="id", limit=100)
    ids = [i.point.id for i in page_id.items]
    assert ids == sorted(p.id for p in record.points)
    assert sq_q.points(order="listing", limit=100).matched_points == len(record.points)
    assert sq_q.points(limit=0).items == ()
    assert sq_q.points(offset=2**63, limit=10).items == ()
    assert sq_q.points(point_ids=()).items == ()
    picked = sq_q.points(point_ids=(ids[-1], "cp1:missing", ids[-1], ids[0]), order="listing")
    assert {i.point.id for i in picked.items} == {ids[0], ids[-1]}
    sample = [ids[0], ids[-1], ids[0]]
    assert sq_q.source(sample, None).source_access == "report_only"
    src_view = sq_q.source(sample, sources, context_lines=0)
    assert src_view.source_access == "verified" and len(src_view.excerpts) == 3
    session = CoverageEvidenceSession(sq_q, sources)
    assert sum(session.query({"view": "overview"})["point_counts"].values()) == len(record.points)
    page = session.query({"view": "points", "limit": 2})
    assert len(page["points"]) == min(2, len(record.points))
    assert (
        session.query({"view": "source", "point_refs": ["point:1"], "context_lines": 2})[
            "source_access"
        ]
        == "verified"
    )
    assert isinstance(session.query({"view": "zero_point_sources", "limit": 10})["paths"], list)
    assert session.analysis_scope()["total_points"] == len(record.points)
    if fixture_name == "rich_waived_and_stale":
        for method, args, kwargs in _INVALID_QUERY_CASES:
            with pytest.raises(cpq.CoveragePointQueryError):
                getattr(sq_q, method)(*args, **kwargs)


def _check_unsorted_subject_listing(tmp_path: Path) -> None:
    from booley.flows.sim import coverage_sqlite as sq

    p1 = _pt("rtl/counter.sv", 2, subj={"z": [1, 2], "a": [3, 4]})
    p2 = _pt("rtl/counter.sv", 2, subj={"z": [0], "a": [9]})
    raw_p1 = replace(p1, identity=replace(p1.identity, subject={"z": [1, 2], "a": [3, 4]}))
    raw_p2 = replace(p2, identity=replace(p2.identity, subject={"z": [0], "a": [9]}))
    unsorted = _rec((raw_p1, raw_p2), rtl=("rtl/counter.sv",))
    sq_u = sq.publish_coverage_sqlite_record(tmp_path / "sq_unsorted", unsorted)
    with sq.open_coverage_sqlite_query(sq_u.coverage_record) as su:
        items = su.points(order="listing", limit=10).items
        assert [i.point.id for i in items] == [p1.id, p2.id]
