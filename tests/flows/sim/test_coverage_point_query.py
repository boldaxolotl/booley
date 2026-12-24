"""The one rule for which Coverage Points count as uncovered, and the point filters."""

from __future__ import annotations

import itertools
import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from booley.flows.sim import coverage_point_query_contract as cpq
from booley.flows.sim.coverage_analysis_input import (
    CoverageAnalysisError,
    CoverageSourceClosure,
    open_coverage_point_query,
)
from booley.flows.sim.coverage_json import content_digest, freeze_coverage_mapping
from booley.flows.sim.coverage_point_query_contract import coverage_point_detail
from booley.flows.sim.coverage_record import (
    CoverageCapability,
    CoverageFinding,
    CoveragePoint,
    CoveragePointIdentity,
    CoverageRecord,
    DurableTargetIdentity,
    encode_coverage_point_id,
)
from booley.flows.sim.coverage_source_gaps import GAP_CODE
from booley.flows.sim.coverage_sqlite import open_coverage_sqlite_query, publish_coverage_record
from tests.flows.sim.coverage_record_test_support import decode_document, drop_manifest_member
from tests.flows.sim.test_coverage_record import _valid_document


def _point(
    source: str,
    line: int,
    metric: str = "line",
    *,
    end_line: int | None = None,
    subject: dict[str, object] | None = None,
    hits: dict[str, int] | None = None,
    kind: str = "eligible",
    hierarchy: str = "TOP.counter",
) -> CoveragePoint:
    """Build one in-memory point; ``hits`` empty means never hit."""
    identity = {
        "metric": metric,
        "location": {
            "source": source,
            "start": {"line": line, "column": 1},
            "end": {"line": line if end_line is None else end_line, "column": 9},
        },
        "hierarchy": hierarchy,
        "subject": {"basic_block": 0} if subject is None else subject,
        "collector": {"record_type": f"v_{metric}", "native_key": f"{line}:{metric}"},
    }
    disposition: dict[str, object] = {"kind": kind}
    if kind == "waived":
        disposition.update(
            reason="excluded",
            waiver_file="coverage-waivers/rtl/waived.toml",
            waiver_fingerprint=f"sha256:{'a' * 64}",
            provenance="approved_waiver",
        )
    return CoveragePoint(
        id=encode_coverage_point_id(identity),
        identity=CoveragePointIdentity(
            metric=metric,
            location=freeze_coverage_mapping(identity["location"]),
            hierarchy=hierarchy,
            subject=freeze_coverage_mapping(identity["subject"]),
            collector=freeze_coverage_mapping(identity["collector"]),
        ),
        hits_by_run=hits or {},
        disposition=freeze_coverage_mapping(disposition),
    )


def _ids(points: Iterable[CoveragePoint]) -> list[str]:
    return [point.id for point in points]


_QUERY_SEQ = itertools.count(1)


@contextmanager
def _open_sqlite_query(tmp_path: Path, record: CoverageRecord) -> Iterator[cpq.CoveragePointQuery]:
    paths = publish_coverage_record(tmp_path / f"rec_{next(_QUERY_SEQ)}", record)
    with open_coverage_sqlite_query(paths.coverage_record) as query:
        yield query


def _query_uncovered(
    tmp_path: Path,
    points: Iterable[CoveragePoint],
    *,
    metric: str | None = None,
    source: str | None = None,
) -> tuple[list[CoveragePoint], int]:
    with _open_sqlite_query(tmp_path, _record_with(tuple(points))) as query:
        page = query.points(
            metric=metric,
            source=source,
            covered=False,
            disposition="eligible",
            order="listing",
            limit=cpq.COVERAGE_POINT_QUERY_CONTRACT.max_point_limit,
        )
        waived = query.points(
            metric=metric, source=source, covered=False, disposition="waived", offset=0, limit=0
        ).matched_points
    return [item.point for item in page.items], waived


