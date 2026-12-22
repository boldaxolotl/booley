"""Several signals behind one pattern: ``find`` selectors pick by time, full names pick one.

The fixture holds ``top.x`` (changes at ticks 10 and 30) and ``top.u.top.x``
(changes at 5 and 20), so walk order (``top.x`` first) and time order
disagree. ``top.y`` and ``top.u.y`` change together at 10 and 30 for ties;
``top.m[0]`` and ``top.u.top.m[0]`` are array elements. The
clock rises at 3, 7, 11, ...: in sync mode ``x`` changes at cycles 3 and 8,
``u.top.x`` at 2 and 6.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from tests.bwave.native_binary import require_native_binary
from tests.subprocess_budget import run_bounded_child

pytestmark = pytest.mark.native_bwave

_HEADER = """\
$timescale 1ns $end
$scope module top $end
$var wire 1 ! clk $end
$var wire 1 " x $end
$var wire 1 & m [0] $end
$var wire 1 $ y $end
$scope module u $end
$var wire 1 % y $end
$scope module top $end
$var wire 1 # x $end
$var wire 1 ( m [0] $end
$upscope $end
$upscope $end
$upscope $end
$enddefinitions $end
"""
# Clock edges are added in `_vcd`; ties: `top.y` and `top.u.y` change together.
_CHANGES = {
    0: ["0!", '0"', "0#", "0$", "0%", "0&", "0("],
    5: ["1#"],
    10: ['1"', "1$", "1%"],
    20: ["0#"],
    30: ['0"', "0$", "0%"],
}

NOTE = (
    "'x' matches 2 signals in different scopes: top.x, top.u.top.x; pass the full path to pick one"
)


def _vcd() -> str:
    events = {tick: list(values) for tick, values in _CHANGES.items()}
    for rise in range(3, 48, 4):
        events.setdefault(rise, []).append("1!")
        events.setdefault(rise + 2, []).append("0!")
    return _HEADER + "".join(
        f"#{t}\n" + "".join(f"{v}\n" for v in events[t]) for t in sorted(events)
    )


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return run_bounded_child([str(require_native_binary()), *args])


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> str:
    directory = tmp_path_factory.mktemp("multi-signal")
    vcd = directory / "t.vcd"
    vcd.write_text(_vcd(), encoding="utf-8")
    out = directory / "t.fst"
    result = _run("build", str(vcd), "-o", str(out))
    assert result.returncode == 0, result.stderr
    return str(out)


def _json(*args: str) -> dict:
    result = _run(*args, "--format", "json")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _picked(store: str, pattern: str, mode: list[str], selector: list[str]) -> tuple[int, str]:
    """(time, scope-relative name) of the one match a selector returns."""
    (match,) = _json("find", store, pattern, "change", *mode, *selector)["data"]["matches"]
    return match["time"], match["name"]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (
            [],
            {
                "--first": (2, "u.top.x"),
                "--after 1": (2, "u.top.x"),
                "--last": (8, "x"),
                "--before 4": (3, "x"),
            },
        ),
        (
            ["--async"],
            {
                "--first": (5, "u.top.x"),
                "--after 1": (5, "u.top.x"),
                "--last": (30, "x"),
                "--before 15": (10, "x"),
            },
        ),
    ],
    ids=["sync", "async"],
)
def test_selectors_pick_by_time_across_signals(
    store: str, mode: list[str], expected: dict
) -> None:
    """AC1: the earliest or latest match over every matched signal, not the walk's first or last."""
    picked = {selector: _picked(store, "*x", mode, selector.split()) for selector in expected}
    assert picked == expected
    # `--count` keeps its results: `--after` prints only the count, `--before`
    # its one row and the count of every match up to N.
    after = _json("find", store, "*x", "change", *mode, "--after", "1", "--count")["data"]
    assert (after["count"], after["matches"]) == (1, [])
    before = next(selector for selector in expected if selector.startswith("--before"))
    counted = _json("find", store, "*x", "change", *mode, *before.split(), "--count")["data"]
    rows = [(match["time"], match["name"]) for match in counted["matches"]]
    assert (counted["count"], rows) == (2, [expected[before]])


def test_same_time_tie_picks_the_earlier_walked_signal(store: str) -> None:
    """AC2: ``top.y`` is walked before ``top.u.y``, and both change at the same times."""
    picked = {
        (tuple(mode), selector): _picked(store, "*y", mode, [selector])
        for mode in ([], ["--async"])
        for selector in ("--first", "--last")
    }
    assert picked == {
        ((), "--first"): (3, "y"),
        ((), "--last"): (8, "y"),
        (("--async",), "--first"): (10, "y"),
        (("--async",), "--last"): (30, "y"),
    }


def _names(data: dict, key: str) -> set[str]:
    return {f"{data['scope_prefix']}.{entry['name']}" for entry in data[key]}


def test_full_name_selects_only_that_signal(store: str) -> None:
    """AC3, AC6: ``top.x`` names one signal in ``find`` and ``value``; ``x`` still matches both."""
    selected = {
        pattern: (
            _names(_json("find", store, pattern, "change", "--async")["data"], "matches"),
            _names(
                _json("value", store, "--at", "20t", "--async", "-s", pattern)["data"], "signals"
            ),
        )
        for pattern in ("top.x", "x")
    }
    both = {"top.x", "top.u.top.x"}
    assert selected == {"top.x": ({"top.x"}, {"top.x"}), "x": (both, both)}
    # A Virtual Signal reference must name exactly one stored signal.
    virtual = {
        ref: _run(
            "find", store, "--virtual", f"v = {ref}", "v", "0", "--async", "--count"
        ).returncode
        for ref in ("top.x", "top.m[0]", "m[0]")
    }
    assert virtual == {"top.x": 0, "top.m[0]": 0, "m[0]": 2}


def test_find_notes_a_bare_name_in_several_scopes(store: str) -> None:
    """AC5: ``find x`` prints the multi-scope note (JSON: ``warnings``); ``top.x`` does not."""
    text = _run("find", store, "x", "change", "--async")
    assert text.returncode == 0, text.stderr
    assert text.stderr.count(f"# NOTE: {NOTE}\n") == 1, text.stderr
    assert NOTE in _json("find", store, "x", "change", "--async")["warnings"]
    full = _run("find", store, "top.x", "change", "--async")
    assert "NOTE" not in full.stderr, full.stderr
