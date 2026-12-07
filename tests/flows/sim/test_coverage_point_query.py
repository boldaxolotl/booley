"""The one rule for which Coverage Points count as uncovered, and the point filters."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from booley.flows.sim import coverage_point_query as cpq
from booley.flows.sim.coverage_analysis_input import CoverageAnalysisError, CoverageSourceClosure
from booley.flows.sim.coverage_json import content_digest, freeze_coverage_mapping
from booley.flows.sim.coverage_point_query import (
    coverage_point_covered,
    coverage_point_detail,
    coverage_point_matches,
)
from booley.flows.sim.coverage_record import (
    CoverageFinding,
    CoveragePoint,
    CoveragePointIdentity,
    CoverageRecord,
    DurableTargetIdentity,
    encode_coverage_point_id,
)
from booley.flows.sim.coverage_record_store import publish_coverage_record
from booley.flows.sim.coverage_source_gaps import GAP_CODE
from tests.flows.sim.coverage_record_test_support import (
    corrupt_coverage_record_with_duplicate_negative_point,
    decode_document,
)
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
        disposition=freeze_coverage_mapping({"kind": kind}),
    )


def _ids(points: Iterable[CoveragePoint]) -> list[str]:
    return [point.id for point in points]


def _query_uncovered(
    points: Iterable[CoveragePoint], *, metric: str | None = None, source: str | None = None
) -> tuple[list[CoveragePoint], int]:
    with cpq.coverage_point_query_from_record(_record_with(tuple(points))) as query:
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
    assert not hasattr(cpq, "uncovered_points")
    assert not hasattr(cpq, "UncoveredPoints")


def test_uncovered_points_are_eligible_never_hit_sorted_by_source_line_metric() -> None:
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
        [zeta, ten, late, hit, early_toggle, nine, early_line, early_branch]
    )

    assert _ids(selected) == _ids([early_branch, early_line, early_toggle, late, nine, ten, zeta])
    assert waived_omitted == 0


def test_equal_source_line_metric_ties_break_deterministically() -> None:
    inner = _point("rtl/a.sv", 5, hierarchy="TOP.a.inner", subject={"basic_block": 0})
    outer_two = _point("rtl/a.sv", 5, hierarchy="TOP.a", subject={"basic_block": 2})
    outer_one = _point("rtl/a.sv", 5, hierarchy="TOP.a", subject={"basic_block": 1})

    forward, _ = _query_uncovered([inner, outer_two, outer_one])
    backward, _ = _query_uncovered([outer_one, outer_two, inner])

    assert _ids(forward) == _ids([outer_one, outer_two, inner])
    assert _ids(backward) == _ids(forward)


def test_waived_and_unscored_points_are_left_out_and_waived_counted() -> None:
    listed = _point("rtl/a.sv", 1)
    waived = _point("rtl/a.sv", 2, kind="waived")
    waived_too = _point("rtl/a.sv", 3, "branch", kind="waived")
    # A waived point that was hit would never have been listed, so it is not counted.
    waived_hit = _point("rtl/a.sv", 4, kind="waived", hits={"run:a": 1})
    unscored = _point("tb/tb.sv", 7, kind="unscored")

    selected, waived_omitted = _query_uncovered([waived, listed, waived_too, waived_hit, unscored])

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
    filters: dict[str, str], expected: list[str]
) -> None:
    named = {
        "a-line": _point("rtl/a.sv", 1),
        "a-branch": _point("rtl/a.sv", 1, "branch", subject={"outcome": "if"}),
        "b-line": _point("rtl/b.sv", 1),
        "b-branch": _point("rtl/b.sv", 1, "branch", subject={"outcome": "if"}),
    }

    selected, _ = _query_uncovered(named.values(), **filters)

    assert _ids(selected) == _ids([named[name] for name in expected])


def test_filters_also_narrow_the_waived_count() -> None:
    points = [
        _point("rtl/a.sv", 1, kind="waived"),
        _point("rtl/a.sv", 2, "branch", kind="waived"),
        _point("rtl/b.sv", 3, kind="waived"),
    ]

    assert _query_uncovered(points, metric="line")[1] == 2
    assert _query_uncovered(points, source="rtl/a.sv")[1] == 2
    assert _query_uncovered(points, metric="line", source="rtl/a.sv")[1] == 1
    assert _query_uncovered(points, metric="toggle")[1] == 0


def test_no_uncovered_points_gives_an_empty_selection() -> None:
    selected, waived_omitted = _query_uncovered([_point("rtl/a.sv", 1, hits={"run:a": 3})])

    assert selected == []
    assert waived_omitted == 0
    assert _query_uncovered([]) == ([], 0)


def test_covered_means_any_run_hit_it() -> None:
    assert coverage_point_covered(_point("rtl/a.sv", 1, hits={"run:a": 1, "run:b": 4}))
    assert not coverage_point_covered(_point("rtl/a.sv", 1))


def test_matches_ignores_filters_left_as_none_and_checks_each_given_one() -> None:
    point = _point("rtl/a.sv", 1, kind="waived")

    assert coverage_point_matches(point)
    assert coverage_point_matches(point, covered=False, disposition="waived")
    assert not coverage_point_matches(point, covered=True)
    assert not coverage_point_matches(point, disposition="eligible")
    assert not coverage_point_matches(point, metric="branch")
    assert not coverage_point_matches(point, source="rtl/b.sv")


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


class _CountingPoints(tuple[CoveragePoint, ...]):
    """Tuple subclass that counts full iterations without touching production code."""

    def __init__(self, _items: Iterable[CoveragePoint]) -> None:
        self.iterations = 0

    def __iter__(self) -> Iterator[CoveragePoint]:
        self.iterations += 1
        return super().__iter__()


class _CountingHits(Mapping[str, int]):
    """Mapping wrapper on hits_by_run that counts filter evaluations."""

    def __init__(self, hits: dict[str, int]) -> None:
        self._hits = dict(hits)
        self.reads = 0

    def __getitem__(self, key: str) -> int:
        return self._hits[key]

    def __iter__(self) -> Iterator[str]:
        self.reads += 1
        return iter(self._hits)

    def __len__(self) -> int:
        return len(self._hits)


def _record_with(
    points: tuple[CoveragePoint, ...],
    *,
    rtl_paths: tuple[str, ...] = ("rtl/counter.sv",),
    findings: tuple[CoverageFinding, ...] = (),
) -> CoverageRecord:
    base = decode_document(_valid_document(), _TARGET_ID)
    closure = freeze_coverage_mapping(
        {
            "rtl": [{"path": path, "sha256": f"sha256:{'6' * 64}"} for path in rtl_paths],
            "testbench": base.source_closure["testbench"],
        }
    )
    return replace(base, points=points, source_closure=closure, findings=findings)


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
        "flow": "sim",
        "target": record.target.selector,
        "target_identity": record.target.identity,
        "collection": record.collection["status"],
        "evaluation": record.evaluation["status"],
        "complete": True,
    }
    (target_dir / "simulation.json").write_bytes(
        (json.dumps(projection, sort_keys=True) + "\n").encode("utf-8")
    )
    return paths.coverage_record


def test_overview_aggregates_lazily_and_caches_counts_and_source_groups() -> None:
    points = _CountingPoints(
        (
            _point("rtl/b.sv", 1),
            _point("rtl/a.sv", 2),
            _point("rtl/a.sv", 3, "branch", subject={"outcome": "if"}),
            _point("rtl/c.sv", 4),
            _point("rtl/c.sv", 5),
            _point("rtl/d.sv", 6, hits={"run:reset": 1}),
            _point("rtl/e.sv", 7, kind="waived"),
            _point("tb/tb.sv", 8, kind="unscored"),
        )
    )
    findings = (
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/1/path", "gap 1"),
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/0/path", "gap 0"),
    )
    record = _record_with(points, rtl_paths=("rtl/gap_a.sv", "rtl/gap_b.sv"), findings=findings)

    query = cpq.coverage_point_query_from_record(record)
    assert points.iterations == 0
    assert query.metadata.total_points == 8

    first = query.overview(max_source_groups=2, gap_preview=1)
    assert points.iterations == 1
    assert dict(first.point_counts) == {"eligible": 6, "unscored": 1, "waived": 1}
    assert dict(first.uncovered_eligible_by_metric) == {"branch": 1, "line": 4}
    assert first.uncovered_eligible_by_source == (("rtl/a.sv", 2), ("rtl/c.sv", 2))
    assert first.uncovered_source_groups_omitted == 1
    assert first.zero_point_sources == cpq.ZeroPointSourcesPage(
        total_sources=2, paths=("rtl/gap_a.sv",), offset=0, has_more=True
    )

    second = query.overview(max_source_groups=0, gap_preview=0)
    assert points.iterations == 1
    assert second.uncovered_eligible_by_source == ()
    assert second.uncovered_source_groups_omitted == 3
    assert second.zero_point_sources == cpq.ZeroPointSourcesPage(
        total_sources=2, paths=(), offset=0, has_more=True
    )


def test_points_filters_ordering_stable_ordinals_and_cache_across_order() -> None:
    counters = [
        _CountingHits({}),
        _CountingHits({}),
        _CountingHits({}),
        _CountingHits({"run:r": 2}),
    ]
    p_zeta = replace(_point("rtl/z.sv", 2), hits_by_run=counters[0])
    p_alpha_late = replace(_point("rtl/a.sv", 10), hits_by_run=counters[1])
    p_alpha_early = replace(
        _point("rtl/a.sv", 2, "branch", subject={"outcome": "if"}), hits_by_run=counters[2]
    )
    p_hit = replace(_point("rtl/a.sv", 1), hits_by_run=counters[3])
    record = _record_with((p_zeta, p_alpha_late, p_alpha_early, p_hit))
    query = cpq.coverage_point_query_from_record(record)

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

    before = sum(c.reads for c in counters)
    page1_id = query.points(covered=False, order="id", offset=0, limit=1)
    after_p1_id = sum(c.reads for c in counters)
    page2_id = query.points(covered=False, order="id", offset=1, limit=1)
    after_p2_id = sum(c.reads for c in counters)
    page1_list = query.points(covered=False, order="listing", offset=0, limit=1)
    after_p1_list = sum(c.reads for c in counters)
    page2_list = query.points(covered=False, order="listing", offset=1, limit=1)
    after_p2_list = sum(c.reads for c in counters)

    assert after_p1_id > before
    assert after_p2_id == after_p1_id
    assert after_p1_list > after_p2_id
    assert after_p2_list == after_p1_list
    assert page1_id.matched_points == 3 and page2_id.has_more is True
    assert [page1_list.items[0].point.id, page2_list.items[0].point.id] == [
        p_alpha_early.id,
        p_alpha_late.id,
    ]
    assert [item.point.id for item in query.points(metric="branch", source="rtl/a.sv").items] == [
        p_alpha_early.id
    ]


def test_points_boundary_semantics() -> None:
    p_a = _point("rtl/a.sv", 5)
    p_b = _point("rtl/b.sv", 2, "branch", subject={"outcome": "else"})
    p_w = _point("rtl/a.sv", 9, kind="waived")
    query = cpq.coverage_point_query_from_record(_record_with((p_a, p_b, p_w)))

    empty_ids = query.points(point_ids=())
    assert empty_ids == cpq.CoveragePointPage(matched_points=0, items=(), offset=0, has_more=False)

    dedup = query.points(point_ids=(p_b.id, "cp1:missing", p_b.id, p_a.id), order="listing")
    assert dedup.matched_points == 2
    assert [item.point.id for item in dedup.items] == [p_a.id, p_b.id]

    hi, lo = sorted((p_a.id, p_b.id), reverse=True)
    id_ordered = query.points(point_ids=(hi, lo), order="id")
    assert [item.point.id for item in id_ordered.items] == [lo, hi]

    filtered_ids = query.points(point_ids=(p_a.id, p_w.id), disposition="eligible")
    assert [item.point.id for item in filtered_ids.items] == [p_a.id]

    zero_limit = query.points(limit=0)
    assert zero_limit == cpq.CoveragePointPage(matched_points=3, items=(), offset=0, has_more=True)

    past_end = query.points(offset=99, limit=10)
    assert past_end == cpq.CoveragePointPage(matched_points=3, items=(), offset=99, has_more=False)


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


def test_query_validation_rejects_booleans_and_out_of_bound_arguments() -> None:
    query = cpq.coverage_point_query_from_record(_record_with((_point("rtl/a.sv", 1),)))
    for method, args, kwargs in _INVALID_QUERY_CASES:
        with pytest.raises(cpq.CoveragePointQueryError):
            getattr(query, method)(*args, **kwargs)


def test_open_lifecycle_context_manager_and_unwrapped_open_errors(tmp_path: Path) -> None:
    from booley.flows.sim.coverage_sqlite import SqliteCoveragePointQuery

    record = decode_document(_valid_document(), _TARGET_ID)
    coverage_path = _persist_record(tmp_path, record)

    with cpq.open_coverage_point_query(coverage_path) as query:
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
        cpq.open_coverage_point_query(
            tmp_path / "reports/sim/99/targets/sim_counter/coverage.json"
        )
    assert missing_exc.value.__cause__ is not None

    corrupt_coverage_record_with_duplicate_negative_point(coverage_path)
    with pytest.raises(CoverageAnalysisError) as corrupt_exc:
        cpq.open_coverage_point_query(coverage_path)
    assert corrupt_exc.value.__cause__ is not None


def test_zero_point_sources_preserves_gap_findings_semantics_and_paging() -> None:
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
    query = cpq.coverage_point_query_from_record(record)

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


def test_source_view_preserves_order_duplicates_and_adr0063_modes() -> None:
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
    query = cpq.coverage_point_query_from_record(record)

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