def test_uncovered_points_helper_is_retired() -> None:
    from dataclasses import fields

    from booley.flows.sim import coverage_json, coverage_record_types, coverage_sqlite

    for name in (
        "uncovered_points",
        "UncoveredPoints",
        "StoreCoveragePointQuery",
        "coverage_point_query_from_record",
        "coverage_point_covered",
        "coverage_point_matches",
    ):
        assert not hasattr(cpq, name), name
    for name in (
        "_LEGACY_GZIP_POINT_STORE_SCHEMA",
        "_LEGACY_GZIP_POINT_STORE_NAME",
        "MAX_UNCOMPRESSED_BYTES",
        "_publish_legacy_gzip_record",
        "_load_legacy_gzip_record",
        "decode_coverage_record",
    ):
        assert not hasattr(coverage_sqlite, name), name
    assert not hasattr(coverage_json, "POINT_STORE_LINE_JSON")
    ref_fields = {f.name for f in fields(coverage_record_types.CoveragePointStoreReference)}
    assert "uncompressed_bytes" not in ref_fields


def test_uncovered_points_are_eligible_never_hit_sorted_by_source_line_metric(
    tmp_path: Path,
) -> None:
    zeta = _point("rtl/zeta.sv", 3)
    late = _point("rtl/alpha.sv", 20)
    early_toggle = _point("rtl/alpha.sv", 4, "toggle", subject={"bit": "q[0]:0->1"})
    early_branch = _point("rtl/alpha.sv", 4, "branch", subject={"outcome": "else"})
    early_line = _point("rtl/alpha.sv", 4)
    hit = _point("rtl/alpha.sv", 1, hits={"run:a": 2})
    # Lines compare as numbers, not text: 9 sorts before 10.
    nine = _point("rtl/beta.sv", 9)
    ten = _point("rtl/beta.sv", 10)

    selected, waived_omitted = _query_uncovered(
        tmp_path, [zeta, ten, late, hit, early_toggle, nine, early_line, early_branch]
    )

    assert _ids(selected) == _ids([early_branch, early_line, early_toggle, late, nine, ten, zeta])
    assert waived_omitted == 0


def test_equal_source_line_metric_ties_break_deterministically(tmp_path: Path) -> None:
    inner = _point("rtl/a.sv", 5, hierarchy="TOP.a.inner", subject={"basic_block": 0})
    outer_two = _point("rtl/a.sv", 5, hierarchy="TOP.a", subject={"basic_block": 2})
    outer_one = _point("rtl/a.sv", 5, hierarchy="TOP.a", subject={"basic_block": 1})

    forward, _ = _query_uncovered(tmp_path, [inner, outer_two, outer_one])
    backward, _ = _query_uncovered(tmp_path, [outer_one, outer_two, inner])

    assert _ids(forward) == _ids([outer_one, outer_two, inner])
    assert _ids(backward) == _ids(forward)


def test_waived_and_unscored_points_are_left_out_and_waived_counted(tmp_path: Path) -> None:
    listed = _point("rtl/a.sv", 1)
    waived = _point("rtl/a.sv", 2, kind="waived")
    waived_too = _point("rtl/a.sv", 3, "branch", kind="waived")
    # A waived point that was hit would never have been listed, so it is not counted.
    waived_hit = _point("rtl/a.sv", 4, kind="waived", hits={"run:a": 1})
    unscored = _point("tb/tb.sv", 7, kind="unscored")

    selected, waived_omitted = _query_uncovered(
        tmp_path, [waived, listed, waived_too, waived_hit, unscored]
    )

    assert _ids(selected) == _ids([listed])
    assert waived_omitted == 2


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({}, ["a-branch", "a-line", "b-branch", "b-line"]),
        ({"metric": "branch"}, ["a-branch", "b-branch"]),
        ({"source": "rtl/b.sv"}, ["b-branch", "b-line"]),
        ({"metric": "branch", "source": "rtl/b.sv"}, ["b-branch"]),
        ({"source": "rtl/b.s"}, []),
        ({"metric": "Branch"}, []),
        ({"metric": "toggle", "source": "rtl/a.sv"}, []),
    ],
    ids=["none", "metric", "source", "both", "source-near-miss", "metric-case", "disjoint"],
)
def test_metric_and_source_filters_match_exactly_and_combine(
    tmp_path: Path, filters: dict[str, str], expected: list[str]
) -> None:
    named = {
        "a-line": _point("rtl/a.sv", 1),
        "a-branch": _point("rtl/a.sv", 1, "branch", subject={"outcome": "if"}),
        "b-line": _point("rtl/b.sv", 1),
        "b-branch": _point("rtl/b.sv", 1, "branch", subject={"outcome": "if"}),
    }

    selected, _ = _query_uncovered(tmp_path, named.values(), **filters)

    assert _ids(selected) == _ids([named[name] for name in expected])


