"""Worktree-scoped waveform view records: persistence, limits, trace identity, and pruning."""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

from booley.bwave import view_url as vu
from tests.conftest import MINIMAL_FST_BYTES, symlink_or_skip


def _init_worktree(tmp_path: Path, name: str = "wt") -> tuple[Path, Path]:
    worktree = tmp_path / name
    (worktree / ".booley").mkdir(parents=True)
    trace = worktree / "sim" / "dump.fst"
    trace.parent.mkdir(parents=True)
    trace.write_bytes(MINIMAL_FST_BYTES)
    return worktree, trace


def _selection(worktree: Path, trace: Path, row_count: int = 2) -> vu.ViewSelection:
    rows = tuple(vu.ViewRow(f"tb.sig{i}", "h") for i in range(row_count))
    return vu.ViewSelection(
        str(worktree),
        str(trace),
        rows[:1],
        0,
        100,
        groups=(vu.ViewGroup("Bus", rows[1:]),) if row_count > 1 else (),
        markers=(vu.ViewMarker("m0", 10),),
        bracket=vu.ViewBracket(20, 80),
        cursor=50,
    )


def test_write_and_load_view_record_round_trips_short_url_and_enforces_256_row_limit(
    tmp_path: Path,
) -> None:
    from booley.bwave import view_records as vr

    worktree, trace = _init_worktree(tmp_path)
    record = vr.write_view_record(worktree, _selection(worktree, trace, row_count=256))

    assert vu.is_valid_record_id(record.record_id)
    assert len(record.url) < vu.MAX_INLINE_URL_LENGTH
    parts = urlsplit(record.url)
    assert parts.path == vu.VIEW_PATH
    assert parse_qsl(parts.query, keep_blank_values=True) == [
        ("worktree", record.ref.worktree),
        ("record", record.ref.record),
    ]
    loaded = vr.load_view_record(worktree, record.record_id)
    assert loaded == record
    assert not vr.trace_changed(loaded, trace.resolve())
    assert trace.resolve() in vr.named_traces(worktree)

    views_dir = worktree / ".booley" / "build" / "bwave" / "views"
    assert [p.name for p in views_dir.iterdir()] == [f"{record.record_id}.json"]

    # Trace mtime and size changes are detected.
    orig_st = trace.stat()
    os.utime(trace, (orig_st.st_atime, orig_st.st_mtime + 2))
    assert vr.trace_changed(loaded, trace.resolve())
    os.utime(trace, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    assert not vr.trace_changed(loaded, trace.resolve())
    trace.write_bytes(MINIMAL_FST_BYTES + b"\x00")
    assert vr.trace_changed(loaded, trace.resolve())

    # 257 rows are refused on write and on load of a tampered record.
    with pytest.raises(vr.ViewRecordLimitError, match="256"):
        vr.write_view_record(worktree, _selection(worktree, trace, row_count=257))
    rec_file = views_dir / f"{record.record_id}.json"
    tampered = json.loads(rec_file.read_text(encoding="utf-8"))
    tampered["selection"]["rows"].append({"name": "tb.extra", "radix": "h", "color": None})
    rec_file.write_bytes(json.dumps(tampered).encode("utf-8"))
    with pytest.raises(vr.ViewRecordLimitError, match="256"):
        vr.load_view_record(worktree, record.record_id)


def test_view_record_refuses_invalid_inputs_and_corrupt_files(tmp_path: Path) -> None:
    from booley.bwave import view_records as vr

    worktree, trace = _init_worktree(tmp_path)
    other_wt, _ = _init_worktree(tmp_path, "other")
    no_booley = tmp_path / "plain"
    no_booley.mkdir()

    with pytest.raises(vr.ViewRecordError):
        vr.write_view_record(no_booley, _selection(no_booley, trace, row_count=1))
    assert not (no_booley / ".booley").exists()
    assert vr.named_traces(no_booley) == frozenset()
    for bad_sel in (
        _selection(other_wt, trace, row_count=1),
        _selection(worktree, Path("sim/relative.fst"), row_count=1),
        _selection(worktree, worktree / "missing.fst", row_count=1),
        _selection(worktree, worktree / "sim", row_count=1),
    ):
        with pytest.raises(vr.ViewRecordError):
            vr.write_view_record(worktree, bad_sel)

    views_dir = worktree / ".booley" / "build" / "bwave" / "views"
    views_dir.mkdir(parents=True, exist_ok=True)
    for bad_id in ("../escape", "NOTHEX" * 5 + "AA", "0" * 32):
        with pytest.raises(vr.ViewRecordNotFoundError):
            vr.load_view_record(worktree, bad_id)
    with pytest.raises(vr.ViewRecordNotFoundError):
        vr.load_view_record(no_booley, "0" * 32)
    (views_dir / f"{'a' * 32}.json").write_bytes(b"{not-json")
    (views_dir / f"{'c' * 32}.json").write_bytes(
        json.dumps({"schema_version": 99}).encode("utf-8")
    )
    # Bool schema_version, foreign worktree, and mismatched id are rejected by load and named_traces.
    foreign_trace = other_wt / "sim" / "dump.fst"
    bool_trace = worktree / "sim" / "bool_ver.fst"
    bool_trace.write_bytes(MINIMAL_FST_BYTES)
    good = vr.write_view_record(worktree, _selection(worktree, trace, row_count=1))
    base_doc = json.loads((views_dir / f"{good.record_id}.json").read_text(encoding="utf-8"))
    for rec_id, overrides in (
        ("d" * 32, {"schema_version": True, "id": "d" * 32, "trace": str(bool_trace)}),
        (
            "e" * 32,
            {
                "id": "e" * 32,
                "worktree": str(other_wt),
                "trace": str(foreign_trace),
                "selection": {
                    **base_doc["selection"],
                    "worktree": str(other_wt),
                    "trace": str(foreign_trace),
                },
            },
        ),
        ("f" * 32, {"id": "0" * 32}),
    ):
        (views_dir / f"{rec_id}.json").write_bytes(json.dumps({**base_doc, **overrides}).encode())
    for bad_id in ("a" * 32, "c" * 32, "d" * 32, "e" * 32, "f" * 32):
        with pytest.raises(vr.ViewRecordNotFoundError):
            vr.load_view_record(worktree, bad_id)
    named = vr.named_traces(worktree)
    assert bool_trace.resolve() not in named
    assert foreign_trace.resolve() not in named


def test_writing_a_view_record_prunes_only_records_whose_trace_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.bwave import view_records as vr

    worktree, live_trace = _init_worktree(tmp_path, "wt")
    other_wt, other_trace = _init_worktree(tmp_path, "other")
    gone_trace = worktree / "sim" / "gone.fst"
    gone_trace.write_bytes(MINIMAL_FST_BYTES)

    keep_rec = vr.write_view_record(worktree, _selection(worktree, live_trace, row_count=1))
    gone_rec = vr.write_view_record(worktree, _selection(worktree, gone_trace, row_count=1))
    other_rec = vr.write_view_record(other_wt, _selection(other_wt, other_trace, row_count=1))

    # Modify live_trace, delete gone_trace, and plant a NUL-trace corrupt record.
    live_trace.write_bytes(MINIMAL_FST_BYTES + b"x")
    gone_trace.unlink()
    views_dir = worktree / ".booley" / "build" / "bwave" / "views"
    corrupt_file = views_dir / f"{'b' * 32}.json"
    corrupt_file.write_bytes(json.dumps({"trace": "bad\u0000path.fst"}).encode("utf-8"))

    fresh_rec = vr.write_view_record(worktree, _selection(worktree, live_trace, row_count=1))

    assert vr.load_view_record(worktree, keep_rec.record_id) == keep_rec
    assert vr.load_view_record(worktree, fresh_rec.record_id) == fresh_rec
    assert vr.load_view_record(other_wt, other_rec.record_id) == other_rec
    assert corrupt_file.exists()
    with pytest.raises(vr.ViewRecordNotFoundError):
        vr.load_view_record(worktree, gone_rec.record_id)

    # A transient OSError while unlinking a stale record must not abort write_view_record.
    locked_trace = worktree / "sim" / "locked.fst"
    locked_trace.write_bytes(MINIMAL_FST_BYTES)
    vr.write_view_record(worktree, _selection(worktree, locked_trace, row_count=1))
    locked_trace.unlink()

    def _fail_unlink(_path: Path, *, missing_ok: bool = False) -> None:
        raise PermissionError("file locked")

    monkeypatch.setattr(  # boundary: simulate OS PermissionError on stale-record unlink
        vr, "unlink_file", _fail_unlink
    )
    after_lock = vr.write_view_record(worktree, _selection(worktree, live_trace, row_count=1))
    assert vr.load_view_record(worktree, after_lock.record_id) == after_lock


def test_writing_a_view_record_prunes_dangling_symlink_trace(tmp_path: Path) -> None:
    from booley.bwave import view_records as vr

    worktree, live_trace = _init_worktree(tmp_path, "wt")
    link_target = worktree / "sim" / "target.fst"
    link_target.write_bytes(MINIMAL_FST_BYTES)
    link_trace = worktree / "sim" / "link.fst"
    symlink_or_skip(link_trace, link_target)

    link_rec = vr.write_view_record(worktree, _selection(worktree, link_trace, row_count=1))
    link_target.unlink()
    vr.write_view_record(worktree, _selection(worktree, live_trace, row_count=1))
    with pytest.raises(vr.ViewRecordNotFoundError):
        vr.load_view_record(worktree, link_rec.record_id)


def test_build_view_link_handles_inline_spillover_force_record_and_row_limit(
    tmp_path: Path,
) -> None:
    from booley.bwave import view_records as vr

    wt, trace = _init_worktree(tmp_path)
    origin, views = "http://127.0.0.1:8090", wt / ".booley" / "build" / "bwave" / "views"
    short = _selection(wt, trace, row_count=2)
    assert vr.parse_selection(vr.selection_payload(short)) == short

    inline = vr.build_view_link(wt, short, origin=origin)
    assert inline.record_id is None and inline.url == vu.view_url(short)
    inline_params = dict(parse_qsl(urlsplit(inline.url).query, keep_blank_values=True))
    assert "trace" in inline_params and "record" not in inline_params
    assert not views.exists()

    forced = vr.build_view_link(wt, short, origin=origin, force_record=True)
    assert forced.record_id is not None and vu.is_valid_record_id(forced.record_id)
    forced_parts = urlsplit(forced.url)
    assert forced_parts.path == vu.VIEW_PATH
    assert parse_qsl(forced_parts.query, keep_blank_values=True) == [
        ("worktree", str(wt)),
        ("record", forced.record_id),
    ]
    forced_file = views / f"{forced.record_id}.json"
    forced_bytes = forced_file.read_bytes()

    long_rows = tuple(vu.ViewRow(f"tb.sig_{i:03d}_{'x' * 50}", "h") for i in range(40))
    long_sel = vu.ViewSelection(str(wt), str(trace), long_rows, 0, 100)
    assert len(origin + vu.view_url(long_sel)) > vu.MAX_INLINE_URL_LENGTH
    spilled = vr.build_view_link(wt, long_sel, origin=origin)
    assert spilled.record_id not in (None, forced.record_id)
    assert vr.load_view_record(wt, spilled.record_id).selection == long_sel
    assert forced_file.read_bytes() == forced_bytes

    with pytest.raises(vr.ViewRecordLimitError, match="256"):
        vr.build_view_link(
            wt, _selection(wt, trace, row_count=vr.MAX_VIEW_ROWS + 1), origin=origin
        )
