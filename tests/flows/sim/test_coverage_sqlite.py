"""Storage, validation, format-parity, and latency tests for ``coverage.sqlite``."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from booley.flows.sim import coverage_point_query as cpq
from booley.flows.sim.coverage_analysis_input import CoverageSourceClosure
from booley.flows.sim.coverage_evidence import CoverageEvidenceSession
from booley.flows.sim.coverage_json import content_digest, freeze_coverage_mapping
from booley.flows.sim.coverage_policy import (
    CoverageCriterion,
    CoverageThreshold,
    WaiverSet,
    evaluate_coverage_record,
)
from booley.flows.sim.coverage_record import (
    CoverageCapability,
    CoverageFinding,
    CoveragePoint,
    CoveragePointIdentity,
    CoverageRecord,
    CoverageRecordValidationError,
    DurableTargetIdentity,
    derive_coverage_rollups,
    encode_coverage_point_id,
)
from booley.flows.sim.coverage_record_store import (
    MAX_MANIFEST_BYTES,
    CoverageRecordStoreError,
    load_coverage_record,
    publish_coverage_record,
)
from booley.flows.sim.coverage_source_gaps import GAP_CODE
from booley.flows.sim.coverage_waiver_entries import source_lines_sha256
from booley.flows.sim.coverage_waivers import (
    CoverageRepositoryRoots,
    CoverageWaiverConfig,
    load_approved_waiver_set,
)
from booley.flows.sim.record.codec import UnsupportedSimulationRecordFormatError
from tests.flows.sim.coverage_record_test_support import decode_document
from tests.flows.sim.coverage_scale_fixture import scale_coverage_record
from tests.flows.sim.test_coverage_point_query import _INVALID_QUERY_CASES
from tests.flows.sim.test_coverage_record import _valid_document
from tests.time_budget import scaled

_TARGET = DurableTargetIdentity("acme:demo:counter:1.0#sim_counter")
_RTL = "\n".join(f"  logic sig_{i}; // zähler" for i in range(1, 13)) + "\n"
_AUX = "module aux;\n  logic b;\nendmodule\n"
_TB = "module tb;\n  logic t;\nendmodule\n"
_WCFG = CoverageWaiverConfig("project_data_repository", "coverage-waivers")
_CRIT50 = CoverageCriterion(_TARGET, (CoverageThreshold("line", Fraction(50)),), None)
_SE, _VE = CoverageRecordStoreError, CoverageRecordValidationError


def _ew(tmp_path: Path) -> WaiverSet:
    er, ed = tmp_path / "_er", tmp_path / "_ed"
    er.mkdir(exist_ok=True)
    ed.mkdir(exist_ok=True)
    return load_approved_waiver_set(
        _WCFG, CoverageRepositoryRoots(er, ed), known_targets=(_TARGET,)
    )


def _pt(
    src: str,
    line: int,
    metric: str = "line",
    *,
    end: int | None = None,
    cols: tuple[int, int] = (1, 9),
    subj: dict[str, object] | None = None,
    extra: dict[str, object] | None = None,
    hits: dict[str, int] | None = None,
    disp: dict[str, object] | None = None,
) -> CoveragePoint:
    col: dict[str, object] = {"record_type": f"v_{metric}", "native_key": f"{line}:{metric}"}
    if extra:
        col.update(extra)
    loc = {
        "source": src,
        "start": {"line": line, "column": cols[0]},
        "end": {"line": line if end is None else end, "column": cols[1]},
    }
    sub = {"basic_block": line} if subj is None else subj
    ident = {
        "metric": metric,
        "location": loc,
        "hierarchy": "TOP.c",
        "subject": sub,
        "collector": col,
    }
    return CoveragePoint(
        encode_coverage_point_id(ident),
        CoveragePointIdentity(
            metric,
            freeze_coverage_mapping(loc),
            "TOP.c",
            freeze_coverage_mapping(sub),
            freeze_coverage_mapping(col),
        ),
        dict(hits or {}),
        freeze_coverage_mapping(disp or {"kind": "eligible"}),
    )


def _rec(
    pts: tuple[CoveragePoint, ...],
    *,
    rtl: tuple[str, ...] = ("rtl/counter.sv", "rtl/aux.sv", "rtl/gap_a.sv", "rtl/gap_z.sv"),
    rtl_shas: Mapping[str, str] | None = None,
    findings: tuple[CoverageFinding, ...] = (),
    col_status: str = "complete",
    selected: tuple[str, ...] = ("reset", "count"),
) -> CoverageRecord:
    base = decode_document(_valid_document(), _TARGET)
    scored_attrs = freeze_coverage_mapping({"collection": "supported", "scoring": "scored_v1"})
    ro_attrs = freeze_coverage_mapping({"collection": "supported", "scoring": "reported_only"})
    caps = tuple(
        CoverageCapability(m, "reported", ro_attrs if m == "fsm" else scored_attrs)
        for m in ("line", "branch", "expression", "toggle", "cover_property", "fsm")
    )
    run2 = replace(base.runs[0], id="run:count", test="count", test_run="count")
    shas = rtl_shas or {}
    rtl_docs = [{"path": p, "sha256": shas.get(p, f"sha256:{'6' * 64}")} for p in rtl]
    closure = freeze_coverage_mapping(
        {"rtl": rtl_docs, "testbench": base.source_closure["testbench"]}
    )
    return replace(
        base,
        collector=replace(base.collector, capabilities=caps),
        source_closure=closure,
        declared_tests=("reset", "count"),
        selected_tests=selected,
        runs=(base.runs[0], run2),
        points=pts,
        rollups=derive_coverage_rollups(pts) if col_status == "complete" else (),
        collection=freeze_coverage_mapping(
            {**base.collection, "status": col_status, "diagnostics": []}
        ),
        findings=findings,
    )


def _rich(tmp_path: Path) -> tuple[CoverageRecord, CoverageSourceClosure]:
    pts = (
        _pt(
            "rtl/counter.sv",
            2,
            end=4,
            cols=(3, 14),
            hits={"run:reset": 2, "run:count": 5},
            extra={"note": "zähler"},
        ),
        _pt("rtl/counter.sv", 5, "branch", subj={"outcome": "if"}),
        _pt("rtl/counter.sv", 6, "expression", subj={"term": "a && b"}),
        _pt("rtl/counter.sv", 7, "toggle", subj={"bit": "q[0]:0->1"}),
        _pt("rtl/aux.sv", 2, "cover_property", subj={"p": "ok"}, hits={"run:reset": 1}),
        _pt(
            "rtl/counter.sv",
            8,
            "fsm",
            subj={"s": "IDLE"},
            disp={"kind": "unscored", "reason": "reported_only"},
        ),
        _pt("tb/counter_tb.sv", 2, disp={"kind": "unscored", "reason": "outside_rtl"}),
    )
    findings = (
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/3/path", "gap z"),
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/2/path", "gap a"),
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/2/path", "gap dup"),
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/99/path", "oob"),
        CoverageFinding("warning", "OTHER_NOTE", "/source_closure/rtl/1/path", "other"),
    )
    rtl_b = _RTL.encode()
    raw = _rec(
        pts,
        rtl=("rtl/counter.sv", "rtl/aux.sv", "rtl/gap_a.sv", "rtl/gap_z.sv", "rtl/unflagged.sv"),
        rtl_shas={"rtl/counter.sv": content_digest(rtl_b)},
        findings=findings,
    )
    roots = CoverageRepositoryRoots(tmp_path / "rtl_repo", tmp_path / "data_repo")
    (roots.rtl_repository / "rtl").mkdir(parents=True)
    (roots.rtl_repository / "rtl" / "counter.sv").write_bytes(rtl_b)
    d5, d6 = source_lines_sha256(rtl_b, 5, 5), source_lines_sha256(rtl_b, 6, 6)
    assert d5 is not None and d6 is not None
    wfile = roots.project_data_repository / "coverage-waivers" / "rtl" / "counter.sv.toml"
    wfile.parent.mkdir(parents=True)
    wfile.write_bytes(
        (
            'schema = "booley.coverage-waivers/v2"\n\n'
            f'[[waiver]]\ntarget = "{_TARGET}"\npoint_id = "{pts[1].id}"\n'
            f'reason = "unreachable"\njustification = "Targeted zähler"\nsource_lines_sha256 = "{d5}"\n\n'
            f'[[waiver]]\npoint_id = "{pts[2].id}"\n'
            f'reason = "excluded"\njustification = "Untargeted"\nsource_lines_sha256 = "{d6}"\n\n'
            f'[[waiver]]\ntarget = "{_TARGET}"\npoint_id = "{pts[3].id}"\n'
            f'reason = "unreachable"\njustification = "Stale"\nsource_lines_sha256 = "sha256:{"0" * 64}"\n'
        ).encode()
    )
    waivers = load_approved_waiver_set(_WCFG, roots, known_targets=(_TARGET,))
    files = {
        "rtl/counter.sv": {"category": "rtl", "sha256": content_digest(rtl_b), "text": _RTL},
        "rtl/aux.sv": {"category": "rtl", "sha256": content_digest(_AUX.encode()), "text": _AUX},
        "tb/counter_tb.sv": {
            "category": "testbench",
            "sha256": content_digest(_TB.encode()),
            "text": _TB,
        },
    }
    return evaluate_coverage_record(raw, _CRIT50, waivers), CoverageSourceClosure(
        str(_TARGET), freeze_coverage_mapping(files)
    )


def _rewrite(cjson: Path, mut: Callable[[dict[str, Any]], None] | None = None) -> None:
    raw = (cjson.parent / "coverage.sqlite").read_bytes()
    doc = json.loads(cjson.read_text(encoding="utf-8"))
    doc["point_store"]["sha256"] = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    doc["point_store"]["bytes"] = len(raw)
    if mut is not None:
        mut(doc)
    cjson.write_bytes((json.dumps(doc, sort_keys=True) + "\n").encode())


def _sql(cjson: Path, stmt: str) -> None:
    conn = sqlite3.connect(cjson.parent / "coverage.sqlite")
    try:
        conn.executescript(stmt)
        conn.commit()
    finally:
        conn.close()
    _rewrite(cjson)


def test_sqlite_schema_stores_lossless_points_waivers_staleness_and_gaps(tmp_path: Path) -> None:
    from booley.flows.sim import coverage_sqlite as sq

    record, _ = _rich(tmp_path / "fixture")
    out = tmp_path / "published"
    paths = sq.publish_coverage_sqlite_record(out, record)

    assert sorted(p.name for p in out.iterdir()) == ["coverage.json", "coverage.sqlite"]
    hdr = paths.points.read_bytes()[:100]
    assert hdr[:16] == b"SQLite format 3\x00" and hdr[18:20] == b"\x01\x01"

    conn = sqlite3.connect(f"{paths.points.as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        assert conn.execute("PRAGMA application_id").fetchone() == (sq.SQLITE_APPLICATION_ID,)
        assert conn.execute("PRAGMA user_version").fetchone() == (sq.SQLITE_SCHEMA_VERSION,)
        tbls = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tbls == {
            "meta",
            "runs",
            "points",
            "point_hits",
            "point_waivers",
            "findings",
            "zero_point_sources",
        }
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type IN ('view','trigger')"
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT COUNT(*) FROM point_waivers WHERE justification IS NOT NULL"
        ).fetchone() == (2,)
        assert conn.execute(
            "SELECT code FROM findings WHERE code='COV_WAIVER_ENTRY_STALE'"
        ).fetchone() == ("COV_WAIVER_ENTRY_STALE",)
        assert [
            r[0] for r in conn.execute("SELECT path FROM zero_point_sources ORDER BY path")
        ] == ["rtl/gap_a.sv", "rtl/gap_z.sv"]
    finally:
        conn.close()

    with sq.open_coverage_sqlite_query(paths.coverage_record) as query:
        loaded = [item.point for item in query.points(limit=100).items]
        assert loaded == sorted(record.points, key=lambda p: p.id)
        for pt in loaded:
            assert isinstance(pt.hits_by_run, MappingProxyType)
            if pt.disposition["kind"] == "waived":
                assert "justification" not in pt.disposition
                assert isinstance(pt.disposition["provenance"], Mapping)
                assert "justification" in pt.disposition["provenance"]

    with pytest.raises(_SE, match="cannot replace"):
        sq.publish_coverage_sqlite_record(out, record)
    for idx, bad_pt in enumerate(
        (
            replace(record.points[0], hits_by_run={"run:reset": True}),
            replace(record.points[0], hits_by_run={"run:reset": 2**63}),
            replace(record.points[0], id="CP1:abc"),
            replace(record.points[0], id="cp1:"),
            replace(record.points[0], id="cp1:bad!"),
            replace(
                record.points[0],
                identity=replace(record.points[0].identity, subject=MappingProxyType({})),
            ),
            replace(
                record.points[0],
                identity=replace(
                    record.points[0].identity, subject=MappingProxyType({"v": float("nan")})
                ),
            ),
        )
    ):
        with pytest.raises(_SE, match="COV_POINT_FORMAT"):
            sq.write_coverage_sqlite(
                tmp_path / f"bad_{idx}.sqlite", replace(record, points=(bad_pt,))
            )
    huge = CoverageFinding("warning", "BIG", "/x", "x" * (MAX_MANIFEST_BYTES + 16))
    rb = tmp_path / "rollback"
    with pytest.raises(_SE, match="COV_MANIFEST_LIMIT"):
        sq.publish_coverage_sqlite_record(rb, replace(record, findings=(huge,)))
    assert not (rb / "coverage.sqlite").exists() and not (rb / "coverage.json").exists()


def _refused(
    tmp: Path,
    name: str,
    rec: CoverageRecord,
    fn: Callable[[Path], None],
    exc: type[Exception],
    code: str,
) -> None:
    from booley.flows.sim import coverage_sqlite as sq

    paths = sq.publish_coverage_sqlite_record(tmp / name, rec)
    fn(paths.coverage_record)
    with pytest.raises(exc, match=code):
        sq.open_coverage_sqlite_query(paths.coverage_record)
    paths.points.unlink()


def _check_tampers(tmp: Path, rec: CoverageRecord, rich: CoverageRecord) -> None:
    def _wal(p: Path) -> None:
        db = bytearray((p.parent / "coverage.sqlite").read_bytes())
        db[18:20] = b"\x02\x02"
        (p.parent / "coverage.sqlite").write_bytes(bytes(db))
        _rewrite(p)

    def _raw(p: Path) -> None:
        (p.parent / "coverage.sqlite").write_bytes(b"not-sqlite" * 20)
        _rewrite(p)

    def _dig(p: Path) -> None:
        _rewrite(p, lambda d: d["point_store"].update(sha256="sha256:" + "0" * 64))

    _refused(tmp, "raw", rec, _raw, _SE, "COV_POINT_FORMAT")
    _refused(tmp, "wal", rec, _wal, _SE, "COV_POINT_FORMAT")
    _refused(tmp, "dig", rec, _dig, _SE, "COV_POINT_FORMAT")
    sql_cases: tuple[tuple[str, CoverageRecord, str, type[Exception], str], ...] = (
        ("ver", rec, "PRAGMA user_version=99;", _SE, "COV_SCHEMA_VERSION_UNSUPPORTED"),
        (
            "ddl",
            rec,
            "DROP TABLE point_hits; CREATE TABLE point_hits (ordinal INT, run_id TEXT, hits INT); INSERT INTO point_hits VALUES (1,'x',0);",
            _SE,
            "COV_POINT_FORMAT",
        ),
        ("tbl", rec, "CREATE TABLE rogue(x INT);", _SE, "COV_POINT_FORMAT"),
        (
            "trg",
            rec,
            "CREATE TRIGGER tr AFTER INSERT ON runs BEGIN SELECT 1; END;",
            _SE,
            "COV_POINT_FORMAT",
        ),
        (
            "ord",
            rec,
            "UPDATE points SET ordinal=99 WHERE ordinal=1; UPDATE points SET ordinal=1 WHERE ordinal=2; UPDATE points SET ordinal=2 WHERE ordinal=99;",
            _SE,
            "COV_POINT_FORMAT",
        ),
        (
            "orp",
            rec,
            "INSERT INTO point_waivers VALUES (1,'f','sha256:0',NULL,NULL,NULL,NULL);",
            _SE,
            "COV_POINT_FORMAT",
        ),
        ("msw", rich, "DELETE FROM point_waivers;", _VE, "COV_WAIVER_REFERENCE_INCOMPLETE"),
        (
            "fsm",
            rich,
            "UPDATE points SET disposition_kind='eligible' WHERE metric='fsm';",
            _VE,
            "COV_REPORTED_ONLY_POINT_SCORED",
        ),
        (
            "tb",
            rich,
            "UPDATE points SET disposition_kind='eligible' WHERE source='tb/counter_tb.sv';",
            _VE,
            "COV_SCORED_POINT_OUTSIDE_RTL",
        ),
        (
            "wex",
            rich,
            "UPDATE points SET disposition_extra_json='{\"note\":1}' WHERE disposition_kind='waived';",
            _SE,
            "COV_POINT_FORMAT",
        ),
    )
    for name, r, stmt, exc, code in sql_cases:
        _refused(tmp, name, r, lambda p, s=stmt: _sql(p, s), exc, code)
    assert not (tmp / "wal" / "coverage.sqlite-shm").exists()
    _check_query_tampers(tmp, rec, rich)


def _check_query_tampers(tmp: Path, rec: CoverageRecord, rich: CoverageRecord) -> None:
    from booley.flows.sim import coverage_sqlite as sq

    for name, r, stmt in (
        ("bad_json", rec, "UPDATE points SET subject_json='not-json' WHERE ordinal=1;"),
        ("nan_json", rec, "UPDATE points SET subject_json='{\"x\":NaN}' WHERE ordinal=1;"),
        ("empty_sub", rec, "UPDATE points SET subject_json='{}' WHERE ordinal=1;"),
        (
            "col_disp",
            rec,
            'UPDATE points SET disposition_extra_json=\'{"kind":"waived"}\' WHERE ordinal=1;',
        ),
        (
            "col_col",
            rec,
            'UPDATE points SET collector_extra_json=\'{"record_type":"x"}\' WHERE ordinal=1;',
        ),
        ("col_waiv", rich, 'UPDATE point_waivers SET extra_json=\'{"waiver_file":"evil"}\';'),
    ):
        paths = sq.publish_coverage_sqlite_record(tmp / name, r)
        _sql(paths.coverage_record, stmt)
        with (
            sq.open_coverage_sqlite_query(paths.coverage_record) as q,
            pytest.raises(_SE, match="COV_POINT_FORMAT"),
        ):
            q.points(limit=100)
        paths.points.unlink()
    retired = tmp / "inv" / "targets" / "sim_counter" / "coverage.json"
    retired.parent.mkdir(parents=True)
    retired.write_bytes(b'{"$schema":"booley.coverage-campaign/v5"}\n')
    with pytest.raises(UnsupportedSimulationRecordFormatError):
        sq.open_coverage_sqlite_query(retired)


def test_sqlite_validation_and_single_rescoring_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim import coverage_sqlite as sq

    ew = _ew(tmp_path)
    p1, p2, p3 = (
        _pt("rtl/counter.sv", 1, hits={"run:reset": 1}),
        _pt("rtl/counter.sv", 2),
        _pt("rtl/counter.sv", 3),
    )
    c33 = CoverageCriterion(_TARGET, (CoverageThreshold("line", Fraction("33.33")),), None)
    rec = evaluate_coverage_record(_rec((p1, p2, p3), rtl=("rtl/counter.sv",)), c33, ew)
    paths = sq.publish_coverage_sqlite_record(tmp_path / "rel", rec)
    _rewrite(
        paths.coverage_record,
        lambda d: d.update(
            rollups=[], evaluation={**d["evaluation"], "status": "fail", "metrics": []}
        ),
    )

    monkeypatch.chdir(tmp_path)
    with sq.open_coverage_sqlite_query(Path("rel/coverage.json"), expected_target=_TARGET) as q:
        meta = q.metadata
        assert meta.evaluation["status"] == "pass" and meta.rollups[0].percent == 33.33
        q.overview()
        q.points(limit=10)
        q.source([p1.id], None)
        q.zero_point_sources()
        assert q.metadata is meta
    for bad_target in (DurableTargetIdentity("other:target"), DurableTargetIdentity("")):
        with pytest.raises(_VE, match="COV_TARGET_MISMATCH"):
            sq.open_coverage_sqlite_query(Path("rel/coverage.json"), expected_target=bad_target)

    for name, n, h, thr, exp in (
        ("e23", 3, 2, Fraction("66.67"), "fail"),
        ("e1k", 1000, 1, Fraction("0.1"), "pass"),
    ):
        pts = tuple(
            _pt("rtl/counter.sv", i + 1, hits={"run:reset": 1} if i < h else {}) for i in range(n)
        )
        er = evaluate_coverage_record(
            _rec(pts, rtl=("rtl/counter.sv",)),
            CoverageCriterion(_TARGET, (CoverageThreshold("line", thr),), None),
            ew,
        )
        ep = sq.publish_coverage_sqlite_record(tmp_path / name, er)
        _rewrite(
            ep.coverage_record,
            lambda d, e=exp: d["evaluation"].update(
                status="pass" if e == "fail" else "fail", metrics=[]
            ),
        )
        with sq.open_coverage_sqlite_query(ep.coverage_record) as eq:
            assert eq.metadata.evaluation["status"] == exp

    def _forge(p: Path) -> None:
        _rewrite(p, lambda d: d["evaluation"].update(status="pass", diagnostics=[]))

    inc = evaluate_coverage_record(
        _rec((p1,), rtl=("rtl/counter.sv",), col_status="collector_error"), _CRIT50, ew
    )
    with sq.open_coverage_sqlite_query(
        sq.publish_coverage_sqlite_record(tmp_path / "inc", inc).coverage_record
    ) as iq:
        assert iq.metadata.rollups == () and iq.metadata.evaluation["status"] == "blocked"
    _refused(tmp_path, "inc_f", inc, _forge, _VE, "COV_INCOMPLETE_EVALUATED")
    mis = evaluate_coverage_record(
        _rec((p1,), rtl=("rtl/counter.sv",), selected=("reset",)), _CRIT50, ew
    )
    _refused(tmp_path, "suite_f", mis, _forge, _VE, "COV_EVALUATION_MISMATCH")
    rich, _ = _rich(tmp_path / "t_src")
    w_only = replace(p2, disposition=rich.points[1].disposition)
    _refused(
        tmp_path,
        "empty_f",
        replace(rec, points=(w_only,), rollups=derive_coverage_rollups((w_only,))),
        _forge,
        _VE,
        "COV_EVALUATION_MISMATCH",
    )
    _check_tampers(tmp_path, rec, rich)


@pytest.mark.skipif(os.name == "nt", reason="Windows symlink setup requires host privileges")
def test_sqlite_rejects_symlink_paths_on_posix(tmp_path: Path) -> None:
    from booley.flows.sim import coverage_sqlite as sq

    paths = sq.publish_coverage_sqlite_record(
        tmp_path / "real", _rec((_pt("rtl/counter.sv", 1),), rtl=("rtl/counter.sv",))
    )
    (tmp_path / "ldir").symlink_to(tmp_path / "real")
    with pytest.raises(_SE, match="COV_PATH_UNSAFE"):
        sq.open_coverage_sqlite_query(tmp_path / "ldir" / "coverage.json")
    swap = tmp_path / "swap"
    swap.mkdir()
    (swap / "coverage.json").write_bytes(paths.coverage_record.read_bytes())
    (swap / "coverage.sqlite").symlink_to(paths.points)
    with pytest.raises(_SE, match="COV_PATH_UNSAFE"):
        sq.open_coverage_sqlite_query(swap / "coverage.json")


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


def test_sqlite_large_record_query_latency_benchmark(tmp_path: Path) -> None:
    from booley.flows.sim import coverage_sqlite as sq

    base = scale_coverage_record(20_000)
    rtl = [
        {"path": "rtl/counter.sv", "sha256": f"sha256:{'6' * 64}"},
        {"path": "rtl/gap_0.sv", "sha256": f"sha256:{'7' * 64}"},
        {"path": "rtl/gap_1.sv", "sha256": f"sha256:{'8' * 64}"},
    ]
    gaps_f = (
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/1/path", "gap 0"),
        CoverageFinding("warning", GAP_CODE, "/source_closure/rtl/2/path", "gap 1"),
    )
    record = replace(
        base,
        source_closure=freeze_coverage_mapping(
            {"rtl": rtl, "testbench": base.source_closure["testbench"]}
        ),
        findings=gaps_f,
    )
    paths = sq.publish_coverage_sqlite_record(tmp_path / "bench", record)
    big = "\n".join(f"logic s_{i};" for i in range(20_005)) + "\n"
    sources = CoverageSourceClosure(
        record.target.identity,
        freeze_coverage_mapping(
            {
                "rtl/counter.sv": {
                    "category": "rtl",
                    "sha256": content_digest(big.encode()),
                    "text": big,
                }
            }
        ),
    )

    t0 = time.perf_counter()
    with sq.open_coverage_sqlite_query(paths.coverage_record) as q:
        t_open = time.perf_counter() - t0
        t1 = time.perf_counter()
        ov = q.overview()
        t_ov = time.perf_counter() - t1
        sid = record.points[10_000].id
        t2 = time.perf_counter()
        exact = q.points(point_ids=[sid])
        t_exact = time.perf_counter() - t2
        t3 = time.perf_counter()
        p_id = q.points(
            metric="branch", covered=False, disposition="eligible", order="id", offset=50, limit=50
        )
        p_ls = q.points(
            metric="branch",
            covered=False,
            disposition="eligible",
            order="listing",
            offset=50,
            limit=50,
        )
        t_page = time.perf_counter() - t3
        t4 = time.perf_counter()
        src = q.source([sid], sources, context_lines=4)
        t_src = time.perf_counter() - t4
        t5 = time.perf_counter()
        gaps = q.zero_point_sources()
        t_gaps = time.perf_counter() - t5

    assert ov.point_counts["eligible"] + ov.point_counts["waived"] == 20_000
    assert exact.matched_points == 1 and exact.items[0].point.id == sid
    assert len(p_id.items) == 50 and len(p_ls.items) == 50
    assert src.source_access == "verified" and len(src.excerpts) == 1
    assert gaps.paths == ("rtl/gap_0.sv", "rtl/gap_1.sv")
    assert t_open < scaled(2.0) and t_ov < scaled(1.0) and t_exact < scaled(0.25)
    assert t_page < scaled(0.5) and t_src < scaled(0.25) and t_gaps < scaled(0.25)


class _CorruptOnCloseConnection:
    """Proxy stdlib sqlite3 connection that corrupts header[18:20] on close."""

    def __init__(self, conn: sqlite3.Connection, path: Path) -> None:
        self._conn = conn
        self._path = path

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def __enter__(self) -> _CorruptOnCloseConnection:
        self._conn.__enter__()
        return self

    def __exit__(self, *args: object) -> Any:
        return self._conn.__exit__(*args)

    def close(self) -> None:
        self._conn.close()
        raw = bytearray(self._path.read_bytes())
        raw[18:20] = b"\x02\x02"
        self._path.write_bytes(bytes(raw))


def _assert_legacy_gzip_refused(message: str, record_dir: Path) -> None:
    assert str(record_dir) in message
    assert "delete" in message.lower()
    assert "recollect" in message.lower()
    assert "older Booley" not in message


def _write_legacy_gzip_record(record_dir: Path, schema: str) -> Path:
    import gzip

    from booley.flows.sim.coverage_json import MANIFEST_JSON
    from booley.flows.sim.coverage_record import (
        derive_coverage_source_rollups,
        encode_coverage_point,
        encode_coverage_record,
    )
    from booley.flows.sim.coverage_record_types import COVERAGE_RECORD_SCHEMA

    record = decode_document(_valid_document(), _TARGET)
    header = {
        "$schema": schema,
        "coverage_record_id": record.coverage_record_id,
        "target_identity": record.target.identity,
    }
    raw_lines = b"".join(
        (json.dumps(item, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        for item in (header, *(encode_coverage_point(point) for point in record.points))
    )
    point_bytes = gzip.compress(raw_lines, mtime=0)
    manifest = encode_coverage_record(record)
    manifest["$schema"] = COVERAGE_RECORD_SCHEMA
    del manifest["points"]
    manifest["point_store"] = {
        "$schema": schema,
        "path": "coverage-points.jsonl.gz",
        "encoding": "jsonl+gzip",
        "sha256": content_digest(point_bytes),
        "bytes": len(point_bytes),
        "uncompressed_bytes": len(raw_lines),
        "point_count": len(record.points),
    }
    manifest["scoring"] = {"status": "valid", "reason": None}
    manifest["source_rollups"] = [
        {
            "source": item.source,
            "rollups": [
                {
                    "metric": r.metric,
                    "semantics": r.semantics,
                    "total_points": r.total_points,
                    "eligible_points": r.eligible_points,
                    "covered_points": r.covered_points,
                    "waived_points": r.waived_points,
                    "percent": r.percent,
                }
                for r in item.rollups
            ],
        }
        for item in derive_coverage_source_rollups(record.points)
    ]
    record_dir.mkdir(parents=True, exist_ok=True)
    (record_dir / "coverage-points.jsonl.gz").write_bytes(point_bytes)
    cjson = record_dir / "coverage.json"
    cjson.write_bytes(MANIFEST_JSON.encode(manifest))
    return cjson


def test_publish_cleans_orphan_temps_and_validates_database_before_exposure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim import coverage_sqlite as sq

    record = decode_document(_valid_document(), _TARGET)
    orphan_dir = tmp_path / "orphans"
    orphan_dir.mkdir()
    orphans = [
        orphan_dir / ".coverage.sqlite.old.booley-staged",
        orphan_dir / ".coverage.sqlite.old.booley-staged-wal",
        orphan_dir / ".coverage.json.old.tmp",
        orphan_dir / "coverage.sqlite-wal",
    ]
    for path in orphans:
        path.write_bytes(b"stale")
    paths = publish_coverage_record(orphan_dir, record)
    assert all(not path.exists() for path in orphans)
    assert paths.points.name == "coverage.sqlite" and paths.points.is_file()
    with sq.open_coverage_sqlite_query(paths.coverage_record) as query:
        assert query.metadata.coverage_record_id == record.coverage_record_id

    sidecar = orphan_dir / "coverage.sqlite-wal"
    sidecar.write_bytes(b"stray-wal")
    with pytest.raises(_SE) as sidecar_exc:
        sq.open_coverage_sqlite_query(paths.coverage_record)
    assert sidecar_exc.value.code == "COV_POINT_FORMAT"
    sidecar.unlink()

    existing_dir = tmp_path / "existing"
    existing_dir.mkdir()
    (existing_dir / "coverage.json").write_bytes(b"owned")
    kept_orphan = existing_dir / ".coverage.json.keep.tmp"
    kept_orphan.write_bytes(b"keep")
    with pytest.raises(_SE, match="cannot replace"):
        publish_coverage_record(existing_dir, record)
    assert kept_orphan.read_bytes() == b"keep"

    corrupt_dir = tmp_path / "corrupt"
    real_connect = sqlite3.connect

    def corrupt_staged_connect(database: Any, *args: Any, **kwargs: Any) -> Any:
        conn = real_connect(database, *args, **kwargs)
        if not kwargs.get("uri") and str(database).endswith(".booley-staged"):
            return _CorruptOnCloseConnection(conn, Path(str(database)))
        return conn

    monkeypatch.setattr(sqlite3, "connect", corrupt_staged_connect)
    with pytest.raises(_SE) as corrupt_exc:
        publish_coverage_record(corrupt_dir, record)
    assert corrupt_exc.value.code == "COV_POINT_FORMAT"
    assert not (corrupt_dir / "coverage.sqlite").exists()
    assert not (corrupt_dir / "coverage.json").exists()
    assert list(corrupt_dir.glob("*.booley-staged*")) == []


def test_legacy_gzip_only_coverage_records_are_refused_with_actionable_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from booley.flows.sim import coverage_sqlite as sq
    from booley.flows.sim.coverage_analysis_input import (
        CoverageAnalysisError,
        read_coverage_record,
    )
    from booley.flows.sim.coverage_record_store import load_coverage_record_bytes
    from booley.flows.sim.coverage_reference import resolve_coverage_record_reference
    from booley.flows.sim.record.codec import canonical_json_bytes
    from booley.runtime.runtime_context import RuntimeLocation
    from tests.harness.test_coverage_cli import _booley
    from tests.sandbox_venue_fake import place

    for schema in ("booley.coverage-points/v2", "booley.coverage-points/v1"):
        rec_dir = tmp_path / f"standalone_{schema.rsplit('/', 1)[-1]}"
        cjson = _write_legacy_gzip_record(rec_dir, schema)
        for call in (
            lambda p=cjson: load_coverage_record(p),
            lambda p=cjson: load_coverage_record_bytes(p, p.read_bytes()),
            lambda p=cjson: sq.open_coverage_sqlite_query(p),
        ):
            with pytest.raises(_SE) as exc:
                call()
            assert exc.value.code == "COV_SCHEMA_VERSION_UNSUPPORTED"
            _assert_legacy_gzip_refused(str(exc.value), rec_dir)

    attempt_id = "22222222-2222-4222-8222-222222222222"
    target_dir = tmp_path / "reports" / "sim" / "1" / "targets" / "sim_counter"
    nested_dir = (
        target_dir
        / "record"
        / "work-items"
        / "0001-0123456789abcdef"
        / "attempts"
        / f"0001-{attempt_id}"
        / "coverage-record"
    )
    nested_cjson = _write_legacy_gzip_record(nested_dir, "booley.coverage-points/v2")
    raw_nested = nested_cjson.read_bytes()
    manifest = json.loads(raw_nested)
    ref_doc = {
        "$schema": "booley.coverage-record-reference/v1",
        "simulation_record_id": "11111111-1111-4111-8111-111111111111",
        "simulation_manifest_sha256": f"sha256:{'a' * 64}",
        "target": manifest["target"],
        "origin_invocation_id": manifest["invocation"]["id"],
        "producer_invocation_id": manifest["invocation"]["id"],
        "simulation_work_item_id": "item:0000:0123456789abcdef",
        "simulation_attempt_id": attempt_id,
        "coverage_record": {
            "path_base": "origin_target",
            "coverage_record_id": manifest["coverage_record_id"],
            "schema": manifest["$schema"],
            "path": nested_cjson.relative_to(target_dir).as_posix(),
            "sha256": content_digest(raw_nested),
            "bytes": len(raw_nested),
        },
    }
    ref_path = target_dir / "coverage.json"
    ref_path.write_bytes(canonical_json_bytes(ref_doc))
    with pytest.raises(_SE) as ref_exc:
        resolve_coverage_record_reference(ref_path)
    assert ref_exc.value.code == "COV_SCHEMA_VERSION_UNSUPPORTED"
    _assert_legacy_gzip_refused(str(ref_exc.value), nested_dir)
    for reader in (read_coverage_record, cpq.open_coverage_point_query):
        with pytest.raises(CoverageAnalysisError) as analysis_exc:
            reader(ref_path)
        assert isinstance(analysis_exc.value.__cause__, _SE)
        assert analysis_exc.value.__cause__.code == "COV_SCHEMA_VERSION_UNSUPPORTED"
        _assert_legacy_gzip_refused(str(analysis_exc.value), nested_dir)
    place(monkeypatch, RuntimeLocation.HOST)
    code, _out, err = _booley(monkeypatch, capsys, "coverage", "uncovered", str(ref_path))
    assert code != 0
    _assert_legacy_gzip_refused(err, nested_dir)


def test_publish_refuses_destination_sidecar_and_rolls_back_on_fsync_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim import coverage_sqlite as cs

    record = decode_document(_valid_document(), _TARGET)
    sidecar_dir = tmp_path / "sidecar_dir"
    sidecar_dir.mkdir()
    (sidecar_dir / "coverage.sqlite-wal").mkdir()
    with pytest.raises(_SE) as sidecar_exc:
        cs.publish_coverage_sqlite_record(sidecar_dir, record)
    assert sidecar_exc.value.code == "COV_POINT_FORMAT"
    assert not (sidecar_dir / "coverage.sqlite").exists()
    assert not (sidecar_dir / "coverage.json").exists()

    direct_dir = tmp_path / "direct_sidecar"
    direct_dir.mkdir()
    (direct_dir / "coverage.sqlite-journal").write_bytes(b"stale")
    with pytest.raises(_SE) as direct_exc:
        cs.write_coverage_sqlite(direct_dir / "coverage.sqlite", record)
    assert direct_exc.value.code == "COV_POINT_FORMAT"
    assert not (direct_dir / "coverage.sqlite").exists()

    fsync_dir = tmp_path / "fsync_fail"
    fsync_dir.mkdir()
    real_fsync = cs.fsync_directory
    fail_fsync = True

    def fail_on_dest(directory: Path) -> None:
        if fail_fsync and directory.resolve() == fsync_dir.resolve():
            raise OSError("simulated dir fsync failure")
        real_fsync(directory)

    monkeypatch.setattr(cs, "fsync_directory", fail_on_dest)  # boundary: simulate OS fsync fault
    with pytest.raises(OSError, match="simulated dir fsync failure"):
        cs.publish_coverage_sqlite_record(fsync_dir, record)
    assert not (fsync_dir / "coverage.sqlite").exists()
    assert not (fsync_dir / "coverage.json").exists()

    fail_fsync = False
    paths = cs.publish_coverage_sqlite_record(fsync_dir, record)
    assert paths.coverage_record.is_file() and paths.points.is_file()