def test_filters_also_narrow_the_waived_count(tmp_path: Path) -> None:
    points = [
        _point("rtl/a.sv", 1, kind="waived"),
        _point("rtl/a.sv", 2, "branch", kind="waived"),
        _point("rtl/b.sv", 3, kind="waived"),
    ]

    assert _query_uncovered(tmp_path, points, metric="line")[1] == 2
    assert _query_uncovered(tmp_path, points, source="rtl/a.sv")[1] == 2
    assert _query_uncovered(tmp_path, points, metric="line", source="rtl/a.sv")[1] == 1
    assert _query_uncovered(tmp_path, points, metric="toggle")[1] == 0


def test_no_uncovered_points_gives_an_empty_selection(tmp_path: Path) -> None:
    selected, waived_omitted = _query_uncovered(
        tmp_path, [_point("rtl/a.sv", 1, hits={"run:a": 3})]
    )

    assert selected == []
    assert waived_omitted == 0
    assert _query_uncovered(tmp_path, []) == ([], 0)


@pytest.mark.parametrize(
    ("subject", "detail"),
    [
        ({"outcome": "if"}, "if"),
        ({"bit": "wr_ptr[2]:1->0"}, "wr_ptr[2]:1->0"),
        ({"basic_block": 0}, "0"),
        ({"basic_block": ""}, "-"),
    ],
    ids=["text", "bit", "number", "empty"],
)
def test_point_detail_is_the_subject_value_as_text(
    subject: dict[str, object], detail: str
) -> None:
    assert coverage_point_detail(_point("rtl/a.sv", 1, subject=subject)) == detail


_TARGET_ID = DurableTargetIdentity("acme:demo:counter:1.0#sim_counter")


def _record_with(
    points: tuple[CoveragePoint, ...],
    *,
    rtl_paths: tuple[str, ...] = ("rtl/counter.sv",),
    findings: tuple[CoverageFinding, ...] = (),
) -> CoverageRecord:
    base = decode_document(_valid_document())
    extra_rtl = tuple(
        dict.fromkeys(
            p.identity.source
            for p in points
            if p.disposition["kind"] in {"eligible", "waived"}
            and p.identity.source not in rtl_paths
        )
    )
    all_rtl = (*rtl_paths, *extra_rtl)
    closure = freeze_coverage_mapping(
        {
            "rtl": [{"path": path, "sha256": f"sha256:{'6' * 64}"} for path in all_rtl],
            "testbench": base.source_closure["testbench"],
        }
    )
    known_runs = {run.id for run in base.runs}
    extra_run_ids = tuple(
        dict.fromkeys(r for p in points for r in p.hits_by_run if r not in known_runs)
    )
    extra_runs = tuple(
        replace(
            base.runs[0],
            id=run_id,
            test=run_id.removeprefix("run:"),
            test_run=run_id.removeprefix("run:"),
        )
        for run_id in extra_run_ids
    )
    extra_tests = tuple(run.test for run in extra_runs if run.test not in base.declared_tests)
    existing_caps = {cap.record_class for cap in base.collector.capabilities}
    extra_caps = tuple(
        CoverageCapability(
            record_class=m,
            status="reported",
            attributes=freeze_coverage_mapping(
                {"collection": "supported", "scoring": "scored_v1"}
            ),
        )
        for m in dict.fromkeys(
            p.identity.metric for p in points if p.identity.metric not in existing_caps
        )
    )
    collector = replace(base.collector, capabilities=(*base.collector.capabilities, *extra_caps))
    return replace(
        base,
        points=points,
        declared_tests=(*base.declared_tests, *extra_tests),
        selected_tests=(*base.selected_tests, *extra_tests),
        runs=(*base.runs, *extra_runs),
        collector=collector,
        source_closure=closure,
        findings=findings,
    )


