"""The view URL contract: the shared fixture round-trips, malformed URLs are refused."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

_FIXTURE = Path(__file__).parent / "fixtures" / "view_urls.json"
_CASES: list[dict[str, Any]] = json.loads(_FIXTURE.read_text(encoding="utf-8"))["cases"]
_BASE = "/waveform?worktree=/w&trace=/w/t.fst&row=a%25h&ticks=0:9"


@pytest.mark.parametrize("case", _CASES, ids=[str(i) for i in range(len(_CASES))])
def test_view_url_round_trips_the_contract_fixture(case: dict[str, Any]) -> None:
    from booley.bwave.view_url import ViewRow, ViewSelection, parse_view_url, view_url

    sel = case["selection"]
    selection = ViewSelection(
        sel["worktree"],
        sel["trace"],
        tuple(ViewRow(row["name"], row["radix"]) for row in sel["rows"]),
        int(sel["start"]),
        int(sel["end"]),
    )
    assert parse_view_url(case["url"]) == selection
    assert view_url(selection) == case["url"]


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
        (_BASE.replace("0:9", "x:9"), "ticks"),
        (_BASE.replace("0:9", "5:5"), "ticks"),
        (_BASE.replace("0:9", "00:9"), "ticks"),
        (_BASE.replace("0:9", "0:" + "9" * 5000), "ticks"),
        (_BASE.replace("&row=a%25h", ""), "row"),
    ],
)
def test_parse_view_url_refuses_a_malformed_url(url: str, param: str) -> None:
    from booley.bwave.view_url import ViewUrlError, parse_view_url

    with pytest.raises(ViewUrlError, match=param):
        parse_view_url(url)
