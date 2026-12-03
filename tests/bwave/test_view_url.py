"""The view URL contract: the shared fixture round-trips, malformed URLs are refused."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

_FIXTURE = Path(__file__).parent / "fixtures" / "view_urls.json"
_FIXTURE_DATA: dict[str, Any] = json.loads(_FIXTURE.read_text(encoding="utf-8"))
_CASES: list[dict[str, Any]] = _FIXTURE_DATA["cases"]
_RECORD_CASES: list[dict[str, Any]] = _FIXTURE_DATA["record_cases"]
_BASE = "/waveform?worktree=/w&trace=/w/t.fst&row=a%25h&ticks=0:9"
_REC_ID = "0123456789abcdef0123456789abcdef"
_REC_BASE = f"/waveform?worktree=/w&record={_REC_ID}"


@pytest.mark.parametrize("case", _CASES, ids=[str(i) for i in range(len(_CASES))])
def test_view_url_round_trips_the_contract_fixture(case: dict[str, Any]) -> None:
    from booley.bwave import view_url as vu

    parsed = vu.parse_view_url(case["url"])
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
    assert parsed == selection
    assert vu.view_url(selection) == case["url"]
    expected_rows = [r["name"] for r in sel["rows"]] + [
        r["name"] for g in sel["groups"] for r in g["rows"]
    ]
    assert [r.name for r in selection.all_rows] == expected_rows


def test_view_record_url_round_trips_the_contract_fixture() -> None:
    from booley.bwave import view_url as vu

    for case in _RECORD_CASES:
        rec = case["record"]
        expected = vu.ViewRecordRef(rec["worktree"], rec["record"])
        assert vu.parse_view_url(case["url"]) == expected
        assert vu.view_url(expected) == case["url"]
        assert len(case["url"]) < vu.MAX_INLINE_URL_LENGTH
    assert vu.is_valid_record_id(_REC_ID)
    assert not vu.is_valid_record_id(_REC_ID.upper())
    assert not vu.is_valid_record_id("short")
    with pytest.raises(vu.ViewUrlError, match="worktree"):
        vu.ViewRecordRef("", _REC_ID)
    with pytest.raises(vu.ViewUrlError, match="record"):
        vu.ViewRecordRef("/w", "not-hex")


def test_parse_view_url_ignores_the_origin() -> None:
    from booley.bwave.view_url import parse_view_url

    assert parse_view_url("http://127.0.0.1:1" + _BASE) == parse_view_url(_BASE)


@pytest.mark.parametrize(
    ("url", "param"),
    [
        (_BASE.replace("/waveform", "/other"), "path"),
        (_BASE + "&bogus=1", "bogus"),
        (_BASE.replace("&trace=/w/t.fst", ""), "trace"),
        (_BASE + "&worktree=/v", "worktree"),
        (_BASE.replace("worktree=/w", "worktree="), "worktree"),
        (_BASE.replace("a%25h", "a"), "row"),
        (_BASE.replace("a%25h", "%25h"), "row"),
        (_BASE.replace("a%25h", "a%25x"), "row"),
        (_BASE.replace("a%25h", "a%25h%40purple"), "row"),
        (_BASE.replace("a%25h", "a%25h%40"), "row"),
        (_BASE.replace("a%25h", "a%25h%40red%40blue"), "row"),
        (_BASE.replace("0:9", "x:9"), "ticks"),
        (_BASE.replace("0:9", "5:5"), "ticks"),
        (_BASE.replace("0:9", "00:9"), "ticks"),
        (_BASE.replace("0:9", "0:" + "9" * 5000), "ticks"),
        (_BASE.replace("&row=a%25h", ""), "row"),
        (_BASE + "&group=", "group"),
        (_BASE + "&group=Empty", "group"),
        (_BASE + "&group=A&group=B&row=b%25b", "group"),
        (_BASE + "&marker=no_colon", "marker"),
        (_BASE + "&marker=:5", "marker"),
        (_BASE + "&marker=m:-1", "marker"),
        (_BASE + "&marker=m:01", "marker"),
        (_BASE + "&marker=m:" + "9" * 5000, "marker"),
        (_BASE + "&bracket=5:5", "bracket"),
        (_BASE + "&bracket=0:2&bracket=3:4", "bracket"),
        (_BASE + "&cursor=-1", "cursor"),
        (_BASE + "&cursor=01", "cursor"),
        (_BASE + "&cursor=1&cursor=2", "cursor"),
        (_REC_BASE.replace(_REC_ID, ""), "record"),
        (_REC_BASE.replace(_REC_ID, _REC_ID.upper()), "record"),
        (_REC_BASE.replace(_REC_ID, "../etc/passwd"), "record"),
        (_REC_BASE + f"&record={_REC_ID}", "record"),
        (_REC_BASE.replace("worktree=/w&", ""), "worktree"),
        (_REC_BASE + "&trace=/w/t.fst", "record"),
        (_REC_BASE + "&row=a%25h", "record"),
        (_REC_BASE + "&ticks=0:9", "record"),
    ],
)
def test_parse_view_url_refuses_a_malformed_url(url: str, param: str) -> None:
    from booley.bwave.view_url import ViewUrlError, parse_view_url

    with pytest.raises(ViewUrlError, match=param):
        parse_view_url(url)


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