def _source_closure(files: dict[str, str]) -> CoverageSourceClosure:
    entries: dict[str, object] = {}
    for path, text in files.items():
        entries[path] = {
            "category": "rtl",
            "sha256": content_digest(text.encode("utf-8")),
            "text": text,
        }
    return CoverageSourceClosure(str(_TARGET_ID), freeze_coverage_mapping(entries))


def _persist_record(tmp_path: Path, record: CoverageRecord) -> Path:
    invocation = tmp_path / "reports" / "sim" / str(record.invocation["id"])
    target_dir = invocation / "targets" / record.target.selector
    paths = publish_coverage_record(target_dir, record)
    projection = {
        "$schema": "booley.simulation-projection/v5",
        "flow": "sim",
        "mode": "simulate",
        "passed": True,
        "inconclusive": False,
        "tests": [],
        "test_runs": [],
        "simulation_record_id": "12345678-1234-4234-9234-123456789abc",
        "target": record.target.selector,
        "target_identity": record.target.identity,
        "collection": record.collection["status"],
        "evaluation": record.evaluation["status"],
        "coverage_record": "coverage.json",
        "complete": True,
    }
    (target_dir / "simulation.json").write_bytes(
        (json.dumps(projection, sort_keys=True) + "\n").encode("utf-8")
    )
    return paths.coverage_record


def test_overview_aggregates_counts_and_source_groups(tmp_path: Path) -> None:
    points = (
        _point("rtl/b.sv", 1),
        _point("rtl/a.sv", 2),
        _point("rtl/a.sv", 3, "branch", subject={"outcome": "if"}),
        _point("rtl/c.sv", 4),
        _point("rtl/c.sv", 5),
        _point("rtl/d.sv", 6, hits={"run:reset": 1}),
        _point("rtl/e.sv", 7, kind="waived"),
        _point("tb/tb.sv", 8, kind="unscored"),
    )
    findings = (
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/1/path", "gap 1"),
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/0/path", "gap 0"),
    )
    record = _record_with(points, rtl_paths=("rtl/gap_a.sv", "rtl/gap_b.sv"), findings=findings)

    with _open_sqlite_query(tmp_path, record) as query:
        assert query.metadata.total_points == 8

        first = query.overview(max_source_groups=2, gap_preview=1)
        assert dict(first.point_counts) == {"eligible": 6, "unscored": 1, "waived": 1}
        assert dict(first.uncovered_eligible_by_metric) == {"branch": 1, "line": 4}
        assert first.uncovered_eligible_by_source == (("rtl/a.sv", 2), ("rtl/c.sv", 2))
        assert first.uncovered_source_groups_omitted == 1
        assert first.zero_point_sources == cpq.ZeroPointSourcesPage(
            total_sources=2, paths=("rtl/gap_a.sv",), offset=0, has_more=True
        )

        second = query.overview(max_source_groups=0, gap_preview=0)
        assert second.uncovered_eligible_by_source == ()
        assert second.uncovered_source_groups_omitted == 3
        assert second.zero_point_sources == cpq.ZeroPointSourcesPage(
            total_sources=2, paths=(), offset=0, has_more=True
        )


