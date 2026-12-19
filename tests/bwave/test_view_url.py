"""The view URL contract: the shared fixture matches, malformed values are refused."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

_FIXTURE = Path(__file__).parent / "fixtures" / "view_urls.json"
_FIXTURE_DATA: dict[str, Any] = json.loads(_FIXTURE.read_text(encoding="utf-8"))
_CASES: list[dict[str, Any]] = _FIXTURE_DATA["cases"]
_RECORD_CASES: list[dict[str, Any]] = _FIXTURE_DATA["record_cases"]
_REC_ID = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize("case", _CASES, ids=[str(i) for i in range(len(_CASES))])
def test_view_url_matches_the_contract_fixture(case: dict[str, Any]) -> None:
    from booley.bwave import view_url as vu

    sel = case["selection"]
    selection = vu.ViewSelection(
        sel["worktree"],
        sel["trace"],
        tuple(vu.ViewRow(r["name"], r["radix"], r["color"]) for r in sel["rows"]),
        int(sel["start"]),
        int(sel["end"]),
        groups=tuple(
            vu.ViewGroup(
                g["name"], tuple(vu.ViewRow(r["name"], r["radix"], r["color"]) for r in g["rows"])
            )
            for g in sel["groups"]
        ),
        markers=tuple(vu.ViewMarker(m["name"], int(m["tick"])) for m in sel["markers"]),
        bracket=(
            vu.ViewBracket(int(sel["bracket"]["start"]), int(sel["bracket"]["end"]))
            if sel["bracket"] is not None
            else None
        ),
        cursor=int(sel["cursor"]) if sel["cursor"] is not None else None,
    )
    assert vu.view_url(selection) == case["url"]
    expected_rows = [r["name"] for r in sel["rows"]] + [
        r["name"] for g in sel["groups"] for r in g["rows"]
    ]
    assert [r.name for r in selection.all_rows] == expected_rows


def test_view_record_url_matches_the_contract_fixture() -> None:
    from booley.bwave import view_url as vu

    for case in _RECORD_CASES:
        rec = case["record"]
        expected = vu.ViewRecordRef(rec["worktree"], rec["record"])
        assert vu.view_url(expected) == case["url"]
        assert len(case["url"]) < vu.MAX_INLINE_URL_LENGTH
    assert vu.is_valid_record_id(_REC_ID)
    assert not vu.is_valid_record_id(_REC_ID.upper())
    assert not vu.is_valid_record_id("short")
    with pytest.raises(vu.ViewUrlError, match="worktree"):
        vu.ViewRecordRef("", _REC_ID)
    with pytest.raises(vu.ViewUrlError, match="record"):
        vu.ViewRecordRef("/w", "not-hex")


@pytest.mark.parametrize(
    ("parser_name", "value", "param"),
    [
        ("parse_row", "a", "row"),
        ("parse_row", "%h", "row"),
        ("parse_row", "a%x", "row"),
        ("parse_row", "a%h@purple", "row"),
        ("parse_row", "a%h@", "row"),
        ("parse_row", "a%h@red@blue", "row"),
        ("parse_ticks", "x:9", "ticks"),
        ("parse_ticks", "5:5", "ticks"),
        ("parse_ticks", "00:9", "ticks"),
        ("parse_ticks", "0:" + "9" * 5000, "ticks"),
        ("parse_cursor", "-1", "cursor"),
        ("parse_cursor", "01", "cursor"),
        ("parse_cursor", "9" * 5000, "cursor"),
    ],
)
def test_parsers_refuse_malformed_values(parser_name: str, value: str, param: str) -> None:
    from booley.bwave import view_url as vu

    parser = getattr(vu, parser_name)
    with pytest.raises(vu.ViewUrlError, match=param):
        parser(value)


def test_view_selection_rejects_bool_float_and_negative_ticks() -> None:
    from booley.bwave.view_url import ViewBracket, ViewMarker, ViewRow, ViewSelection, ViewUrlError

    bad_float: Any = 0.5
    bad_end: Any = 1.5
    with pytest.raises(ViewUrlError, match="marker"):
        ViewMarker("m", -1)
    with pytest.raises(ViewUrlError, match="marker"):
        ViewMarker("m", True)
    with pytest.raises(ViewUrlError, match="bracket"):
        ViewBracket(bad_float, bad_end)
    with pytest.raises(ViewUrlError, match="cursor"):
        ViewSelection("/w", "/w/t.fst", (ViewRow("a", "h"),), 0, 9, cursor=True)


def test_default_view_selection_with_and_without_clock() -> None:
    from booley.bwave import view_url as vu

    listing: dict[str, Any] = {
        "scope_prefix": "tb",
        "clock": "tb.clk",
        "total_ticks": 200,
        "signal_count": 5,
        "signals": [
            {"name": "dut.deep", "width": 8},
            {"name": "b", "width": 1},
            {"name": "clk", "width": 1},
            {"name": "a", "width": 4},
            {"name": "dut.other", "width": 1},
        ],
    }
    with_clk = vu.default_view_selection("/w", "/w/t.fst", listing)
    assert with_clk == vu.ViewSelection(
        "/w",
        "/w/t.fst",
        (vu.ViewRow("tb.clk", "h"), vu.ViewRow("tb.a", "h"), vu.ViewRow("tb.b", "h")),
        0,
        200,
    )
    no_clk_flag = vu.default_view_selection("/w", "/w/t.fst", listing, include_clock=False)
    assert [r.name for r in no_clk_flag.rows] == ["tb.a", "tb.b", "tb.clk"]
    capped = vu.default_view_selection("/w", "/w/t.fst", listing, cap=2)
    assert [r.name for r in capped.rows] == ["tb.clk", "tb.a"]

    clockless = {**listing, "clock": None, "total_ticks": 0}
    no_clk = vu.default_view_selection("/w", "/w/t.fst", clockless)
    assert [r.name for r in no_clk.rows] == ["tb.a", "tb.b", "tb.clk"]
    assert (no_clk.start, no_clk.end) == (0, 1)

    nested_only = {
        "scope_prefix": "",
        "clock": None,
        "total_ticks": 10,
        "signal_count": 4,
        "signals": [
            {"name": "dut.b", "width": 1},
            {"name": "dut.sub.c", "width": 1},
            {"name": "dut.a", "width": 1},
            {"name": "rootio.x", "width": 1},
        ],
    }
    nested = vu.default_view_selection("/w", "/w/t.fst", nested_only)
    assert [r.name for r in nested.rows] == ["dut.a", "dut.b", "rootio.x"]

    # Child scope sharing the top scope's name must not be double-stripped.
    repeated_scope = {
        "scope_prefix": "top",
        "clock": "top.clk",
        "total_ticks": 10,
        "signal_count": 2,
        "signals": [{"name": "clk", "width": 1}, {"name": "top.internal_sig", "width": 8}],
    }
    repeated = vu.default_view_selection("/w", "/w/t.fst", repeated_scope)
    assert [r.name for r in repeated.rows] == ["top.clk"]

    truncated = {**listing, "signal_count": 100}
    with pytest.raises(vu.ViewUrlError, match="truncated"):
        vu.default_view_selection("/w", "/w/t.fst", truncated)
    with pytest.raises(vu.ViewUrlError, match="cap"):
        vu.default_view_selection("/w", "/w/t.fst", listing, cap=0)
    with pytest.raises(vu.ViewUrlError, match="signal"):
        vu.default_view_selection("/w", "/w/t.fst", {**listing, "signal_count": 0, "signals": []})

    assert (
        vu.waveform_open_url("/w/my repo", "/w/t #1.fst")
        == "/waveform/open?worktree=/w/my%20repo&trace=/w/t%20%231.fst"
    )
    with pytest.raises(vu.ViewUrlError, match="worktree"):
        vu.waveform_open_url("", "/w/t.fst")
    with pytest.raises(vu.ViewUrlError, match="trace"):
        vu.waveform_open_url("/w", "")