def test_points_filters_ordering_and_stable_ordinals(tmp_path: Path) -> None:
    p_zeta = _point("rtl/z.sv", 2)
    p_alpha_late = _point("rtl/a.sv", 10)
    p_alpha_early = _point("rtl/a.sv", 2, "branch", subject={"outcome": "if"})
    p_hit = _point("rtl/a.sv", 1, hits={"run:r": 2})
    record = _record_with((p_zeta, p_alpha_late, p_alpha_early, p_hit))
    with _open_sqlite_query(tmp_path, record) as query:
        all_id = query.points(order="id", limit=10)
        expected_ordinals = {
            point.id: idx for idx, point in enumerate(sorted(record.points, key=lambda p: p.id), 1)
        }
        assert [item.ordinal for item in all_id.items] == [1, 2, 3, 4]
        assert [item.point.id for item in all_id.items] == sorted(expected_ordinals)

        all_listing = query.points(order="listing", limit=10)
        assert [item.point.id for item in all_listing.items] == [
            p_hit.id,
            p_alpha_early.id,
            p_alpha_late.id,
            p_zeta.id,
        ]
        assert [item.ordinal for item in all_listing.items] == [
            expected_ordinals[item.point.id] for item in all_listing.items
        ]

        page1_id = query.points(covered=False, order="id", offset=0, limit=1)
        page2_id = query.points(covered=False, order="id", offset=1, limit=1)
        page1_list = query.points(covered=False, order="listing", offset=0, limit=1)
        page2_list = query.points(covered=False, order="listing", offset=1, limit=1)

        assert [item.point.id for item in query.points(covered=True).items] == [p_hit.id]
        assert page1_id.matched_points == 3 and page2_id.has_more is True
        assert [page1_list.items[0].point.id, page2_list.items[0].point.id] == [
            p_alpha_early.id,
            p_alpha_late.id,
        ]
        assert [
            item.point.id for item in query.points(metric="branch", source="rtl/a.sv").items
        ] == [p_alpha_early.id]


def test_points_boundary_semantics(tmp_path: Path) -> None:
    p_a = _point("rtl/a.sv", 5)
    p_b = _point("rtl/b.sv", 2, "branch", subject={"outcome": "else"})
    p_w = _point("rtl/a.sv", 9, kind="waived")
    with _open_sqlite_query(tmp_path, _record_with((p_a, p_b, p_w))) as query:
        empty_ids = query.points(point_ids=())
        assert empty_ids == cpq.CoveragePointPage(
            matched_points=0, items=(), offset=0, has_more=False
        )

        dedup = query.points(point_ids=(p_b.id, "cp1:missing", p_b.id, p_a.id), order="listing")
        assert dedup.matched_points == 2
        assert [item.point.id for item in dedup.items] == [p_a.id, p_b.id]

        hi, lo = sorted((p_a.id, p_b.id), reverse=True)
        id_ordered = query.points(point_ids=(hi, lo), order="id")
        assert [item.point.id for item in id_ordered.items] == [lo, hi]

        filtered_ids = query.points(point_ids=(p_a.id, p_w.id), disposition="eligible")
        assert [item.point.id for item in filtered_ids.items] == [p_a.id]

        zero_limit = query.points(limit=0)
        assert zero_limit == cpq.CoveragePointPage(
            matched_points=3, items=(), offset=0, has_more=True
        )

        past_end = query.points(offset=99, limit=10)
        assert past_end == cpq.CoveragePointPage(
            matched_points=3, items=(), offset=99, has_more=False
        )


_INVALID_QUERY_CASES: tuple[tuple[str, tuple[object, ...], dict[str, object]], ...] = (
    ("overview", (), {"max_source_groups": True}),
    ("overview", (), {"max_source_groups": -1}),
    ("overview", (), {"max_source_groups": 101}),
    ("overview", (), {"gap_preview": False}),
    ("overview", (), {"gap_preview": 101}),
    ("points", (), {"offset": True}),
    ("points", (), {"offset": -1}),
    ("points", (), {"limit": False}),
    ("points", (), {"limit": 101}),
    ("points", (), {"metric": 123}),
    ("points", (), {"source": 123}),
    ("points", (), {"covered": 1}),
    ("points", (), {"disposition": "unknown"}),
    ("points", (), {"order": "random"}),
    ("points", (), {"point_ids": "cp1:bare"}),
    ("points", (), {"point_ids": memoryview(b"")}),
    ("points", (), {"point_ids": ["cp1:dup"] * 101}),
    ("points", (), {"point_ids": [123]}),
    ("source", ((), None), {}),
    ("source", ("cp1:bare", None), {}),
    ("source", (["cp1:dup"] * 11, None), {}),
    ("source", (["cp1:x"], None), {"context_lines": True}),
    ("source", (["cp1:x"], None), {"context_lines": -1}),
    ("source", (["cp1:x"], None), {"context_lines": 21}),
    ("zero_point_sources", (), {"offset": True}),
    ("zero_point_sources", (), {"offset": -1}),
    ("zero_point_sources", (), {"limit": False}),
    ("zero_point_sources", (), {"limit": 101}),
)


def test_query_validation_rejects_booleans_and_out_of_bound_arguments(tmp_path: Path) -> None:
    with _open_sqlite_query(tmp_path, _record_with((_point("rtl/a.sv", 1),))) as query:
        for method, args, kwargs in _INVALID_QUERY_CASES:
            with pytest.raises(cpq.CoveragePointQueryError):
                getattr(query, method)(*args, **kwargs)


def test_open_lifecycle_context_manager_and_unwrapped_open_errors(tmp_path: Path) -> None:
    from booley.flows.sim.coverage_sqlite import SqliteCoveragePointQuery

    record = decode_document(_valid_document())
    coverage_path = _persist_record(tmp_path, record)

    with open_coverage_point_query(coverage_path) as query:
        assert isinstance(query, SqliteCoveragePointQuery)
        assert query.metadata.coverage_record_id == record.coverage_record_id
        assert query.metadata.total_points == len(record.points)
        assert query.metadata.summary is not None
        assert query.points(limit=10).matched_points == 1

    query.close()
    assert query.metadata.coverage_record_id == record.coverage_record_id
    with pytest.raises(cpq.CoveragePointQueryError, match="closed"):
        query.overview()
    with pytest.raises(cpq.CoveragePointQueryError, match="closed"):
        query.points()
    with pytest.raises(cpq.CoveragePointQueryError, match="closed"):
        query.source([record.points[0].id], None)
    with pytest.raises(cpq.CoveragePointQueryError, match="closed"):
        query.zero_point_sources()
    with pytest.raises(cpq.CoveragePointQueryError, match="closed"):
        query.__enter__()

    with pytest.raises(CoverageAnalysisError) as missing_exc:
        open_coverage_point_query(tmp_path / "reports/sim/99/targets/sim_counter/coverage.json")
    assert missing_exc.value.__cause__ is not None

    drop_manifest_member(coverage_path)
    with pytest.raises(CoverageAnalysisError) as corrupt_exc:
        open_coverage_point_query(coverage_path)
    assert corrupt_exc.value.__cause__ is not None


def test_stored_extra_members_cannot_replace_the_authoritative_columns(tmp_path: Path) -> None:
    """A hand-edited extra document never overrides a point's kind, record type or native key."""
    paths = publish_coverage_record(tmp_path / "rec", _record_with((_point("rtl/a.sv", 1),)))
    conn = sqlite3.connect(paths.points)
    try:
        conn.execute(
            "UPDATE points SET collector_extra_json=?, disposition_extra_json=?",
            ('{"record_type":"forged","native_key":"forged"}', '{"kind":"waived"}'),
        )
        conn.commit()
    finally:
        conn.close()
    document = json.loads(paths.coverage_record.read_text(encoding="utf-8"))
    raw = paths.points.read_bytes()
    document["point_store"]["bytes"] = len(raw)
    paths.coverage_record.write_bytes((json.dumps(document) + "\n").encode())

    with open_coverage_sqlite_query(paths.coverage_record) as query:
        (item,) = query.points(limit=10).items

    assert item.point.disposition["kind"] == "eligible"
    assert item.point.identity.collector["record_type"] == "v_line"
    assert item.point.identity.collector["native_key"] != "forged"


def test_zero_point_sources_preserves_gap_findings_semantics_and_paging(tmp_path: Path) -> None:
    point = _point("rtl/covered.sv", 1)
    findings = (
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/2/path", "gap z"),
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/1/path", "gap a"),
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/1/path", "duplicate"),
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/99/path", "out of range"),
        CoverageFinding("warning", "OTHER_CODE", "/source_closure/rtl/3/path", "other"),
    )
    record = _record_with(
        (point,),
        rtl_paths=("rtl/covered.sv", "rtl/gap_a.sv", "rtl/gap_z.sv", "rtl/no_points_no_gap.sv"),
        findings=findings,
    )
    with _open_sqlite_query(tmp_path, record) as query:
        page1 = query.zero_point_sources(offset=0, limit=1)
        assert page1 == cpq.ZeroPointSourcesPage(
            total_sources=2, paths=("rtl/gap_a.sv",), offset=0, has_more=True
        )
        page2 = query.zero_point_sources(offset=1, limit=5)
        assert page2 == cpq.ZeroPointSourcesPage(
            total_sources=2, paths=("rtl/gap_z.sv",), offset=1, has_more=False
        )
        assert query.zero_point_sources(offset=0, limit=0) == cpq.ZeroPointSourcesPage(
            total_sources=2, paths=(), offset=0, has_more=True
        )
        assert query.zero_point_sources(offset=10, limit=5) == cpq.ZeroPointSourcesPage(
            total_sources=2, paths=(), offset=10, has_more=False
        )


def test_source_view_preserves_order_duplicates_and_adr0063_modes(tmp_path: Path) -> None:
    p_first = _point("rtl/counter.sv", 2)
    p_second = _point("rtl/counter.sv", 4)
    p_span = _point("rtl/counter.sv", 2, end_line=4)
    p_missing_src = _point("rtl/absent.sv", 1)
    p_empty = _point("rtl/empty.sv", 1)
    p_past_eof = _point("rtl/counter.sv", 50)
    p_inverted = _point("rtl/counter.sv", 4, end_line=2)
    record = _record_with(
        (p_second, p_first, p_span, p_missing_src, p_empty, p_past_eof, p_inverted)
    )
    with _open_sqlite_query(tmp_path, record) as query:
        report_only = query.source(["cp1:unknown", p_second.id], None)
        assert report_only == cpq.CoverageSourceView(source_access="report_only", excerpts=())

        rtl_text = "line1\x0ctail\nline2\nline3\nline4\nline5\n"
        sources = _source_closure({"rtl/counter.sv": rtl_text, "rtl/empty.sv": ""})
        ordinals = {item.point.id: item.ordinal for item in query.points(limit=10).items}
        verified = query.source(
            [p_second.id, p_first.id, p_second.id, p_span.id], sources, context_lines=0
        )
        assert verified.source_access == "verified"
        assert [item.point_id for item in verified.excerpts] == [
            p_second.id,
            p_first.id,
            p_second.id,
            p_span.id,
        ]
        assert [item.ordinal for item in verified.excerpts] == [
            ordinals[p_second.id],
            ordinals[p_first.id],
            ordinals[p_second.id],
            ordinals[p_span.id],
        ]
        assert verified.excerpts[0].text == "line4\n"
        assert verified.excerpts[0].start_line == 4 and verified.excerpts[0].end_line == 4
        assert verified.excerpts[0].source_lines_sha256 == content_digest(b"line4")
        assert verified.excerpts[0].sha256 == content_digest(rtl_text.encode("utf-8"))
        assert verified.excerpts[1].text == "line2\n"
        assert verified.excerpts[3].start_line == 2 and verified.excerpts[3].end_line == 4
        assert verified.excerpts[3].text == "line2\nline3\nline4\n"
        assert verified.excerpts[3].source_lines_sha256 == content_digest(b"line2\nline3\nline4")

        clamped = query.source([p_first.id], sources, context_lines=20)
        assert clamped.excerpts[0].start_line == 1 and clamped.excerpts[0].end_line == 5
        assert clamped.excerpts[0].text == rtl_text

        with pytest.raises(cpq.CoveragePointQueryError, match="Unknown Coverage Point"):
            query.source(["cp1:unknown"], sources)
        with pytest.raises(cpq.CoveragePointQueryError, match="Verified source unavailable"):
            query.source([p_missing_src.id], sources)
        for bad_point in (p_empty, p_past_eof, p_inverted):
            with pytest.raises(cpq.CoveragePointQueryError, match="out of range"):
                query.source([bad_point.id], sources)
        wrong_target = CoverageSourceClosure("other:target:1.0#sim", sources.files)
        with pytest.raises(cpq.CoveragePointQueryError, match="target identity mismatch"):
            query.source([p_first.id], wrong_target)
