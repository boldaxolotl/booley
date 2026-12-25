"""`booley dashboard`: waveform view page URL parsing, requests, drawing data, and error display."""

from __future__ import annotations

import itertools
import json
import os
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit

import pytest
from starlette.testclient import TestClient

from tests.bwave.native_binary import fake_native_binary
from tests.harness import test_dashboard_web as web_tests
from tests.harness import test_dashboard_web_waveform as wf
from tests.subprocess_budget import run_bounded_child

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

world = web_tests.world

PROBE = Path(__file__).with_name("waveform_page_probe.cjs")
FIXTURE = Path(__file__).resolve().parents[1] / "bwave" / "fixtures" / "view_urls.json"
FIXTURE_DATA: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
CASES: list[dict[str, Any]] = FIXTURE_DATA["cases"]
RECORD_CASES: list[dict[str, Any]] = FIXTURE_DATA["record_cases"]
BASE_URL = "/waveform?worktree=/w&trace=/w/t.fst&row=a%25h&ticks=0:9"
REC_ID = "0123456789abcdef0123456789abcdef"
REC_URL = f"/waveform?worktree=/w&record={REC_ID}"


def _waveform_assets(client: TestClient) -> tuple[str, str]:
    js = client.get("/assets/waveform.js")
    css = client.get("/assets/waveform.css")
    assert js.status_code == 200 and css.status_code == 200
    return js.text, css.text


def _run_probe(
    assets: tuple[str, str], scenario: dict[str, Any], tmp_path: Path
) -> dict[str, Any]:
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("CI must run the waveform page probe: install Node.js")
        pytest.skip("Node.js is required for the waveform page probe")
    js, css = assets
    tmp_path.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "waveform.js"
    script.write_bytes(js.encode())
    scenario_file = tmp_path / "scenario.json"
    scenario_file.write_bytes(json.dumps({**scenario, "css": css}).encode())
    done = run_bounded_child([node, str(PROBE), str(script), str(scenario_file)])
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(done.stdout)


def _hatches(ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each stroked clip region: its rects, stroke colour, and line properties."""
    found = []
    for i, op in enumerate(ops):
        if op["op"] != "clip":
            continue
        end = next(j for j in range(i, len(ops)) if ops[j]["op"] == "restore")
        block = ops[i:end]
        strokes = [o["stroke"] for o in block if o["op"] == "stroke"]
        if not strokes:
            continue
        begin = next(j for j in range(i, -1, -1) if ops[j]["op"] == "beginPath")
        rects = [o["args"] for o in ops[begin:i] if o["op"] == "rect"]
        starts = [o["args"] for o in block if o["op"] == "moveTo"]
        ends = [o["args"] for o in block if o["op"] == "lineTo"]
        left, right = min(r[0] for r in rects), max(r[0] + r[2] for r in rects)
        height = rects[0][3]
        found.append(
            {
                "rects": rects,
                "stroke": strokes[0],
                "plain": not any(o["op"] in ("setLineDash", "fill", "fillRect") for o in block),
                "diagonal": all(
                    b[0] - a[0] == height and a[1] - b[1] == height
                    for a, b in zip(starts, ends, strict=True)
                ),
                "covers": starts[0][0] <= left - height + 5 and starts[-1][0] >= right - 5,
            }
        )
    return found


def _hatch(stroke: str, *rect: int) -> dict[str, Any]:
    return {
        "rects": [list(rect)],
        "stroke": stroke,
        "plain": True,
        "diagonal": True,
        "covers": True,
    }


def test_page_parses_the_shared_url_contract_fixture(world, tmp_path):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    bad_urls = [
        (BASE_URL.replace("/waveform", "/other"), "path"),
        (BASE_URL + "&bogus=1", "bogus"),
        (BASE_URL.replace("&trace=/w/t.fst", ""), "trace"),
        (BASE_URL + "&worktree=/v", "worktree"),
        (BASE_URL.replace("worktree=/w", "worktree="), "worktree"),
        (BASE_URL.replace("a%25h", "a"), "row"),
        (BASE_URL.replace("a%25h", "%25h"), "row"),
        (BASE_URL.replace("a%25h", "a%25x"), "row"),
        (BASE_URL.replace("a%25h", "a%25h%40purple"), "row"),
        (BASE_URL.replace("a%25h", "a%25h%40"), "row"),
        (BASE_URL.replace("a%25h", "a%25h%40red%40blue"), "row"),
        (BASE_URL.replace("0:9", "x:9"), "ticks"),
        (BASE_URL.replace("0:9", "5:5"), "ticks"),
        (BASE_URL.replace("0:9", "00:9"), "ticks"),
        (BASE_URL.replace("0:9", "0:" + "9" * 5000), "ticks"),
        (BASE_URL.replace("&row=a%25h", ""), "row"),
        (BASE_URL + "&group=", "group"),
        (BASE_URL + "&group=Empty", "group"),
        (BASE_URL + "&group=A&group=B&row=b%25b", "group"),
        (BASE_URL + "&marker=no_colon", "marker"),
        (BASE_URL + "&marker=:5", "marker"),
        (BASE_URL + "&marker=m:-1", "marker"),
        (BASE_URL + "&marker=m:01", "marker"),
        (BASE_URL + "&bracket=5:5", "bracket"),
        (BASE_URL + "&bracket=0:2&bracket=3:4", "bracket"),
        (BASE_URL + "&cursor=-1", "cursor"),
        (BASE_URL + "&cursor=01", "cursor"),
        (BASE_URL + "&cursor=1&cursor=2", "cursor"),
        (REC_URL.replace(REC_ID, ""), "record"),
        (REC_URL.replace(REC_ID, REC_ID.upper()), "record"),
        (REC_URL.replace(REC_ID, "../bad"), "record"),
        (REC_URL + f"&record={REC_ID}", "record"),
        (REC_URL.replace("worktree=/w&", ""), "worktree"),
        (REC_URL + "&trace=/w/t.fst", "record"),
        (REC_URL + "&row=a%25h", "record"),
    ]
    urls = (
        [c["url"] for c in CASES]
        + [c["url"] for c in RECORD_CASES]
        + ["http://127.0.0.1:8090" + BASE_URL]
        + [u for u, _ in bad_urls]
    )
    out = _run_probe(assets, {"mode": "parse", "urls": urls}, tmp_path)["results"]
    for idx, case in enumerate(CASES):
        assert out[idx] == {"ok": True, "value": case["selection"]}
    offset = len(CASES)
    for idx, case in enumerate(RECORD_CASES):
        assert out[offset + idx] == {"ok": True, "value": case["record"]}
    origin_idx = offset + len(RECORD_CASES)
    assert out[origin_idx]["ok"] is True
    for (url, expected), result in zip(bad_urls, out[origin_idx + 1 :], strict=True):
        assert not result["ok"], url
        assert expected in result["error"].lower(), (url, result["error"])


def test_page_requests_match_the_waveform_routes_for_url_and_width(world, tmp_path, monkeypatch):
    fake = wf._engine(tmp_path, monkeypatch)
    trace = wf._named(world.wt, "sim/dump 1.fst")
    view_url = (
        f"/waveform?worktree={world.wt}&trace={trace}"
        "&row=tb.clk%25b%40green&group=Bus&row=tb.dut.data%5B7%3A0%5D%25h%40blue"
        "&ticks=9007199254740993:18446744073709551615"
    )
    with wf._client(world) as client:
        assets = _waveform_assets(client)
        page_out = _run_probe(
            assets,
            {
                "mode": "page",
                "url": view_url,
                "width": 600,
                "routes": {
                    "/api/waveform/info": [
                        {
                            "status": 200,
                            "body": {
                                "time_unit": "10ps",
                                "end_tick": 200,
                                "rows": [
                                    {"name": "tb.clk", "width": 1},
                                    {"name": "tb.dut.data[7:0]", "width": 8},
                                ],
                            },
                        }
                    ],
                    "/api/waveform/window": [{"status": 200, "body": wf.WINDOW}],
                    "/api/waveform/scope": [_ok({"scope": None, "scopes": [], "signals": []})],
                },
                "steps": [{"clickButton": "wave-trace-copy"}],
            },
            tmp_path / "probe",
        )
        # The info answer sends no name, so the page falls back to the file name.
        assert page_out["views"][0]["traceText"] == "dump 1.fst"
        assert page_out["views"][0]["traceTitle"] == str(trace)
        assert page_out["copied"] == [str(trace)] and page_out["traceCopyText"] == "Copied"
        assert [urlsplit(f["url"]).path for f in page_out["fetches"]] == [
            "/api/waveform/info",
            "/api/waveform/window",
            "/api/waveform/scope",
        ]
        info_qs = parse_qs(urlsplit(page_out["fetches"][0]["url"]).query)
        win_qs = parse_qs(urlsplit(page_out["fetches"][1]["url"]).query)
        assert info_qs == {
            "worktree": [str(world.wt)],
            "trace": [str(trace)],
            "row": ["tb.clk", "tb.dut.data[7:0]"],
        }
        assert win_qs["columns"] == ["600"]
        assert win_qs["ticks"] == ["9007199254740993:18446744073709551615"]
        assert win_qs["row"] == ["tb.clk%b", "tb.dut.data[7:0]%h"]
        assert len(win_qs["view"]) == 1 and win_qs["view"][0]
        # Replay exact page URLs against the live Starlette routes.
        assert client.get(page_out["fetches"][0]["url"]).status_code == 200
        assert client.get(page_out["fetches"][1]["url"]).status_code == 200
    assert [call.args[0] for call in fake.calls()] == ["list", "window"]
    assert "--columns=600" in fake.calls()[1].args


def _rich_window_json() -> str:
    return json.dumps(
        {
            "start": 0,
            "end": 100,
            "columns": 10,
            "rows": [
                {
                    "name": "tb.clk",
                    "width": 1,
                    "initial": {"bits": "0", "value": "0"},
                    "changes": [
                        {"tick": 20, "count": 1, "bits": "1", "value": "1"},
                        {"tick": 40, "count": 1, "bits": "x", "value": "x"},
                        {"tick": 60, "count": 1, "bits": "z", "value": "z"},
                        {"tick": 75, "count": 5, "bits": "1", "value": "1"},
                    ],
                },
                {
                    "name": "tb.bus",
                    "width": 8,
                    "initial": {"bits": "11111111", "value": "FF"},
                    "changes": [
                        {"tick": 25, "count": 1, "bits": "0001xxxx", "value": "1x"},
                        {"tick": 50, "count": 1, "bits": "zzzz0000", "value": "z0"},
                        {"tick": 85, "count": 3, "bits": "00001010", "value": "0A"},
                    ],
                },
                {
                    "name": "tb.temp",
                    "width": 0,
                    "initial": {"bits": None, "value": "1.5"},
                    "changes": [{"tick": 50, "count": 1, "bits": None, "value": "2.25"}],
                },
            ],
        }
    )


def test_drawing_data_covers_bit_bus_xz_and_many_changes_columns(world, tmp_path):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    out = _run_probe(
        assets,
        {
            "mode": "drawing",
            "info": {"time_unit": "10ps", "end_tick": 100, "rows": []},
            "windowJson": _rich_window_json(),
            "width": 500,
            "renderThemes": ["light", "dark"],
        },
        tmp_path / "rich",
    )
    drawing = out["drawing"]
    assert drawing["axis"][0]["label"] == "0.0 ns"
    bit_segs, bus_segs, real_segs = (row["segments"] for row in drawing["rows"])
    assert [(s["kind"], s.get("level"), s.get("state")) for s in bit_segs] == [
        ("bit", "0", "known"),
        ("bit", "1", "known"),
        ("bit", "x", "x"),
        ("bit", "z", "z"),
        ("transition", None, None),
        ("bit", "1", "known"),
    ]
    assert bit_segs[4]["x0"] == 350 and bit_segs[4]["x1"] == 400
    assert [(s["kind"], s.get("state"), s.get("value")) for s in bus_segs] == [
        ("bus", "known", "FF"),
        ("bus", "x", "1x"),
        ("bus", "z", "z0"),
        ("transition", None, None),
        ("bus", "known", "0A"),
    ]
    assert [(s["kind"], s["state"], s["value"]) for s in real_segs] == [
        ("bus", "known", "1.5"),
        ("bus", "known", "2.25"),
    ]
    # Light and dark render distinct theme colors; x/z/transition use distinct styles.
    light_fills = {o["fill"] for o in out["renders"]["light"]}
    light_strokes = {o["stroke"] for o in out["renders"]["light"]}
    dark_fills = {o["fill"] for o in out["renders"]["dark"]}
    assert {"oklch(99.2% 0 0)", "oklch(63.7% 0.237 25.331 / 0.14)"} <= light_fills
    assert {"#000", "oklch(63.7% 0.237 25.331 / 0.24)"} <= dark_fills
    # Dense stretches are unfilled, undashed row-colour diagonals, unlike steady, X, and Z.
    for theme, known in (
        ("light", "oklch(50.8% 0.118 165.612)"),
        ("dark", "oklch(76.5% 0.177 163.223)"),
    ):
        assert _hatches(out["renders"][theme]) == [
            _hatch(known, 350, 34, 50, 20),
            _hatch(known, 400, 66, 50, 20),
        ]
    assert {"oklch(63.7% 0.237 25.331)", "oklch(58% 0.16 70)"} <= light_strokes
    assert any(
        o["op"] == "setLineDash" and o["args"][0] == [4, 3] for o in out["renders"]["light"]
    )
    # 64-bit adjacent ticks + signal name containing `"start":123` decode losslessly.
    raw_u64 = (
        '{"start":9007199254740992,"end":9007199254740993,"columns":1,"rows":['
        '{"name":"tb.\\"start\\":123","width":1,"initial":{"bits":"0","value":"0"},'
        '"changes":[{"tick":9007199254740993,"count":1,"bits":"1","value":"1"}]}]}'
    )
    u64_out = _run_probe(
        assets,
        {
            "mode": "drawing",
            "info": {"time_unit": None, "end_tick": 0, "rows": []},
            "windowJson": raw_u64,
            "width": 400,
        },
        tmp_path / "u64",
    )["drawing"]
    assert u64_out["rows"][0]["name"] == 'tb."start":123'
    assert u64_out["axis"][0]["label"] == "9007199254740992t"
    # Narrow plot widths still emit axis ticks, and short-window glitches anchor at their tick.
    narrow = _run_probe(
        assets,
        {
            "mode": "drawing",
            "info": {"time_unit": "1ns", "end_tick": 48, "rows": []},
            "windowData": {"start": 1, "end": 48, "columns": 60, "rows": []},
            "width": 60,
        },
        tmp_path / "narrow",
    )["drawing"]
    assert [t["label"] for t in narrow["axis"]] == ["1 ns", "48 ns"]
    glitch = _run_probe(
        assets,
        {
            "mode": "drawing",
            "info": {"time_unit": "1ns", "end_tick": 30, "rows": []},
            "windowData": {
                "start": 10,
                "end": 30,
                "columns": 600,
                "rows": [
                    {
                        "name": "tb.g",
                        "width": 1,
                        "initial": {"bits": "0", "value": "0"},
                        "changes": [{"tick": 15, "count": 2, "bits": "0", "value": "0"}],
                    }
                ],
            },
            "width": 600,
        },
        tmp_path / "glitch",
    )["drawing"]
    glitch_seg = glitch["rows"][0]["segments"][1]
    assert (
        glitch_seg["kind"] == "transition" and glitch_seg["x0"] == 150 and glitch_seg["x1"] == 151
    )


def _single_bit_window(cols: int, val: str) -> dict[str, Any]:
    return {
        "start": 0,
        "end": 100,
        "columns": cols,
        "rows": [
            {"name": "tb.clk", "width": 1, "initial": {"bits": val, "value": val}, "changes": []}
        ],
    }


def test_resize_refetches_at_new_width_after_a_failed_or_drawn_answer(world, tmp_path):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    info_body = {"time_unit": "1ns", "end_tick": 100, "rows": [{"name": "tb.clk", "width": 1}]}
    out = _run_probe(
        assets,
        {
            "mode": "page",
            "url": "/waveform?worktree=/w&trace=/w/t.fst&row=tb.clk%25b&ticks=0:100",
            "width": 400,
            "routes": {
                "/api/waveform/info": [{"status": 200, "body": info_body}],
                "/api/waveform/window": [
                    {"status": 409, "body": {"error": "superseded"}, "held": True},
                    {"status": 200, "body": _single_bit_window(500, "1")},
                    {"status": 200, "body": _single_bit_window(600, "0"), "held": True},
                    {"status": 200, "body": _single_bit_window(700, "1")},
                ],
            },
            "steps": [
                {"resize": 500},
                {"release": "/api/waveform/window"},
                {"resize": 600},
                {"resize": 700},
                {"release": "/api/waveform/window"},
                {"theme": "light"},
            ],
        },
        tmp_path,
    )
    win_fetches = [f for f in out["fetches"] if urlsplit(f["url"]).path == "/api/waveform/window"]
    assert [parse_qs(urlsplit(f["url"]).query)["columns"][0] for f in win_fetches] == [
        "400",
        "500",
        "600",
        "700",
    ]
    assert (
        out["errorHidden"] is True and out["viewHidden"] is False and out["viewState"] == "ready"
    )
    assert out["canvas"]["width"] == 1400  # 700 * dpr(2)
    assert out["views"][-2]["lastBg"] == "#000"
    assert out["views"][-1]["lastBg"] == "oklch(99.2% 0 0)"
    final_bit_lines = [
        o
        for o in out["ops"][out["views"][-2]["opCount"] :]
        if o["op"] == "lineTo" and o["stroke"] == "oklch(50.8% 0.118 165.612)"
    ]
    assert final_bit_lines and final_bit_lines[-1]["args"][1] == 34  # level "1" at yTop, not "0"


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("bad_url", "ticks"),
        ("refused_trace", "a B-Wave session, view record, or Job of this worktree"),
        ("unbuilt_store", "has no built waveform store"),
        ("unknown_signal", "unknown signal"),
        ("non_json_500", "HTTP 500"),
        ("network_error", "did not answer"),
    ],
)
def test_page_shows_error_message_without_a_blank_canvas(
    world, tmp_path, monkeypatch, kind, expected
):
    trace = wf._named(world.wt)
    info_ok = {
        "status": 200,
        "body": {"time_unit": "1ns", "end_tick": 10, "rows": [{"name": "tb.clk", "width": 1}]},
    }
    with wf._client(world) as client:
        assets = _waveform_assets(client)
        url = f"/waveform?worktree={world.wt}&trace={trace}&row=tb.clk%25b&ticks=0:10"
        routes: dict[str, list[dict[str, Any]]] = {}
        if kind == "bad_url":
            url = url.replace("0:10", "5:5")
        elif kind == "refused_trace":
            resp = wf._info(client, world.wt, world.wt / "nope.fst")
            routes = {
                "/api/waveform/info": [{"status": resp.status_code, "body": resp.json()}],
                "/api/waveform/window": [{"status": resp.status_code, "body": resp.json()}],
            }
        elif kind == "unbuilt_store":
            resp = wf._info(client, world.wt, wf._named(world.wt, "sim/missing.fst", write=False))
            routes = {
                "/api/waveform/info": [{"status": resp.status_code, "body": resp.json()}],
                "/api/waveform/window": [{"status": resp.status_code, "body": resp.json()}],
            }
        elif kind == "unknown_signal":
            fake = fake_native_binary(tmp_path / "engine", monkeypatch)
            fake.answer("window", returncode=2, stderr="ERROR: unknown signal tb.nope\n")
            resp = wf._window(client, world.wt, trace, rows=["tb.nope%b"])
            routes = {
                "/api/waveform/info": [info_ok],
                "/api/waveform/window": [{"status": resp.status_code, "body": resp.json()}],
            }
        elif kind == "non_json_500":
            routes = {
                "/api/waveform/info": [info_ok],
                "/api/waveform/window": [{"status": 500, "text": "boom"}],
            }
        else:
            routes = {
                "/api/waveform/info": [{"reject": "ECONNREFUSED"}],
                "/api/waveform/window": [{"reject": "ECONNREFUSED"}],
            }
        out = _run_probe(
            assets, {"mode": "page", "url": url, "width": 400, "routes": routes}, tmp_path / kind
        )
    assert out["errorHidden"] is False
    assert out["viewHidden"] is True
    assert expected in out["error"]
    assert not any("/api/waveform/scope" in f["url"] for f in out["fetches"])


def _sample_rich_selection() -> dict[str, object]:
    return {
        "worktree": "/w",
        "trace": "/w/t.fst",
        "rows": [{"name": "tb.clk", "radix": "b", "color": "green"}],
        "groups": [
            {
                "name": "Data",
                "rows": [
                    {"name": "tb.bus", "radix": "h", "color": "blue"},
                    {"name": "tb.temp", "radix": "d", "color": "red"},
                ],
            }
        ],
        "start": "0",
        "end": "100",
        "markers": [
            {"name": "boot", "tick": "20"},
            {"name": "sync", "tick": "20"},
            {"name": "late", "tick": "150"},
        ],
        "bracket": {"start": "40", "end": "120"},
        "cursor": "50",
    }


def _assert_rich_theme_renders(renders: dict[str, list[dict[str, object]]]) -> None:
    light_texts = [o["args"][0] for o in renders["light"] if o["op"] == "fillText"]
    assert "boot, sync" in light_texts
    light_strokes = {o["stroke"] for o in renders["light"]}
    dark_strokes = {o["stroke"] for o in renders["dark"]}
    assert {"oklch(49% 0.15 148)", "oklch(50% 0.19 255)", "oklch(54% 0.21 25)"} <= light_strokes
    assert {"oklch(75% 0.18 148)", "oklch(73% 0.17 250)", "oklch(72% 0.19 25)"} <= dark_strokes
    assert {"oklch(63.7% 0.237 25.331)", "oklch(58% 0.16 70)"} <= light_strokes
    assert "oklch(58% 0.20 55)" in light_strokes and "oklch(80% 0.18 75)" in dark_strokes
    assert "oklch(55% 0.16 255 / 0.11)" in {o["fill"] for o in renders["light"]}
    assert "oklch(70% 0.16 250 / 0.16)" in {o["fill"] for o in renders["dark"]}
    for theme, green, blue in (
        ("light", "oklch(49% 0.15 148)", "oklch(50% 0.19 255)"),
        ("dark", "oklch(75% 0.18 148)", "oklch(73% 0.17 250)"),
    ):
        assert _hatches(renders[theme]) == [
            _hatch(green, 350, 54, 50, 20),
            _hatch(blue, 400, 110, 50, 20),
        ]


def test_drawing_data_covers_groups_colors_markers_bracket_and_cursor(world, tmp_path):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    sel = _sample_rich_selection()
    out = _run_probe(
        assets,
        {
            "mode": "drawing",
            "info": {"time_unit": "10ps", "end_tick": 200, "rows": []},
            "windowJson": _rich_window_json(),
            "width": 500,
            "selection": sel,
            "renderThemes": ["light", "dark"],
        },
        tmp_path / "full",
    )
    d = out["drawing"]
    assert d.get("notices") == [] and d.get("markerHeight") == 20 and d.get("headerHeight") == 48
    assert d.get("groups") == [{"name": "Data", "y": 80, "height": 24, "rowCount": 2}]
    assert [(r["name"], r["y"], r["color"], r["group"]) for r in d["rows"]] == [
        ("tb.clk", 48, "green", None),
        ("tb.bus", 104, "blue", "Data"),
        ("tb.temp", 136, "red", "Data"),
    ]
    assert d["height"] == 168
    assert [(m["name"], m["tick"], m["x"]) for m in d["markers"]] == [
        ("boot", "20", 100),
        ("sync", "20", 100),
    ]
    assert d["markerTimes"] == [
        {"name": "boot", "text": "boot -0.30 ns", "title": "-30 ticks (-300ps)"},
        {"name": "sync", "text": "sync -0.30 ns", "title": "-30 ticks (-300ps)"},
        {"name": "late", "text": "late +1.00 ns", "title": "+100 ticks (+1000ps)"},
    ]
    (flag,) = d["flags"]
    first, second = flag["parts"]
    assert (flag["tick"], flag["label"], flag["x"]) == ("20", "boot, sync", 100)
    assert [first["index"], first["name"], second["index"], second["name"]] == [
        0,
        "boot",
        1,
        "sync",
    ]
    assert (first["x0"], first["x1"], second["x1"]) == (flag["x0"], second["x0"], flag["x1"])
    assert flag["x0"] < 100 < flag["x1"] and flag["x1"] - flag["x0"] == 74
    assert d["bracket"] == {
        "start": "40",
        "end": "120",
        "visible": True,
        "x0": 200,
        "x1": 500,
        "leftEdge": True,
        "rightEdge": False,
    }
    assert d.get("range") == "0.00 ns \u2013 1.00 ns"
    assert d["cursor"] == {
        "tick": "50",
        "label": "0.50 ns",
        "exact": "500ps",
        "visible": True,
        "x": 250,
        "needsExact": False,
    }
    assert [(r["cursorValue"], r["cursorState"]) for r in d["rows"]] == [
        ("x", "x"),
        ("z0", "z"),
        ("2.25", "known"),
    ]
    _assert_rich_theme_renders(out["renders"])
    _assert_off_window_and_u64_cursor(assets, sel, tmp_path)
    _assert_thinned_cursor_page(assets, tmp_path)


def _assert_off_window_and_u64_cursor(
    assets: tuple[str, str], sel: dict[str, object], tmp_path: Path
) -> None:
    off = _run_probe(
        assets,
        {
            "mode": "drawing",
            "info": {"time_unit": "1ns", "end_tick": 200, "rows": []},
            "windowJson": _rich_window_json(),
            "width": 500,
            "selection": {
                **sel,
                "markers": [],
                "bracket": {"start": "120", "end": "160"},
                "cursor": "150",
            },
        },
        tmp_path / "off",
    )["drawing"]
    assert off["notices"] == [] and off["headerHeight"] == 28
    assert off["bracket"]["visible"] is False and off["cursor"]["visible"] is False
    assert all(r["cursorValue"] is None for r in off["rows"])
    u64_win = (
        '{"start":9007199254740993,"end":9007199254741000,"columns":10,"rows":['
        '{"name":"tb.clk","width":1,"initial":{"bits":"1","value":"1"},"changes":[]}]}'
    )
    u64_d = _run_probe(
        assets,
        {
            "mode": "drawing",
            "info": {"time_unit": "1ns", "end_tick": "18446744073709551615", "rows": []},
            "windowJson": u64_win,
            "width": 400,
            "selection": {
                "worktree": "/w",
                "trace": "/w/t.fst",
                "rows": [{"name": "tb.clk", "radix": "b", "color": None}],
                "groups": [],
                "start": "9007199254740993",
                "end": "9007199254741000",
                "markers": [],
                "bracket": None,
                "cursor": "9007199254740993",
            },
        },
        tmp_path / "u64_cursor",
    )["drawing"]
    assert u64_d["cursor"]["label"] == "9007199254740993 ns"
    assert u64_d["cursor"]["exact"] == "9007199254740993ns"
    assert u64_d["rows"][0]["cursorValue"] == "1" and u64_d["cursor"]["needsExact"] is False


def _thinned_fixtures() -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    thinned = {
        "start": 0,
        "end": 100,
        "columns": 4,
        "rows": [
            {
                "name": "tb.clk",
                "width": 1,
                "initial": {"bits": "0", "value": "0"},
                "changes": [{"tick": 25, "count": 2, "bits": "0", "value": "0"}],
            }
        ],
    }
    exact = {
        "start": 5,
        "end": 6,
        "columns": 1,
        "rows": [
            {"name": "tb.clk", "width": 1, "initial": {"bits": "1", "value": "1"}, "changes": []}
        ],
    }
    info = {"time_unit": "1ns", "end_tick": 100, "rows": [{"name": "tb.clk", "width": 1}]}
    return info, thinned, exact


def _assert_thinned_cursor_page(assets: tuple[str, str], tmp_path: Path) -> None:
    info_100, thinned_win, exact_win = _thinned_fixtures()
    page_thin = _run_probe(
        assets,
        {
            "mode": "page",
            "url": "/waveform?worktree=/w&trace=/w/t.fst&group=G&row=tb.clk%25b%40red&ticks=0:100&cursor=5",
            "width": 400,
            "routes": {
                "/api/waveform/info": [{"status": 200, "body": info_100}],
                "/api/waveform/window": [
                    {"status": 200, "body": thinned_win},
                    {"status": 200, "body": exact_win},
                    {"status": 200, "body": thinned_win},
                ],
            },
            "steps": [
                {"resize": 500},
                {"pointer": {"type": "down", "x": 25, "y": 60}},
                {"pointer": {"type": "move", "x": 125, "y": 60}},
            ],
        },
        tmp_path / "thinned",
    )
    win_qs = [
        parse_qs(urlsplit(f["url"]).query)
        for f in page_thin["fetches"]
        if urlsplit(f["url"]).path == "/api/waveform/window"
    ]
    assert [(q["ticks"][0], q["columns"][0]) for q in win_qs] == [
        ("0:100", "400"),
        ("5:6", "1"),
        ("0:100", "500"),
    ]
    assert win_qs[1]["view"][0] == f"{win_qs[0]['view'][0]}-cursor"
    assert page_thin["labels"][0]["className"] == "wave-group"
    assert page_thin["labels"][1]["color"] == "red"
    assert page_thin["labels"][1]["parts"] == [
        {"className": "wave-name", "text": "tb.clk", "state": None}
    ]
    assert page_thin["values"][1]["text"] == "0"  # at tick 25, not 5
    assert page_thin["views"][1]["values"] == [
        {"text": "", "title": "", "state": ""},
        {"text": "1", "title": "1", "state": "known"},
    ]
    page_exact = _run_probe(
        assets,
        {
            "mode": "page",
            "url": "/waveform?worktree=/w&trace=/w/t.fst&row=tb.clk%25b&ticks=0:100&cursor=25",
            "width": 400,
            "routes": {
                "/api/waveform/info": [{"status": 200, "body": info_100}],
                "/api/waveform/window": [{"status": 200, "body": thinned_win}],
            },
        },
        tmp_path / "unthinned",
    )
    assert len([f for f in page_exact["fetches"] if "/window" in f["url"]]) == 1
    assert page_exact["labels"][0]["parts"] == [
        {"className": "wave-name", "text": "tb.clk", "state": None}
    ]
    assert page_exact["values"] == [{"text": "0", "title": "0", "state": "known"}]


def test_page_annotations_at_window_endpoints_stay_inside_canvas(world, tmp_path):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    sel = {
        "worktree": "/w",
        "trace": "/w/t.fst",
        "rows": [{"name": "tb.clk", "radix": "b", "color": None}],
        "groups": [],
        "start": "0",
        "end": "100",
        "markers": [{"name": "a", "tick": "0"}, {"name": "b", "tick": "100"}],
        "bracket": {"start": "0", "end": "100"},
        "cursor": "100",
    }
    out = _run_probe(
        assets,
        {
            "mode": "drawing",
            "info": {"time_unit": "1ns", "end_tick": 100, "rows": []},
            "windowJson": (
                '{"start":0,"end":100,"columns":10,"rows":['
                '{"name":"tb.clk","width":1,"initial":{"bits":"1","value":"1"},"changes":[]}]}'
            ),
            "width": 500,
            "selection": sel,
            "renderThemes": ["light"],
        },
        tmp_path,
    )
    ops = out["renders"]["light"]
    bracket_xs = [
        o["args"][0]
        for o in ops
        if o["op"] == "moveTo" and o["stroke"] == "oklch(52% 0.18 255 / 0.65)"
    ]
    marker_xs = [
        o["args"][0] for o in ops if o["op"] == "moveTo" and o["stroke"] == "oklch(53% 0.19 305)"
    ]
    cursor_xs = [
        o["args"][0]
        for o in ops
        if o["op"] in ("moveTo", "lineTo")
        and (o["stroke"] == "oklch(58% 0.20 55)" or o["fill"] == "oklch(58% 0.20 55)")
    ]
    assert bracket_xs == [0.5, 499.5]
    assert marker_xs == [0.5, 499.5]
    assert all(0 <= x <= 500 for x in cursor_xs)
    assert 499.5 in cursor_xs


def test_page_exact_cursor_handles_overlap_409_and_error_notice(world, tmp_path):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    info_100, thinned_win, exact_win = _thinned_fixtures()
    url = "/waveform?worktree=/w&trace=/w/t.fst&row=tb.clk%25b&ticks=0:100&cursor=5"
    # Resize starts a new fetchWindow before info arrives; cursor fetch waits until window settles,
    # and a 409 on the cursor fetch retries cleanly.
    overlap = _run_probe(
        assets,
        {
            "mode": "page",
            "url": url,
            "width": 400,
            "routes": {
                "/api/waveform/info": [{"status": 200, "body": info_100, "held": True}],
                "/api/waveform/window": [
                    {"status": 200, "body": thinned_win},
                    {"status": 200, "body": thinned_win, "held": True},
                    {"status": 409, "body": {"error": "Superseded"}},
                    {"status": 200, "body": exact_win},
                ],
            },
            "steps": [
                {"resize": 500},
                {"release": "/api/waveform/info"},
                {"release": "/api/waveform/window"},
            ],
        },
        tmp_path / "overlap",
    )
    assert overlap["errorHidden"] is True and overlap["viewState"] == "ready"
    assert overlap["labels"][0]["parts"] == [
        {"className": "wave-name", "text": "tb.clk", "state": None}
    ]
    assert overlap["values"] == [{"text": "1", "title": "1", "state": "known"}]
    # Non-409 cursor fetch error shows a non-fatal notice without hiding the view.
    err_page = _run_probe(
        assets,
        {
            "mode": "page",
            "url": url,
            "width": 400,
            "routes": {
                "/api/waveform/info": [{"status": 200, "body": info_100}],
                "/api/waveform/window": [
                    {"status": 200, "body": thinned_win},
                    {"status": 500, "body": {"error": "engine failed"}},
                ],
            },
        },
        tmp_path / "cursor_err",
    )
    assert err_page["errorHidden"] is True and err_page["viewState"] == "ready"
    assert err_page["noticeHidden"] is False
    assert "could not read exact values" in "\n".join(err_page["notices"])


def test_page_u64_max_exact_cursor(world, tmp_path):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    u64_max = "18446744073709551615"
    u64_prev = "18446744073709551614"
    thinned = (
        '{"start":18446744073709551515,"end":18446744073709551615,"columns":2,"rows":['
        '{"name":"tb.clk","width":1,"initial":{"bits":"0","value":"0"},'
        '"changes":[{"tick":18446744073709551615,"count":2,"bits":"1","value":"1"}]}]}'
    )
    exact = json.dumps(
        {
            "start": int(u64_prev),
            "end": int(u64_max),
            "columns": 1,
            "rows": [
                {
                    "name": "tb.clk",
                    "width": 1,
                    "initial": {"bits": "0", "value": "0"},
                    "changes": [{"tick": int(u64_max), "count": 1, "bits": "1", "value": "1"}],
                }
            ],
        }
    )
    out = _run_probe(
        assets,
        {
            "mode": "drawing",
            "info": {"time_unit": "1ns", "end_tick": u64_max, "rows": []},
            "windowJson": thinned,
            "cursorWindowJson": exact,
            "width": 400,
            "selection": {
                "worktree": "/w",
                "trace": "/w/t.fst",
                "rows": [{"name": "tb.clk", "radix": "b", "color": None}],
                "groups": [],
                "start": "18446744073709551515",
                "end": u64_max,
                "markers": [],
                "bracket": None,
                "cursor": u64_max,
            },
        },
        tmp_path / "u64_max",
    )
    assert out["drawing"]["rows"][0]["cursorValue"] == "1"


@pytest.mark.parametrize(
    ("extra", "expected_fragments", "expected_win_row"),
    [
        ("&row=tb.bad%25h%40purple", ["unknown color", "purple"], "tb.bad%h"),
        ("&row=tb.bad%25q", ["unsupported radix", "q"], "tb.bad%h"),
        ("&marker=past:500", ['Marker "past"', "500", "outside the trace"], None),
        ("&marker=neg:-5", ['Marker "neg"', "-5", "outside the trace"], None),
        ("&cursor=500", ["Cursor", "500", "outside the trace"], None),
        ("&cursor=-5", ["Cursor", "-5", "outside the trace"], None),
        (
            "&row=tb.bad%25q%40purple&marker=neg:-5&marker=past:500&cursor=500",
            ["unsupported radix", "unknown color", 'Marker "neg"', 'Marker "past"', "Cursor"],
            "tb.bad%h",
        ),
    ],
)
def test_page_shows_notice_for_invalid_value_while_the_rest_draws(
    world, tmp_path, extra, expected_fragments, expected_win_row
):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    url = f"/waveform?worktree=/w&trace=/w/t.fst&row=tb.clk%25b&ticks=0:100{extra}"
    rows = [{"name": "tb.clk", "width": 1}]
    win_rows = [
        {"name": "tb.clk", "width": 1, "initial": {"bits": "1", "value": "1"}, "changes": []}
    ]
    if expected_win_row is not None:
        rows.append({"name": "tb.bad", "width": 8})
        win_rows.append(
            {
                "name": "tb.bad",
                "width": 8,
                "initial": {"bits": "00001010", "value": "0A"},
                "changes": [],
            }
        )
    out = _run_probe(
        assets,
        {
            "mode": "page",
            "url": url,
            "width": 400,
            "routes": {
                "/api/waveform/info": [
                    {"status": 200, "body": {"time_unit": "1ns", "end_tick": 100, "rows": rows}}
                ],
                "/api/waveform/window": [
                    {
                        "status": 200,
                        "body": {"start": 0, "end": 100, "columns": 400, "rows": win_rows},
                    }
                ],
            },
        },
        tmp_path,
    )
    assert out["errorHidden"] is True
    assert out["viewHidden"] is False and out["viewState"] == "ready"
    assert out["noticeHidden"] is False and out["opCount"] > 0
    combined = "\n".join(out["notices"])
    for fragment in expected_fragments:
        assert fragment in combined, (fragment, out["notices"])
    if expected_win_row is not None:
        win_fetch = next(f for f in out["fetches"] if "/api/waveform/window" in f["url"])
        assert expected_win_row in parse_qs(urlsplit(win_fetch["url"]).query)["row"]


def _win_range(start: int, end: int, cols: int = 400, val: str = "1") -> dict[str, Any]:
    return {
        "start": start,
        "end": end,
        "columns": cols,
        "rows": [
            {"name": "tb.clk", "width": 1, "initial": {"bits": val, "value": val}, "changes": []}
        ],
    }


def _ok(body: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"status": 200, "body": body, **extra}


def _big(val: int | str) -> dict[str, str]:
    return {"$big": str(val)}


@pytest.mark.parametrize(("inner_height", "top"), [(800, "56px"), (50, "32px")])
def test_hovering_a_dense_stretch_shows_its_change_count_and_drag_still_pans(
    world, tmp_path, inner_height, top
):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    info = {"time_unit": "1ns", "end_tick": 1000, "rows": [{"name": "tb.clk", "width": 1}]}
    dense = _win_range(0, 100, cols=4, val="0")
    dense["rows"][0]["changes"] = [{"tick": 25, "count": 7, "bits": "1", "value": "1"}]
    over_dense, over_steady = {"x": 50, "y": 44}, {"x": 250, "y": 44}
    steps: list[dict[str, Any]] = [
        {"hover": over_dense},
        {"hover": over_steady},
        {"hover": over_dense},
        {"leave": True},
        {"hover": over_dense},
        {"drag": {"fromX": 50, "toX": -50}},
    ]
    out = _run_probe(
        assets,
        {
            "mode": "page",
            "url": "/waveform?worktree=/w&trace=/w/t.fst&row=tb.clk%25b&ticks=0:100",
            "width": 400,
            "innerHeight": inner_height,
            "steps": steps,
            "routes": {
                "/api/waveform/info": [_ok(info)],
                "/api/waveform/window": [_ok(dense), _ok(_win_range(25, 125))],
            },
        },
        tmp_path / "hover",
    )
    tips = [view["tip"] for view in out["views"][1:]]
    shown = {"hidden": False, "text": "7 changes here; zoom in to see them", "top": top}
    assert [tips[0], tips[2], tips[4]] == [shown, shown, shown]
    assert [tips[1]["hidden"], tips[3]["hidden"], tips[5]["hidden"]] == [True, True, True]
    windows = [
        parse_qs(urlsplit(f["url"]).query)["ticks"][0]
        for f in out["fetches"]
        if urlsplit(f["url"]).path == "/api/waveform/window"
    ]
    assert windows == ["0:100", "25:125"]


def _window_ticks(out: dict[str, Any]) -> list[str]:
    return [
        parse_qs(urlsplit(f["url"]).query)["ticks"][0]
        for f in out["fetches"]
        if urlsplit(f["url"]).path == "/api/waveform/window"
    ]


def test_ruler_drag_and_shift_drag_zoom_to_the_interval_and_escape_cancels(world, tmp_path):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    info = {"time_unit": "1ns", "end_tick": 1000, "rows": [{"name": "tb.clk", "width": 1}]}
    win, pt = "/api/waveform/window", "/api/waveform/point"

    def pointer(kind: str, x: int, y: int | None = None) -> dict[str, Any]:
        return {"pointer": {"type": kind, "x": x, "y": y}}

    steps: list[dict[str, Any]] = [
        pointer("down", 100, 10),  # 1
        pointer("move", 150),  # 2
        pointer("up", 150),  # 3
        {"drag": {"fromX": 0, "toX": 200, "y": 44, "shiftKey": True}},  # 4
        {"drag": {"fromX": 200, "toX": 0, "y": 44}},  # 5
        pointer("down", 100, 10),  # 6
        pointer("move", 300),  # 7
        {"key": "Escape"},  # 8
        pointer("up", 300),  # 9
        pointer("down", 96, 10),  # 10
        pointer("move", 100),  # 11
        pointer("up", 100),  # 12
        {"clickCanvas": {"x": 50, "y": 44, "shiftKey": True}},  # 13
        {
            "clickCanvas": {"x": 200, "y": 30}
        },  # 14: the Shift-click above placed a Marker, so the ruler is lower
        {"holdNext": win},  # 15
        {"key": "0"},  # 16: optimistic fit shows 0:1000 immediately while the fetch is held
        pointer("down", 40, 30),  # 17: drag 100..200 ns on the live projected 0:1000 ruler
        pointer("move", 80),  # 18
        {"release": win},  # 19: the fit answer lands mid-drag; band stays locked in ticks
        pointer("up", 80),  # 20
    ]
    out = _run_probe(
        assets,
        {
            "mode": "page",
            "url": "/waveform?worktree=/w&trace=/w/t.fst&row=tb.clk%25b&ticks=0:400",
            "width": 400,
            "steps": steps,
            "routes": {
                "/api/waveform/info": [_ok(info)],
                win: [_ok(_win_range(0, 1), echoTicks=True)],
                pt: [_ok(_picker_point([("tb.clk", 1, "1")], tick=119))],
            },
        },
        tmp_path / "zoom",
    )
    views = out["views"]

    def band(i: int) -> tuple[dict[str, Any], str]:
        return views[i]["zoomBand"], (views[i]["zoomReadout"] or {}).get("text", "")

    # AC3: the band and readout follow the drag, in the ruler's unit.
    assert band(2) == (
        {"hidden": False, "left": "100px", "width": "50px"},
        "100 ns \u2013 150 ns (length 50 ns)",
    )
    assert views[2]["fetchCount"] == views[1]["fetchCount"] and views[2]["dragging"] == "zoom"
    assert views[3]["zoomBand"]["hidden"] and views[3]["zoomReadout"]["hidden"]  # AC1
    assert views[3]["range"].startswith("100 ns")
    assert views[4]["range"].startswith("100 ns") and views[4]["range"].endswith("125 ns")  # AC2
    assert views[5]["range"].startswith("112 ns")  # AC5: a plain drag pans
    # AC4: Escape hides the band and the release then changes nothing.
    assert views[7]["zoomBand"]["hidden"] is False and views[8]["zoomBand"]["hidden"] is True
    assert (
        views[9]["fetchCount"] == views[8]["fetchCount"] and views[9]["range"] == views[5]["range"]
    )
    # A sub-tick interval still zooms to one tick.
    assert views[11]["zoomReadout"]["text"] == "118 ns \u2013 119 ns (length 1 ns)"
    # AC5: Shift-click changes neither the window nor the cursor (it places a Marker); a ruler click places the cursor.
    assert views[13]["fetchCount"] == views[12]["fetchCount"] and views[13]["cursorText"] == ""
    ticks = [f["url"] for f in out["fetches"] if urlsplit(f["url"]).path == pt]
    assert [parse_qs(urlsplit(u).query)["tick"] for u in ticks] == [["119"]]
    # Optimistic fit projects 0:1000 immediately, and the selection stays held in ticks when the answer lands.
    assert band(18) == (
        {"hidden": False, "left": "40px", "width": "40px"},
        "0.100 \u00b5s \u2013 0.200 \u00b5s (length 0.100 \u00b5s)",
    )
    assert views[19]["zoomBand"] == {"hidden": False, "left": "40px", "width": "40px"}
    assert (
        views[19]["zoomReadout"]["text"]
        == "0.100 \u00b5s \u2013 0.200 \u00b5s (length 0.100 \u00b5s)"
    )
    assert _window_ticks(out) == [
        "0:400",
        "100:150",
        "100:125",
        "112:137",
        "118:119",
        "0:1000",
        "100:200",
    ]
    assert out["dragging"] == ""


def test_zoom_pan_and_fit_update_window_within_trace_bounds_without_changing_url(world, tmp_path):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    big_end, mid = str((1 << 64) - 1), str(1 << 63)
    calls = [
        {"fn": "zoomWindow", "args": [_big(100), _big(200), _big(1000), 0.25, 0.5]},
        {"fn": "panWindow", "args": [_big(10), _big(60), _big(200), _big(-50)]},
        {"fn": "panWindow", "args": [_big(150), _big(200), _big(200), _big(80)]},
        {"fn": "fitWindow", "args": [_big(0)]},
        {"fn": "fitWindow", "args": [_big(big_end)]},
        {"fn": "xToTick", "args": [200, _big(mid), _big(big_end), 400]},
        {"fn": "intervalWindow", "args": [_big(150), _big(100), _big(1000)]},
        {"fn": "intervalWindow", "args": [_big(1000), _big(1000), _big(1000)]},
        {"fn": "intervalWindow", "args": [_big(900), _big(1200), _big(1000)]},
    ]
    nav = _run_probe(assets, {"mode": "nav", "calls": calls}, tmp_path / "nav")["results"]
    assert all(r["ok"] for r in nav), nav
    assert [r["value"] for r in nav[:5]] == [
        {"start": "112", "end": "162"},
        {"start": "0", "end": "50"},
        {"start": "150", "end": "200"},
        {"start": "0", "end": "1"},
        {"start": "0", "end": big_end},
    ]
    assert int(nav[5]["value"]) == (1 << 63) + ((1 << 63) // 2)
    assert [r["value"] for r in nav[6:]] == [
        {"start": "100", "end": "150"},  # dragged right to left
        {"start": "999", "end": "1000"},  # sub-tick at the trace end
        {"start": "900", "end": "1000"},  # clamped to the trace
    ]

    url = "/waveform?worktree=/w&trace=/w/t.fst&row=tb.clk%25b&ticks=200:400"
    info = {"time_unit": "1ns", "end_tick": 1000, "rows": [{"name": "tb.clk", "width": 1}]}
    expected = [
        (200, 400),
        (225, 325),
        (250, 300),
        (225, 325),
        (275, 375),
        (225, 325),
        (205, 305),
        (0, 100),
        (900, 1000),
        (0, 1000),
        # The keys no other step sends: aliases, Shift-pan, and every fit key.
        (250, 750),
        (350, 850),
        (100, 600),
        (0, 1000),
        (250, 750),
        (0, 1000),
        (250, 750),
        (0, 1000),
        (250, 750),
        (0, 1000),
    ]
    steps = [
        {"wheel": {"x": 100, "deltaY": 0}},
        {"wheel": {"x": 100, "deltaY": -100}},
        {"clickButton": "wave-zoom-in"},
        {"clickButton": "wave-zoom-out"},
        {"drag": {"fromX": 200, "toX": 0, "releaseOutside": True, "afterMoveX": 300}},
        {"drag": {"fromX": 100, "toX": 300, "loseCapture": True, "afterMoveX": 0}},
        {"key": "ArrowLeft"},
        {"key": "Home"},
        {"key": "End"},
        {"clickButton": "wave-fit"},
        {"key": "="},
        {"key": "ArrowRight"},
        {"key": "ArrowLeft", "shiftKey": True},
        {"key": "_"},
        {"key": "="},
        {"key": "F"},
        {"key": "+"},
        {"key": "0"},
        {"key": "="},
        {"key": "f"},
    ]
    out = _run_probe(
        assets,
        {
            "mode": "page",
            "url": url,
            "width": 400,
            "steps": steps,
            "routes": {
                "/api/waveform/info": [_ok(info)],
                "/api/waveform/window": [_ok(_win_range(s, e)) for s, e in expected],
            },
        },
        tmp_path / "page",
    )
    win_qs = [
        parse_qs(urlsplit(f["url"]).query)
        for f in out["fetches"]
        if urlsplit(f["url"]).path == "/api/waveform/window"
    ]
    assert [q["ticks"][0] for q in win_qs] == [f"{s}:{e}" for s, e in expected]
    assert all(q["columns"] == ["400"] for q in win_qs)
    assert (
        out["url"] == url
        and out["range"] == "0.000 \u00b5s \u2013 1.000 \u00b5s"
        and out["dragging"] == ""
    )
    # The scroll bar's thumb follows every way of moving the window; at both ends it touches the track's end.
    thumbs = [v["scroll"] and v["scroll"]["thumb"] for v in out["views"]]
    assert [thumbs[i] for i in (0, 2, 3, 8, 9, 10)] == [
        ["80px", "80px"], ["90px", "40px"], ["98.947265625px", "24px"], ["0px", "40px"],
        ["360px", "40px"], ["0px", "400px"],
    ]  # fmt: skip


def test_scroll_bar_drag_and_click_pan_within_the_trace_and_leave_cursor_and_markers(
    world, tmp_path
):
    steps: list[dict[str, Any]] = [
        {"scroll": [20, 22]},  # 1: under the drag threshold
        {"scroll": [20, 60], "up": False},  # 2: on the Cursor's tick, over the thumb
        {"scroll": [None, 900], "up": False},  # 3: past the end, still held
        {"scroll": [None, -900]},  # 4
        {"scroll": [200]},  # 5: on the Marker's tick, over the track
        {"scroll": [398]},  # 6
        *[{"key": "+"}] * 7,  # 7-13: down to one tick
        {"key": "End"},  # 14
        {"key": "Home"},  # 15
        {"failNext": "/api/waveform/window"},
        {"clickRow": {"index": 0}},  # 17
        {"scroll": [200]},  # 18: the failed pan puts the thumb back
    ]
    scenario = _marker_scenario(world, "&cursor=50&marker=M1:500&marker=late:2000", steps)
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
        # A link's window may reach past the trace: the thumb fills the track and has nowhere to go.
        long = _marker_scenario(world, "", [{"scroll": [200, 100]}])
        long["url"] = long["url"].replace("ticks=0:100", "ticks=0:2000")
        filled = _run_probe(_waveform_assets(client), long, tmp_path / "long")
    assert filled["scroll"] and filled["scroll"]["thumb"] == ["0px", "400px"]
    assert _window_ticks(filled) == ["0:2000"]
    views = out["views"]
    assert _window_ticks(out)[:6] == [
        "0:100", "100:200", "900:1000", "0:100", "450:550", "900:1000",
    ]  # fmt: skip
    assert [views[i]["scroll"]["thumb"] for i in (2, 14, 15, 18)] == [
        ["40px", "40px"], ["376px", "24px"], ["0px", "24px"], ["0px", "24px"],
    ]  # fmt: skip
    # Ticks show off-window times, skip the Marker past the trace, and a press on one moves neither.
    assert all(v["scroll"]["ticks"] == ["marker 199px", "cursor 19px"] for v in views)
    assert all(v["markerTimes"] == views[0]["markerTimes"] for v in views)
    assert _count(out, "/api/waveform/point") == 0
    assert _picked(out) == "1"  # a pan from the bar keeps the picked row, like a canvas drag


def test_navigation_waits_for_the_window_in_flight_and_drops_stale_points(world, tmp_path):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    info = {"time_unit": "1ns", "end_tick": 1000, "rows": [{"name": "tb.clk", "width": 1}]}
    pt_stale = {
        "tick": 100,
        "rows": [{"name": "tb.clk", "width": 1, "bits": "0", "value": "STALE"}],
    }
    pt_fresh = {
        "tick": 300,
        "rows": [{"name": "tb.clk", "width": 1, "bits": "1", "value": "FRESH"}],
    }
    hold = {"held": True, "ignoreAbort": True}
    out = _run_probe(
        assets,
        {
            "mode": "page",
            "width": 400,
            "url": "/waveform?worktree=/w&trace=/w/t.fst&row=tb.clk%25b&ticks=0:400",
            "routes": {
                "/api/waveform/info": [_ok(info)],
                "/api/waveform/window": [
                    _ok(_win_range(0, 400, val="0")),
                    _ok(_win_range(100, 300, val="0"), **hold),
                    _ok(_win_range(150, 250, val="1")),
                    {"status": 429, "body": {"error": "too many waveform engine queries"}},
                ],
                "/api/waveform/point": [
                    _ok(pt_stale, **hold),
                    {"status": 500, "body": {"error": "stale boom"}, **hold},
                    _ok(pt_fresh),
                    {"status": 429, "body": {"error": "point busy"}},
                    _ok(pt_fresh),
                ],
            },
            "steps": [
                {"clickButton": "wave-zoom-in"},
                {"clickButton": "wave-zoom-in"},
                {"release": "/api/waveform/window"},
                {"clickButton": "wave-fit"},
                {"clickCanvas": {"x": 100}},
                {"clickCanvas": {"x": 200}},
                {"clickCanvas": {"x": 300}},
                {"release": "/api/waveform/point"},
                {"release": "/api/waveform/point"},
                {"clickCanvas": {"x": 300}},
                {"clickCanvas": {"x": 300}},
            ],
        },
        tmp_path / "cancel",
    )
    win_f = [f for f in out["fetches"] if urlsplit(f["url"]).path == "/api/waveform/window"]
    pt_f = [f for f in out["fetches"] if urlsplit(f["url"]).path == "/api/waveform/point"]
    assert len(win_f) == 4 and len(pt_f) == 5
    assert not any(f["aborted"] for f in win_f)
    assert [out["views"][i]["range"] for i in (3, 4)] == ["150 ns \u2013 250 ns"] * 2
    assert out["views"][4]["errorHidden"] is False and out["views"][4]["viewHidden"] is False
    assert pt_f[0]["aborted"] is True and pt_f[1]["aborted"] is True
    assert out["views"][9]["values"][0]["text"] == "FRESH" and out["views"][9]["errorHidden"]
    assert out["views"][10]["values"][0]["text"] == "—" and not out["views"][10]["errorHidden"]
    assert not out["views"][10]["viewHidden"] and out["values"][0]["text"] == "FRESH"
    assert out["errorHidden"] is True


def test_click_places_cursor_and_displays_exact_point_values(world, tmp_path, monkeypatch):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    rows = [
        {
            "name": "tb.data[7:0]",
            "width": 8,
            "initial": {"bits": "00001010", "value": v},
            "changes": [],
        }
        for v in ("0A", "10")
    ]
    point_window = {"start": 25, "end": 26, "columns": 1, "rows": rows}
    fake.answer("window", "--time=25t:26t", stdout=json.dumps(point_window))
    trace = wf._named(world.wt)
    url = (
        f"/waveform?worktree={world.wt}&trace={trace}"
        "&row=tb.data%5B7%3A0%5D%25h&row=tb.data%5B7%3A0%5D%25d&ticks=0:100"
    )
    info = {
        "time_unit": "10ps",
        "end_tick": 100,
        "rows": [{"name": "tb.data[7:0]", "width": 8}] * 2,
    }
    with wf._client(world) as client:
        assets = _waveform_assets(client)
        pt_resp = wf._point(
            client, world.wt, trace, rows=["tb.data[7:0]%h", "tb.data[7:0]%d"], tick=25
        )
        assert pt_resp.status_code == 200, pt_resp.text
        out = _run_probe(
            assets,
            {
                "mode": "page",
                "url": url,
                "width": 400,
                "shrinkPlotOnValues": 320,
                "steps": [{"clickCanvas": {"x": 100}}, {"release": "/api/waveform/point"}],
                "routes": {
                    "/api/waveform/info": [_ok(info)],
                    "/api/waveform/window": [
                        _ok(
                            {**point_window, "start": 0, "end": 100, "columns": 400},
                            echoTicks=True,
                        )
                    ],
                    "/api/waveform/point": [{**_ok(pt_resp.json()), "held": True}],
                },
            },
            tmp_path / "cursor",
        )
        pt_fetches = [
            f for f in out["fetches"] if urlsplit(f["url"]).path == "/api/waveform/point"
        ]
        assert len(pt_fetches) == 1 and client.get(pt_fetches[0]["url"]).json() == pt_resp.json()
    expected_labels = [[{"className": "wave-name", "text": "tb.data[7:0]", "state": None}]] * 2
    assert [v["text"] for v in out["views"][1]["values"]] == ["…", "…"]
    assert [lbl["parts"] for lbl in out["views"][1]["labels"]] == expected_labels
    assert out["url"] == url and out["cursorText"] == "Cursor: 0.25 ns"
    assert out["cursorTitle"] == "Tick 25 (250ps)"
    assert [v["text"] for v in out["values"]] == ["0A", "10"]
    assert [lbl["parts"] for lbl in out["labels"]] == expected_labels
    assert out["canvas"]["styleWidth"] == "320px"
    # The values narrowed the plot after the first fetch: the page asks again at the width it draws.
    assert _window_columns(out) == ["400", "320"] and out["errorHidden"] is True
    assert any(o["op"] == "lineTo" and o["stroke"] == "oklch(80% 0.18 75)" for o in out["ops"])


def test_page_opens_view_record_uses_record_routes_and_warns_before_drawing_when_trace_changed(
    world, tmp_path, monkeypatch
):
    from booley.bwave import view_records, view_url

    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("list", stdout=json.dumps(wf.LISTING))
    win_body = _single_bit_window(400, "1")
    fake.answer("window", "--time=0t:100t", stdout=json.dumps(win_body))
    fake.answer(
        "window",
        "--time=25t:26t",
        stdout=json.dumps({**win_body, "start": 25, "end": 26, "columns": 1}),
    )
    trace = world.wt / "sim" / "changed.fst"
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_bytes(wf.MINIMAL_FST_BYTES)
    sel = view_url.ViewSelection(
        str(world.wt), str(trace), (view_url.ViewRow("tb.clk", "b"),), 0, 100
    )
    rec = view_records.write_view_record(world.wt, sel)
    trace.write_bytes(wf.MINIMAL_FST_BYTES + b"!")

    with wf._client(world) as client:
        assets = _waveform_assets(client)
        rec_resp = client.get(
            "/api/waveform/record", params={"worktree": str(world.wt), "record": rec.record_id}
        )
        info_resp = client.get(
            "/api/waveform/info", params={"worktree": str(world.wt), "record": rec.record_id}
        )
        win_resp = client.get(
            "/api/waveform/window",
            params={
                "worktree": str(world.wt),
                "record": rec.record_id,
                "view": "v",
                "ticks": "0:100",
                "columns": "400",
            },
        )
        pt_resp = client.get(
            "/api/waveform/point",
            params={"worktree": str(world.wt), "record": rec.record_id, "view": "v", "tick": "25"},
        )
        assert [r.status_code for r in (rec_resp, info_resp, win_resp, pt_resp)] == [200] * 4
        out = _run_probe(
            assets,
            {
                "mode": "page",
                "url": rec.url,
                "width": 400,
                "steps": [{"release": "/api/waveform/window"}, {"clickCanvas": {"x": 100}}],
                "routes": {
                    "/api/waveform/record": [_ok(rec_resp.json())],
                    "/api/waveform/info": [_ok(info_resp.json())],
                    "/api/waveform/window": [{**_ok(win_resp.json()), "held": True}],
                    "/api/waveform/point": [_ok(pt_resp.json())],
                    "/api/waveform/scope": [_ok({"scope": None, "scopes": [], "signals": []})],
                },
            },
            tmp_path / "record_page",
        )
    # Before window finishes: warning is visible and canvas has not drawn yet.
    before_draw, after_draw, after_click = out["views"][0], out["views"][1], out["views"][2]
    assert before_draw["opCount"] == 0 and before_draw["noticeHidden"] is False
    assert any("trace changed" in m.lower() for m in before_draw["notices"])
    # After drawing and cursor click: canvas drew and warning stays visible.
    assert after_draw["opCount"] > 0 and after_draw["noticeHidden"] is False
    assert any("trace changed" in m.lower() for m in after_draw["notices"])
    assert after_click["noticeHidden"] is False
    # The picker's scope request names the record's trace; the other four use ?record= only.
    assert [urlsplit(f["url"]).path for f in out["fetches"]] == [
        "/api/waveform/record",
        "/api/waveform/info",
        "/api/waveform/window",
        "/api/waveform/scope",
        "/api/waveform/point",
    ]
    scope_qs = parse_qs(urlsplit(out["fetches"][3]["url"]).query)
    assert scope_qs["trace"] == [rec_resp.json()["selection"]["trace"]]
    for f in out["fetches"][:3] + out["fetches"][4:]:
        qs = parse_qs(urlsplit(f["url"]).query)
        assert qs["record"] == [rec.record_id]
        assert "trace" not in qs and "row" not in qs


def _picker_window(rows: list[tuple[str, int, str]], *, cols: int = 400) -> dict[str, Any]:
    return {
        "start": 0,
        "end": 100,
        "columns": cols,
        "rows": [
            {
                "name": name,
                "width": width,
                "initial": {"bits": "0" * width if width else None, "value": val},
                "changes": [],
            }
            for name, width, val in rows
        ],
    }


def _picker_point(rows: list[tuple[str, int, str]], *, tick: int = 25) -> dict[str, Any]:
    return {
        "tick": tick,
        "rows": [
            {"name": name, "width": width, "bits": "0" * width if width else None, "value": val}
            for name, width, val in rows
        ],
    }


def test_add_signals_opens_a_collapsed_panel_that_loads_once_and_keeps_the_link(world, tmp_path):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    info = {"time_unit": "1ns", "end_tick": 100, "rows": [{"name": "tb.clk", "width": 1}]}
    win = _picker_window([("tb.clk", 1, "0")])
    top = {
        "scope": None,
        "scopes": [{"name": "tb", "path": "tb", "has_children": True}],
        "signals": [],
    }
    url = f"/waveform?worktree={world.wt}&trace={world.wt}/t.fst&row=tb.clk%25b&ticks=0:100"

    on_out = _run_probe(
        assets,
        {
            "mode": "page",
            "url": url,
            "width": 400,
            "collapsed": True,
            "steps": [{"clickTogglePicker": True}] * 3,
            "routes": {
                "/api/waveform/info": [_ok(info)],
                "/api/waveform/window": [_ok(win)],
                "/api/waveform/scope": [_ok(top)],
            },
        },
        tmp_path / "on",
    )
    shown = [(v["pickerOpen"], v["pickerToggle"]["expanded"]) for v in on_out["views"]]
    assert shown == [(False, "false"), (True, "true"), (False, "false"), (True, "true")]
    assert {v["linkBarHidden"] for v in on_out["views"]} == {True}
    scope_fetches = [
        f for f in on_out["fetches"] if urlsplit(f["url"]).path == "/api/waveform/scope"
    ]
    assert len(scope_fetches) == 1 and "scope" not in parse_qs(
        urlsplit(scope_fetches[0]["url"]).query
    )
    assert not any(urlsplit(f["url"]).path == "/api/waveform/link" for f in on_out["fetches"])


_LINK_PATH = "/api/waveform/link"


def _link_view(
    world: Any, links: list[tuple[str, dict[str, Any]]], steps: list[Any]
) -> dict[str, Any]:
    info = {"time_unit": "1ns", "end_tick": 1000, "rows": [{"name": "tb.clk", "width": 1}]}
    url = f"/waveform?worktree={world.wt}&trace={wf._named(world.wt)}&row=tb.clk%25b&ticks=200:400"
    top = {"scope": None, "scopes": [], "signals": [{"name": "tb.extra", "width": 1}]}
    routes = {
        "/api/waveform/scope": [_ok(top)],
        "/api/waveform/info": [_ok(info)],
        "/api/waveform/window": [_ok(_win_range(0, 1), echoTicks=True)],
        "/api/waveform/point": [_ok(_picker_point([("tb.clk", 1, "1")], tick=250))],
        _LINK_PATH: [_ok({"url": f"{url}&x={tag}", "record": None}, **h) for tag, h in links],
    }
    return {"mode": "page", "url": url, "width": 400, "routes": routes, "steps": steps}


def _window_columns(out: dict[str, Any], view: int | None = None) -> list[str]:
    """The `columns` of each window request made up to a view snapshot (default: all)."""
    count = len(out["fetches"]) if view is None else out["views"][view]["fetchCount"]
    return [
        parse_qs(urlsplit(f["url"]).query)["columns"][0]
        for f in out["fetches"][:count]
        if urlsplit(f["url"]).path == "/api/waveform/window"
    ]


def _link_posts(out: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    counts = [v["fetchCount"] for v in out["views"]]
    return [
        (next(i for i, n in enumerate(counts) if idx < n), json.loads(f["body"]))
        for idx, f in enumerate(out["fetches"])
        if urlsplit(f["url"]).path == _LINK_PATH
    ]


@pytest.mark.parametrize(
    ("step", "ticks", "cursor"),
    [
        pytest.param({"wheel": {"x": 100, "deltaY": -100}}, "225:325", None, id="wheel"),
        pytest.param({"clickButton": "wave-zoom-in"}, "250:350", None, id="zoom-in"),
        pytest.param({"key": "-"}, "100:500", None, id="zoom-out-key"),
        pytest.param({"drag": {"fromX": 200, "toX": 0}}, "300:500", None, id="drag-pan"),
        pytest.param(
            {"drag": {"fromX": 100, "toX": 300, "y": 10}}, "250:350", None, id="ruler-drag-zoom"
        ),
        pytest.param({"key": "ArrowLeft"}, "160:360", None, id="arrow-pan"),
        pytest.param({"clickButton": "wave-fit"}, "0:1000", None, id="fit"),
        pytest.param({"scroll": [100, 150]}, "325:525", None, id="scroll-bar-drag"),
        pytest.param({"clickCanvas": {"x": 100}}, "200:400", "250", id="cursor"),
    ],
)
def test_each_view_change_offers_a_link_to_the_view_on_screen(
    world, tmp_path, step, ticks, cursor
):
    scenario = _link_view(world, [("A", {})], [step, {"advance": 300}])
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
        posts = _link_posts(out)
        assert len(posts) == 1, "a view change must request one updated link"
        body = posts[0][1]
        served = wf._link(client, world.wt, body).json()["url"]
    assert (body["start"] + ":" + body["end"], body["cursor"]) == (ticks, cursor)
    query = parse_qs(urlsplit(served).query)
    assert query["ticks"] == [ticks] and query.get("cursor", [None]) == [cursor]
    assert out["linkHref"].endswith("&x=A") and out["linkCopyDisabled"] is False


_ZOOM_IN, _WHEEL_IN = {"key": "+"}, {"wheel": {"x": 300, "deltaY": -9}}


@pytest.mark.parametrize(
    ("opened", "steps", "asked"),
    [
        (
            "200000:400000&cursor=250000",
            [_WHEEL_IN, {"key": "-"}, {"clickButton": "wave-zoom-in"}, _ZOOM_IN],
            "225000:325000 200000:400000 225000:325000 237500:287500",
        ),
        (
            "200000:400000",
            [{"clickCanvas": {"x": 100}}, _ZOOM_IN, {"key": "Home"}, _WHEEL_IN, _ZOOM_IN],
            "225000:325000 0:100000 37500:87500 50000:75000",
        ),
        ("200000:400000&cursor=266667", [_ZOOM_IN], "233333:333333"),
        # Whole-tick windows: the cursor lands at most half a tick away.
        ("200000:200100&cursor=200025", [_ZOOM_IN] * 2, "200012:200062 200018:200043"),
        ("0:200000&cursor=0", [_ZOOM_IN], "0:100000"),
        ("800000:1000000&cursor=1000000", [_ZOOM_IN], "900000:1000000"),
    ],
    ids=["linked", "placed-then-out-of-view", "exact-ratio", "whole-ticks", "start", "end"],
)
def test_zoom_centers_on_the_cursor_only_while_it_is_in_view(
    world, tmp_path, opened, steps, asked
):
    scenario = _link_view(world, [("A", {})], steps)
    scenario["url"] = scenario["url"].replace("200:400", opened)
    scenario["routes"]["/api/waveform/info"][0]["body"]["end_tick"] = 1000000
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
    assert _window_ticks(out)[1:] == asked.split()


@pytest.mark.parametrize(
    ("events", "asked"),
    [
        ([{"pointer": {"type": "move", "x": x}} for x in (8, 6, 4, 0)], "216:416 218:418 220:420"),
        ([{"wheel": {"x": 0, "deltaY": d}} for d in (-9, -9, -9, 9)], "200:300 200:225 200:250"),
        ([{"resize": width} for width in (500, 600, 700, 800)], "500 700 800"),
    ],
    ids=["drag", "wheel", "resize"],
)
def test_a_fast_gesture_draws_answers_and_ends_at_the_last_window(world, tmp_path, events, asked):
    win, press = "/api/waveform/window", {"pointer": {"type": "down", "x": 40, "y": 44}}
    release, resized = {"release": win}, "resize" in events[0]
    steps = [release, press, *events[:3], {"failNext": win}, {"holdNext": win}]  # 1-7
    # 8 draws the first answer; the request it starts fails at 10, after the last event.
    steps += [release, events[3], release, release, {"advance": 300}]
    scenario = _link_view(world, [("A", {})], steps)
    scenario["routes"][win] = [_ok(_win_range(0, 1), echoTicks=True, held=True)]
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
    assert (_window_columns(out) if resized else _window_ticks(out))[1:] == asked.split()
    assert [len(_window_columns(out, i)) for i in (5, 8, 9, 10)] == [2, 3, 3, 4]
    assert not any(f["aborted"] for f in out["fetches"]) and out["errorHidden"]
    assert out["views"][8]["opCount"] > out["views"][7]["opCount"], "nothing drawn mid-gesture"
    final = "200:400" if resized else asked.split()[-1]
    assert out["range"] == "{} ns \u2013 {} ns".format(*final.split(":"))
    assert [body["end"] for _, body in _link_posts(out)] == ([] if resized else [final[4:]])


def test_a_signal_edit_replaces_the_window_in_flight_and_drops_its_late_answer(world, tmp_path):
    win = "/api/waveform/window"
    steps = [{"holdNext": win}, {"key": "+"}, {"clickSignal": "tb.extra"}, {"release": win}]
    scenario = _link_view(world, [("A", {})], steps)
    scenario["routes"][win][0]["ignoreAbort"] = True
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
    assert [len(q["row"]) for q in _requests(out, win)] == [1, 1, 2]
    assert out["views"][4]["opCount"] == out["views"][3]["opCount"] > out["views"][2]["opCount"]


def test_failed_signal_edit_keeps_the_pending_view_link_refresh(world, tmp_path):
    wheel, fail = {"wheel": {"x": 100, "deltaY": -100}}, {"failNext": "/api/waveform/window"}
    steps: list[Any] = [wheel, fail, {"clickSignal": "tb.extra"}, {"advance": 300}]
    scenario = _link_view(world, [("A", {}), ("B", {})], steps)
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
    posts = _link_posts(out)
    assert len(posts) == 2 and [r["name"] for r in posts[-1][1]["rows"]] == ["tb.clk"]
    assert out["linkHref"].endswith("&x=B") and out["linkBarHidden"] is False


def test_view_change_bursts_refresh_the_link_once_and_drop_stale_responses(world, tmp_path):
    slow, win, a3 = {"held": True, "ignoreAbort": True}, "/api/waveform/window", {"advance": 300}
    wheel, rel = {"wheel": {"x": 100, "deltaY": -100}}, {"release": _LINK_PATH}
    drag = {"drag": {"fromX": 300, "toX": 100, "moves": [250, 200, 100]}}
    steps: list[dict[str, Any]] = [{"theme": "light"}, {"resize": 400}, {"advance": 1000}]  # 1-3
    steps += [wheel, {"advance": 200}] * 3 + [{"advance": 100}]  # 4-10: three wheels, then A
    steps += [drag, a3, {"clickButton": "wave-zoom-in"}, a3]  # 11-14: drag burst -> B, C held
    steps += [{"key": "ArrowLeft"}, rel, a3, {"key": "-"}, a3]  # 15-19: C stale, D; E held
    steps += [{"clickButton": "wave-fit"}, a3, rel]  # 20-22: F, E arrives late and is dropped
    steps += [{"holdNext": win}, {"key": "+"}, a3, {"release": win}]  # 23-26: G after the window
    links = [("A", {}), ("B", {}), ("C", slow), ("D", {}), ("E", slow), ("F", {}), ("G", {})]
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), _link_view(world, links, steps), tmp_path / "p")
    views, posts = out["views"], _link_posts(out)
    assert [at for at, _ in posts] == [10, 12, 14, 17, 19, 21, 26], "each burst must request once"
    assert all(views[i]["linkBarHidden"] for i in range(10))
    offered = {i: views[i]["linkHref"][-1:] for i in (10, 12, 17, 21, 22, 26)}
    assert offered == {10: "A", 12: "B", 17: "D", 21: "F", 22: "F", 26: "G"}
    shown = [(v["linkHref"], v["linkStatus"], v["linkCopyDisabled"]) for v in views]
    assert [shown[i] for i in (11, 13, 14, 15, 16, 18, 19, 20, 24, 25)] == [
        ("", "Updating link…", True)
    ] * 10
    last = posts[-1][1]
    assert f"{last['start']}:{last['end']}" == "250:750"
    assert views[26]["range"] == out["range"] == "250 ns \u2013 750 ns"


def test_hierarchy_picker_loads_one_scope_at_a_time_and_filters_loaded_scopes(
    world, tmp_path, monkeypatch
):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    trace = wf._named(world.wt)
    top = {
        "scope": None,
        "scopes": [
            {"name": "tb", "path": "tb", "has_children": True},
            {"name": "empty", "path": "empty", "has_children": False},
        ],
        "signals": [],
    }
    tb_scope = {
        "scope": "tb",
        "scopes": [{"name": "sub", "path": "tb.sub", "has_children": True}],
        "signals": [{"name": "tb.clk", "width": 1}],
    }
    sub_scope = {
        "scope": "tb.sub",
        "scopes": [],
        "signals": [{"name": "tb.sub.data[7:0]", "width": 8}],
    }
    fake.answer("list", "--children", stdout=json.dumps(top))
    fake.answer("list", "--scope=tb", "--children", stdout=json.dumps(tb_scope))
    fake.answer("list", "--scope=tb.sub", "--children", stdout=json.dumps(sub_scope))
    info = {"time_unit": "1ns", "end_tick": 100, "rows": [{"name": "tb.clk", "width": 1}]}
    win = _picker_window([("tb.clk", 1, "0")])
    url = f"/waveform?worktree={world.wt}&trace={trace}&row=tb.clk%25b&ticks=0:100"

    with wf._client(world) as client:
        assets = _waveform_assets(client)
        out = _run_probe(
            assets,
            {
                "mode": "page",
                "url": url,
                "width": 400,
                "routes": {
                    "/api/waveform/info": [_ok(info)],
                    "/api/waveform/window": [_ok(win)],
                    "/api/waveform/scope": [
                        _ok(top),
                        _ok(tb_scope),
                        {"status": 500, "body": {"error": "scope boom"}},
                        _ok(sub_scope),
                    ],
                },
                "steps": [
                    {"search": "data"},  # 1: search before expand finds nothing, no fetch
                    {"search": ""},  # 2: clear search
                    {"clickScope": "empty"},  # 3: disabled empty scope issues no fetch
                    {"clickScope": "tb"},  # 4: lazy load tb
                    {"clickScope": "tb"},  # 5: collapse tb (no fetch)
                    {"clickScope": "tb"},  # 6: re-expand tb from cache (no fetch)
                    {"search": "clk"},  # 7: filter loaded scopes only (no fetch of tb.sub)
                    {"key": "+", "targetTag": "INPUT"},  # 8: keyboard shortcut isolated
                    {"search": ""},  # 9: restore tree
                    {"clickScope": "tb.sub"},  # 10: fail 500 -> inline error + retry
                    {"clickRetry": "tb.sub"},  # 11: retry succeeds
                    {"search": "data"},  # 12: now matches loaded tb.sub.data[7:0]
                ],
            },
            tmp_path / "scopes",
        )
        scope_urls = [
            f["url"] for f in out["fetches"] if urlsplit(f["url"]).path == "/api/waveform/scope"
        ]
        assert [parse_qs(urlsplit(u).query).get("scope") for u in scope_urls] == [
            None,
            ["tb"],
            ["tb.sub"],
            ["tb.sub"],
        ]
        for u in (scope_urls[0], scope_urls[1], scope_urls[3]):
            assert client.get(u).status_code == 200
    assert out["views"][0]["pickerScopes"][1]["disabled"] is True
    assert out["views"][1]["pickerSignals"] == []
    assert [s["name"] for s in out["views"][4]["pickerSignals"]] == ["tb.clk"]
    assert out["views"][5]["pickerSignals"] == []
    assert [s["name"] for s in out["views"][6]["pickerSignals"]] == ["tb.clk"]
    assert [s["name"] for s in out["views"][7]["pickerSignals"]] == ["tb.clk"]
    assert (
        len([f for f in out["fetches"] if urlsplit(f["url"]).path == "/api/waveform/window"]) == 1
    )
    assert any("scope boom" in e for e in out["views"][10]["pickerErrors"])
    assert [s["name"] for s in out["views"][12]["pickerSignals"]] == ["tb.sub.data[7:0]"]


def test_hierarchy_picker_adds_removes_rows_updates_drawing_and_offered_link(world, tmp_path):
    trace = wf._named(world.wt)
    top = {
        "scope": None,
        "scopes": [],
        "signals": [
            {"name": "tb.clk", "width": 1},
            {"name": "tb.bus", "width": 8},
            {"name": "tb.data[7:0]", "width": 8},
        ],
    }
    info = {
        "time_unit": "1ns",
        "end_tick": 100,
        "trace_name": "uart \u00b7 trace.fst",
        "rows": [{"name": "tb.clk", "width": 1}, {"name": "tb.bus", "width": 8}],
    }
    w_init, w_added, w_nogrp, w_one = (
        _picker_window([("tb.clk", 1, "0"), ("tb.bus", 8, "AA")]),
        _picker_window([("tb.clk", 1, "0"), ("tb.data[7:0]", 8, "55"), ("tb.bus", 8, "AA")]),
        _picker_window([("tb.clk", 1, "0"), ("tb.data[7:0]", 8, "55")]),
        _picker_window([("tb.clk", 1, "0")]),
    )
    p_init, p_added, p_nogrp, p_one = (
        _picker_point([("tb.clk", 1, "1"), ("tb.bus", 8, "AA")]),
        _picker_point([("tb.clk", 1, "1"), ("tb.data[7:0]", 8, "55"), ("tb.bus", 8, "AA")]),
        _picker_point([("tb.clk", 1, "1"), ("tb.data[7:0]", 8, "55")]),
        _picker_point([("tb.clk", 1, "1")]),
    )
    url = (
        f"/waveform?worktree={world.wt}&trace={trace}"
        "&row=tb.clk%25b&group=Bus&row=tb.bus%25h&ticks=0:100"
    )
    link_added = f"/waveform?worktree={world.wt}&trace={trace}&row=tb.clk%25b&row=tb.data%5B7%3A0%5D%25h&group=Bus&row=tb.bus%25h&ticks=0:100&cursor=25"
    link_nogrp = f"/waveform?worktree={world.wt}&trace={trace}&row=tb.clk%25b&row=tb.data%5B7%3A0%5D%25h&ticks=0:100&cursor=25"
    link_one = f"/waveform?worktree={world.wt}&trace={trace}&row=tb.clk%25b&ticks=0:100&cursor=25"

    with wf._client(world) as client:
        assets = _waveform_assets(client)
        out = _run_probe(
            assets,
            {
                "mode": "page",
                "url": url,
                "width": 400,
                "routes": {
                    "/api/waveform/info": [_ok(info)],
                    "/api/waveform/scope": [_ok(top)],
                    "/api/waveform/window": [
                        _ok(w_init),
                        _ok(w_added),
                        _ok(w_nogrp),
                        _ok(w_one),
                        {"status": 500, "body": {"error": "win fail 1"}},
                        {"status": 500, "body": {"error": "win fail"}},
                        {"status": 500, "body": {"error": "win fail 2"}},
                        _ok(w_nogrp),
                        {"status": 500, "body": {"error": "win fail 3"}},
                    ],
                    "/api/waveform/point": [
                        _ok(p_init),
                        _ok(p_added),
                        _ok(p_nogrp),
                        _ok(p_one),
                        {**_ok(p_added), "held": True, "ignoreAbort": True},
                        _ok(p_added),
                        _ok(p_nogrp),
                        _ok(p_added),
                    ],
                    "/api/waveform/link": [
                        _ok({"url": link_added, "record": None}),
                        _ok({"url": link_nogrp, "record": None}),
                        _ok({"url": link_one, "record": None}),
                        {
                            **_ok({"url": link_added, "record": None}),
                            "held": True,
                            "ignoreAbort": True,
                        },
                        {**_ok({"url": link_added, "record": None}), "held": True},
                        _ok({"url": "https://evil.example/bad", "record": None}),
                        {**_ok({"url": link_added, "record": None}), "held": True},
                    ],
                },
                "steps": [
                    {"clickCanvas": {"x": 100}},  # 1: place cursor at 25
                    {"clickSignal": "tb.data[7:0]"},  # 2: add unselected signal
                    {"clickCopy": True},  # 3: copy offered link
                    {"clickSignal": "tb.bus"},  # 4: remove sole row in group Bus
                    {"clickSignal": "tb.data[7:0]"},  # 5: remove down to 1 row
                    {"clickSignal": "tb.clk"},  # 6: 0-row refusal (no fetch)
                    {
                        "clickSignal": "tb.data[7:0]"
                    },  # 7: window 500 -> rollback while link/point held
                    {
                        "release": "/api/waveform/point"
                    },  # 8: late point must not clear error/values
                    {"release": "/api/waveform/link"},  # 9: late link must not undo rollback
                    {"clickSignal": "tb.data[7:0]"},  # 10: window 500 -> rollback
                    {"clickTogglePicker": {"nextWidth": 520}},  # 11: window 500 at the new width
                    {
                        "clickSignal": "tb.data[7:0]"
                    },  # 12: window ok, non-spillover link invalid URL
                    {
                        "clickSignal": "tb.bus"
                    },  # 13: window 500 -> rollback must not inherit link_one
                ],
            },
            tmp_path / "toggle",
        )
        link_posts = [f for f in out["fetches"] if urlsplit(f["url"]).path == "/api/waveform/link"]
        assert len(link_posts) == 7 and all(f["method"] == "POST" for f in link_posts)
        first_body = json.loads(link_posts[0]["body"])
        assert first_body["rows"][-1] == {"name": "tb.data[7:0]", "radix": "h", "color": None}
        live_resp = wf._link(client, world.wt, first_body)
        assert live_resp.status_code == 200 and live_resp.json()["url"].startswith("/waveform?")

    # Added row updated drawing, cursor values, and offered link while keeping original URL intact.
    assert out["views"][0]["traceText"] == "uart \u00b7 trace.fst"
    assert out["views"][0]["traceTitle"] == str(trace)
    v_add = out["views"][2]
    assert v_add["linkText"] == "View changed" and "/waveform" not in v_add["headerText"]
    assert v_add["url"] == url and v_add["linkBarHidden"] is False and v_add["linkState"] == ""
    assert v_add["linkHref"].endswith(link_added) and v_add["linkCopyDisabled"] is False
    assert [v["text"] for v in v_add["values"]] == ["1", "55", "", "AA"]
    assert (
        out["views"][3]["copied"] == [v_add["linkHref"]]
        and out["views"][3]["linkStatus"] == "Copied"
    )
    # Group Bus dropped when its last row was removed; 0-row toggle refused without network call.
    assert [x["className"] for x in out["views"][4]["labels"]] == ["wave-label", "wave-label"]
    assert "at least one" in out["views"][6]["pickerMsg"].lower()
    # Rollback on window failure preserves exact cursor value; late point/link do not undo it.
    for idx in (7, 8, 9, 11):
        assert [x["title"] for x in out["views"][idx]["labels"]] == ["tb.clk"]
        assert [v["text"] for v in out["views"][idx]["values"]] == ["1"]
        assert out["views"][idx]["linkHref"].endswith(link_one)
        assert out["views"][idx]["errorHidden"] is False
    # Non-spillover invalid link URL shows link error with Copy disabled and does not inherit old link.
    assert [x["title"] for x in out["views"][12]["labels"]] == ["tb.clk", "tb.data[7:0]"]
    assert out["views"][12]["linkHref"] == "" and out["views"][12]["linkState"] == "error"
    assert (
        out["views"][12]["linkCopyDisabled"] is True
        and "invalid waveform link" in out["views"][12]["linkStatus"].lower()
    )
    assert [x["title"] for x in out["views"][13]["labels"]] == ["tb.clk", "tb.data[7:0]"] and (
        out["views"][13]["linkBarHidden"] is True and out["views"][13]["errorHidden"] is False
    )

    # Pure helper checks for 256-row cap and duplicate-row removal.
    base_sel = {
        "worktree": str(world.wt),
        "trace": str(trace),
        "groups": [],
        "start": "0",
        "end": "100",
        "markers": [],
        "bracket": None,
        "cursor": None,
    }
    nav = _run_probe(
        assets,
        {
            "mode": "nav",
            "calls": [
                {
                    "fn": "toggleSignalInSelection",
                    "args": [
                        {
                            **base_sel,
                            "rows": [
                                {"name": f"tb.s{i}", "radix": "h", "color": None}
                                for i in range(256)
                            ],
                        },
                        "tb.overflow",
                    ],
                },
                {
                    "fn": "toggleSignalInSelection",
                    "args": [
                        {
                            **base_sel,
                            "rows": [
                                {"name": "tb.a", "radix": "h", "color": None},
                                {"name": "tb.a", "radix": "d", "color": None},
                                {"name": "tb.b", "radix": "h", "color": None},
                            ],
                        },
                        "tb.a",
                    ],
                },
            ],
        },
        tmp_path / "toggle_helpers",
    )["results"]
    assert nav[0]["value"]["ok"] is False and "256" in nav[0]["value"]["reason"]
    assert nav[1]["value"]["ok"] is True and [
        r["name"] for r in nav[1]["value"]["selection"]["rows"]
    ] == ["tb.b"]


def _row_scenario(world, **routes: list[dict[str, Any]]) -> dict[str, Any]:
    """A view with rows a, b, e and group G of c, d; ``windows`` answer later removals."""
    trace = wf._named(world.wt)
    names = ["tb.a", "tb.b", "tb.e", "tb.c", "tb.d"]
    signals = [{"name": name, "width": 8} for name in names]
    later = routes.pop("windows", [])
    first = _ok(_picker_window([(name, 8, "00") for name in names]))
    return {
        "mode": "page",
        "url": f"/waveform?worktree={world.wt}&trace={trace}&row=tb.a%25h&row=tb.b%25h"
        "&row=tb.e%25h&group=G&row=tb.c%25h&row=tb.d%25h&ticks=0:100",
        "width": 400,
        "routes": {
            "/api/waveform/info": [_ok({"time_unit": "1ns", "end_tick": 100, "rows": signals})],
            "/api/waveform/scope": [_ok({"scope": None, "scopes": [], "signals": signals})],
            "/api/waveform/window": [first, *later],
            **routes,
        },
    }


def _picked(view: dict[str, Any]) -> str:
    """The selected rows, one digit each, once the name, Value cell and waveform agree on them."""
    lines = list(zip(view["labels"], view["selectedValues"], strict=True))
    heights = [32 if x["className"] == "wave-label" else 24 for x, _ in lines]
    tops = itertools.accumulate(heights, initial=int(view["cornerHeight"].removesuffix("px")))
    picks = [
        (name["selected"], value, top in view["selectedTops"])
        for (name, value), top in zip(lines, tops, strict=False)
        if name["className"] == "wave-label"
    ]
    assert all(len(set(parts)) == 1 for parts in picks), picks
    return "".join("1" if name else "0" for name, _, _ in picks)


@pytest.mark.parametrize("cell", ["name", "value"])
def test_row_cells_select_one_row_a_range_and_a_toggled_set_and_clear(world, tmp_path, cell):
    steps_and_picks: list[tuple[dict[str, Any], str]] = [
        ({"clickRow": {"index": 0}}, "10000"),
        ({"clickRow": {"index": 3, "shiftKey": True}}, "11110"),
        ({"clickRow": {"index": 1, "ctrlKey": True}}, "10110"),
        ({"clickRow": {"index": 4, "metaKey": True}}, "10111"),
        ({"clickCanvas": {"x": 100}}, "10111"),
        ({"key": "+"}, "10111"),
        ({"key": "ArrowRight"}, "10111"),
        ({"theme": "light"}, "10111"),
        ({"key": "Escape"}, "00000"),
        ({"clickRow": {"index": 2}}, "00100"),
        ({"clickEmpty": True}, "00000"),
        ({"contextRow": 3}, "00010"),
        ({"key": "Escape", "targetTag": "INPUT"}, "00000"),
    ]
    with wf._client(world) as client:
        echo = _ok(_picker_window([(f"tb.{x}", 8, "00") for x in "abecd"]), echoTicks=True)
        scenario = {**_row_scenario(world, windows=[echo]), "rowCell": cell}
        scenario["url"] += "&bracket=10:90"
        scenario["steps"] = [step for step, _ in steps_and_picks]
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "pick")
    assert [_picked(v) for v in out["views"][1:]] == [picks for _, picks in steps_and_picks]
    assert out["views"][-2]["rowMenuHidden"] is False and out["rowMenuHidden"] is True
    assert [v["mousePrevented"] for v in out["views"][1:3]] == [False, True]  # Shift: no text
    # Only the zoom and the pan fetch a window; selecting fetches nothing.
    assert len(_window_ticks(out)) == 3
    assert out["views"][4]["fetchCount"] == out["views"][0]["fetchCount"]


def test_help_popover_opens_and_closes_by_key_button_escape_and_outside_click(world, tmp_path):
    table: list[tuple[dict[str, Any], bool, str | None]] = [
        ({"clickButton": "wave-help"}, True, None),
        ({"clickIn": "wave-help-popover"}, True, None),
        ({"clickButton": "wave-help"}, False, None),
        ({"key": "?"}, True, None),
        ({"key": "?"}, False, None),
        ({"clickRow": {"index": 0}}, False, "10000"),
        ({"key": "?"}, True, "10000"),
        ({"key": "Escape"}, False, "10000"),
        ({"key": "Escape"}, False, "00000"),
        ({"key": "?"}, True, None),
        ({"clickEmpty": True}, False, None),
        ({"key": "?", "targetTag": "INPUT"}, False, None),
        ({"advance": 1000}, False, None),
    ]
    with wf._client(world) as client:
        scenario = {**_row_scenario(world), "steps": [step for step, _, _ in table]}
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "help")
    views = out["views"]
    assert views[0]["help"] is not None, "the page builds no help popover"
    assert views[0]["help"]["hidden"] is True
    for view, (step, is_open, picked) in zip(views[1:], table, strict=True):
        assert view["help"]["hidden"] is (not is_open), step
        assert view["help"]["expanded"] == str(is_open).lower(), step
        if picked is not None:
            assert _picked(view) == picked, step
    # Opening and closing the help changes no view, so no updated link is offered.
    assert all(v["linkBarHidden"] is True and v["linkStatus"] == "" for v in views)
    assert out["url"] == scenario["url"]
    assert not [f for f in out["fetches"] if "/api/waveform/link" in f["url"]]
    assert sum("/api/waveform/window?" in f["url"] for f in out["fetches"]) == 1


def test_help_shows_four_titled_groups_starting_with_zoom(world, tmp_path):
    with wf._client(world) as client:
        scenario = {**_row_scenario(world), "steps": [{"key": "?"}]}
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "groups")
    groups = out["help"]["groups"]
    # The groups, their controls and their order are the contract of issue #8475.
    assert {g["title"]: [r["text"] or r["how"] for r in g["rows"]] for g in groups} == {
        "Navigate": [
            "Scroll wheel", ["+", "-"], "Drag the time ruler", ["f"], ["←", "→"],
            "Drag the waveform", ["Home", "End"],
        ],
        "Cursor and markers": [
            "Click the waveform", "Drag the cursor", [".", ","], "Find value in the header",
            "Shift-click the waveform", "Drag a marker flag", "Right-click a marker flag",
        ],
        "Signals": ["Right-click a name", ["Alt+↑", "Alt+↓"], ["Delete"]],
        "Other": [["Escape"], ["?"]],
    }  # fmt: skip
    assert [g["title"] for g in groups] == ["Navigate", "Cursor and markers", "Signals", "Other"]
    assert all(g["titleTag"] == "H2" and g["labelled"] for g in groups)
    assert all(r["does"] for r in out["help"]["rows"])


# Keys that act on the page but have no help line, on purpose: second keys for a listed control.
_UNLISTED_KEYS = {"=", "_", "0", "F", "Backspace"}
# The Find value box handles its own keys; the help lists only the button that opens it.
_FIND_BOX_KEYS = {"Enter"}
# Every printable ASCII key and the named keys of a full keyboard.
_KEYBOARD = [
    *map(chr, range(0x20, 0x7F)),
    *(f"Arrow{d}" for d in ("Left", "Right", "Up", "Down")),
    *("Home", "End", "PageUp", "PageDown", "Insert", "Delete", "Backspace", "Tab", "Enter"),
    "Escape",
    *(f"F{n}" for n in range(1, 13)),
]


def test_keys_act_only_from_the_shortcut_list_and_are_in_the_help_or_unlisted(world, tmp_path):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
        shown = _run_probe(
            assets, {**_row_scenario(world), "steps": [{"key": "?"}]}, tmp_path / "a"
        )
        shortcuts = shown["shortcuts"]
        assert shortcuts is not None, "the page has no SHORTCUTS list"
        # Compared as (key, needs Alt) pairs: the handler tells Alt+Left from Left.
        all_keys = {(k, bool(e.get("alt"))) for e in shortcuts for k in e.get("keys", [])}
        in_help = {
            (k, label.startswith("Alt+"))
            for r in shown["help"]["rows"]
            for k, label in zip(r["keys"], r["text"], strict=True)
        }
        assert all_keys - in_help == {(k, False) for k in _UNLISTED_KEYS}
        assert in_help <= all_keys

        names = ["tb.a", "tb.b", "tb.e", "tb.c", "tb.d"]
        echo = _ok(_picker_window([(n, 8, "00") for n in names]), echoTicks=True)
        scenario = _row_scenario(world, windows=[echo])
        find_keys = [k for k in _KEYBOARD if k != "Escape"]  # Escape closes the box
        scenario["steps"] = [
            {"clickRow": {"index": 0}},
            {"rebind": {"from": "+", "to": "y"}},
            {"key": "y"},
            {"key": "y", "altKey": True},  # Alt does not fire an entry without it
            {"key": "ArrowDown"},  # and the move entry needs Alt
            {"unbindAll": True},
            *[{"key": k, "altKey": alt} for k in _KEYBOARD for alt in (False, True)],
            {"clickButton": "wave-find-open"},
            *[{"findKey": {"key": k}} for k in find_keys],
        ]
        out = _run_probe(assets, scenario, tmp_path / "b")

    ticks = [
        parse_qs(urlsplit(f["url"]).query)["ticks"][0]
        for f in out["fetches"]
        if "/api/waveform/window?" in f["url"]
    ]
    views = out["views"]
    assert _picked(views[1]) == "10000" and _picked(views[2]) == "10000"
    # The live list entry, not the key name, picks the action: "y" now zooms in.
    fetched = views[1]["fetchCount"]
    assert views[3]["keyPrevented"] is True and views[3]["fetchCount"] == fetched + 1
    assert ticks == ["0:100", "25:75"]  # and nothing after "y" was unbound
    in_box = views[-len(find_keys) :]
    assert all(v["find"]["hidden"] is False for v in in_box)
    acted = {k for k, v in zip(find_keys, in_box, strict=True) if v["keyPrevented"]}
    assert acted == _FIND_BOX_KEYS
    # With the list emptied, no key does anything: the page has no other key handling.
    for view in views[4 : -len(find_keys) - 1]:
        assert view["keyPrevented"] is False and view["fetchCount"] == fetched + 1
        assert view["help"]["hidden"] is True and _picked(view) == "10000"


_JUMP_PATH = "/api/waveform/jump"
_JUMP_NOTICE = "Select exactly one row to jump to its previous or next change."


def _jump_answer(tick: int | None, **extra: Any) -> dict[str, Any]:
    change = None if tick is None else {"tick": tick, "bits": "1", "value": "1"}
    return _ok({"name": "tb.b", "change": change}, **extra)


def _jump_view(
    world: Any, jumps: list[dict[str, Any]], steps: list[Any], *, cursor: int | None = None
) -> dict[str, Any]:
    """Two rows a, b in a trace of 1000 ticks, window 40:60; each jump answered in turn."""
    names = ["tb.a", "tb.b"]
    trace = wf._named(world.wt)
    url = f"/waveform?worktree={world.wt}&trace={trace}&row=tb.a%25h&row=tb.b%25h&ticks=40:60"
    if cursor is not None:
        url += f"&cursor={cursor}"
    info = {"time_unit": "1ns", "end_tick": 1000, "rows": [{"name": n, "width": 8} for n in names]}
    point = _ok(_picker_point([("tb.a", 8, "A1"), ("tb.b", 8, "B2")]))
    routes = {
        "/api/waveform/info": [_ok(info)],
        "/api/waveform/scope": [_ok({"scope": None, "scopes": [], "signals": []})],
        "/api/waveform/window": [
            _ok(_picker_window([(n, 8, "00") for n in names]), echoTicks=True)
        ],
        "/api/waveform/point": [point] * 8,
        _JUMP_PATH: jumps,
        _LINK_PATH: [_ok({"url": "/waveform?worktree=w", "record": None})] * 4,
    }
    return {"mode": "page", "url": url, "width": 400, "routes": routes, "steps": steps}


def _requests(out: dict[str, Any], path: str) -> list[dict[str, list[str]]]:
    return [
        parse_qs(urlsplit(f["url"]).query)
        for f in out["fetches"]
        if f["url"].split("?")[0] == path
    ]


def test_jump_lands_the_cursor_on_the_change_of_the_picked_row_and_pans_to_it(
    world, tmp_path, monkeypatch
):
    steps: list[Any] = [
        {"clickRow": {"index": 1}},
        {"key": "."},  # 2: from the window start, 40: the link Cursor past the trace is dropped
        {"key": "."},  # 3: from the Cursor, 50; off screen, so pan to 890:910
        {"key": "."},  # 4: clamped to 980:1000
        {"contextRow": 1},
        {"clickButton": "wave-row-previous"},  # 6: clamped to 0:20
        {"advance": 1000},
    ]
    scenario = _jump_view(world, [_jump_answer(t) for t in (50, 900, 995, 10)], steps, cursor=5000)
    with wf._client(world) as client:
        wf._engine(tmp_path, monkeypatch)
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "jump")
        asked = _requests(out, _JUMP_PATH)
        assert [(q["row"], q["tick"], q["direction"]) for q in asked] == [
            (["tb.b%h"], ["40"], ["next"]),
            (["tb.b%h"], ["50"], ["next"]),
            (["tb.b%h"], ["900"], ["next"]),
            (["tb.b%h"], ["995"], ["previous"]),
        ]
        posts = _link_posts(out)
        reopened = wf._link(client, world.wt, posts[-1][1]).json()["url"]

    ticks = [q["tick"] for q in _requests(out, "/api/waveform/point")]
    assert ticks == [["50"], ["900"], ["995"], ["10"]]
    windows = [q["ticks"] for q in _requests(out, "/api/waveform/window")]
    assert windows == [["40:60"], ["890:910"], ["980:1000"], ["0:20"]]
    views = out["views"]
    assert views[2]["fetchCount"] == views[1]["fetchCount"] + 2  # the jump and its point only
    assert [views[i]["cursorTitle"].split()[1] for i in (2, 3, 4, 6)] == ["50", "900", "995", "10"]
    assert [v["text"] for v in views[6]["values"]] == ["A1", "B2"]
    assert len(posts) == 1 and {k: posts[0][1][k] for k in ("start", "end", "cursor")} == {
        "start": "0", "end": "20", "cursor": "10",
    }  # fmt: skip
    query = parse_qs(urlsplit(reopened).query)
    assert (query["ticks"], query["cursor"]) == (["0:20"], ["10"])


_FIND_NOTICE = "Select exactly one row to find a value on it."


def test_find_bar_steps_through_a_value_x_and_z_and_reopens_at_the_match(
    world, tmp_path, monkeypatch
):
    steps: list[Any] = [
        {"contextRow": 1},
        {"clickButton": "wave-row-find"},
        {"findType": "10"},
        {"findKey": {"key": "Enter"}},  # 4: from the window start, 40
        {"findKey": {"key": "Enter"}},  # 5: from the Cursor, 50; off screen, so pan to 890:910
        {"findKey": {"key": "Enter", "shiftKey": True}},  # 6: back to 50, panning to 40:60
        {"findType": "x"},
        {"findKey": {"key": "Enter"}},  # 8
        {"findType": "Z"},
        {"clickButton": "wave-find-previous"},  # 10
        {"advance": 1000},
    ]
    scenario = _jump_view(world, [_jump_answer(t) for t in (50, 900, 50, 55, 45)], steps)
    with wf._client(world) as client:
        wf._engine(tmp_path, monkeypatch)
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "find")
        asked = _requests(out, _JUMP_PATH)
        assert [(q["row"], q["tick"], q["direction"], q["match"]) for q in asked] == [
            (["tb.b%h"], ["40"], ["next"], ["10"]),
            (["tb.b%h"], ["50"], ["next"], ["10"]),
            (["tb.b%h"], ["900"], ["previous"], ["10"]),
            (["tb.b%h"], ["50"], ["next"], ["'hx"]),
            (["tb.b%h"], ["55"], ["previous"], ["'hZ"]),
        ]
        posts = _link_posts(out)
        reopened = wf._link(client, world.wt, posts[-1][1]).json()["url"]

    assert out["views"][2]["find"] == {
        "hidden": False, "row": "tb.b", "value": "", "message": "", "messageHidden": True,
    }  # fmt: skip
    assert [q["tick"] for q in _requests(out, "/api/waveform/point")] == [
        ["50"], ["900"], ["50"], ["55"], ["45"],
    ]  # fmt: skip
    windows = [q["ticks"] for q in _requests(out, "/api/waveform/window")]
    assert windows == [["40:60"], ["890:910"], ["40:60"]]
    assert {k: posts[-1][1][k] for k in ("start", "end", "cursor")} == {
        "start": "40", "end": "60", "cursor": "45",
    }  # fmt: skip
    query = parse_qs(urlsplit(reopened).query)
    assert (query["ticks"], query["cursor"]) == (["40:60"], ["45"])


def test_header_button_opens_the_find_bar_for_exactly_one_picked_row(world, tmp_path):
    scenario = _jump_view(
        world,
        [],
        [
            {"release": "/api/waveform/window"},
            {"clickButton": "wave-find-open"},  # 2: no row picked
            {"clickRow": {"index": 1}},
            {"clickButton": "wave-find-open"},  # 4: opens on tb.b, and drops the notice
            {"clickRow": {"index": 0}},
            {"clickButton": "wave-find-open"},  # 6: the open bar moves to tb.a
            {"findKey": {"key": "Escape"}},
            {"clickRow": {"index": 1, "ctrlKey": True}},
            {"clickButton": "wave-find-open"},  # 9: two rows picked
        ],
    )
    scenario["routes"]["/api/waveform/window"][0]["held"] = True
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "find-button")

    views = out["views"]
    assert [views[i]["findButtonDisabled"] for i in (0, 1)] == [True, False]
    assert views[2]["notices"] == [_FIND_NOTICE] and views[2]["find"]["hidden"] is True
    assert views[2]["focusedId"] == "wave-find-open"
    assert (views[4]["find"]["hidden"], views[4]["find"]["row"]) == (False, "tb.b")
    assert views[4]["focusedId"] == "wave-find-input" and views[4]["notices"] == []
    assert (views[6]["find"]["row"], views[6]["notices"]) == ("tb.a", [])
    assert views[7]["find"]["hidden"] is True
    assert views[9]["notices"] == [_FIND_NOTICE] and views[9]["find"]["hidden"] is True
    assert [_picked(views[i]) for i in (2, 4, 6, 9)] == ["00", "01", "10", "11"]


def test_find_bar_reports_an_invalid_or_absent_value_and_keeps_keys_to_itself(world, tmp_path):
    refused = (
        "B-Wave refused the jump: ERROR: invalid Verilog literal ''hG': 'G' is not a hex digit"
    )
    scenario = _jump_view(
        world,
        [_ok({"error": refused}, status=400), _jump_answer(None)],
        [
            {"clickButton": "wave-row-find"},  # 1: no row picked
            {"contextRow": 1},
            {"clickButton": "wave-row-find"},
            {"findType": "'hG"},
            {"findKey": {"key": "Enter"}},  # 5: refused
            {"findType": "'hFF"},
            {"findKey": {"key": "Enter"}},  # 7: never occurs
            {"findKey": {"key": "f"}},
            {"findKey": {"key": "."}},  # 9: shortcuts stay quiet
            {"findKey": {"key": "Escape"}},  # 10
            {"clickButton": "wave-row-find"},  # 11: no row menu open, still one row picked
            {"key": "Escape"},  # 12: from outside the bar
            {"advance": 1000},
        ],
    )
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "find-none")

    views = out["views"]
    assert views[1]["notices"] == [_FIND_NOTICE] and views[1]["find"]["hidden"] is True
    assert views[5]["find"]["message"] == refused and views[5]["find"]["messageHidden"] is False
    assert (views[5]["cursorText"], views[5]["range"]) == ("", views[0]["range"])
    assert views[7]["find"]["message"] == "" and views[7]["find"]["messageHidden"] is True
    assert views[7]["notices"] == ['No next occurrence of \'hFF on "tb.b" after tick 40.']
    assert views[9]["fetchCount"] == views[7]["fetchCount"]
    assert views[10]["find"]["hidden"] is True and _picked(views[10]) == "01"
    assert views[11]["find"]["hidden"] is False
    assert views[12]["find"]["hidden"] is True and _picked(views[12]) == "01"
    assert _requests(out, "/api/waveform/point") == []
    assert [q["ticks"] for q in _requests(out, "/api/waveform/window")] == [["40:60"]]


def test_find_bar_drops_a_stale_refusal_and_asks_to_wait_for_a_row_edit(world, tmp_path):
    refused = _ok({"error": "B-Wave refused the jump: ERROR: invalid"}, status=400, held=True)
    scenario = _jump_view(
        world,
        [refused, _jump_answer(50)],
        [
            {"contextRow": 1},
            {"clickButton": "wave-row-find"},
            {"findType": "'hG"},
            {"findKey": {"key": "Enter"}},  # 4: the refusal is held
            {"contextRow": 0},
            {"clickButton": "wave-row-find"},  # 6: the bar moves to tb.a
            {"release": _JUMP_PATH},  # 7: the refusal is for tb.b
            {"contextRow": 1},
            {"holdNext": "/api/waveform/window"},
            {"clickButton": "wave-row-remove"},  # 10: the replacement window is held
            {"findType": "1"},
            {"findKey": {"key": "Enter"}},  # 12: asks to wait
            {"release": "/api/waveform/window"},
            {"findKey": {"key": "Enter"}},  # 14: searches
            {"advance": 1000},
        ],
    )
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "find-stale")

    views = out["views"]
    assert views[4]["find"]["messageHidden"] is True
    assert views[7]["find"]["row"] == "tb.a" and views[7]["find"]["messageHidden"] is True
    assert "still updating" in views[12]["find"]["message"]
    assert [q["row"] for q in _requests(out, _JUMP_PATH)] == [["tb.b%h"], ["tb.a%h"]]
    assert views[14]["find"]["messageHidden"] is True


def test_jump_without_a_change_or_one_picked_row_says_so_and_changes_nothing(world, tmp_path):
    held = "/api/waveform/jump"
    scenario = _jump_view(
        world,
        [
            _jump_answer(None),
            _jump_answer(60, held=True, ignoreAbort=True),
            _jump_answer(70),
            _jump_answer(10),
            _jump_answer(900),
        ],
        [
            {"key": "."},  # 1: no row picked
            {"clickRow": {"index": 0}},
            {"clickRow": {"index": 1, "ctrlKey": True}},
            {"key": ","},  # 4: two rows picked
            {"clickRow": {"index": 1}},
            {"key": ","},  # 6: no change before the window's end
            {"advance": 1000},
            {"key": "."},  # 8: held
            {"key": "."},  # 9: newer, answered 70
            {"release": held},  # 10: the older answer (60) is stale
            {"failNext": held},
            {"key": ","},  # 12: the route fails
            {"failNext": "/api/waveform/window"},
            {"key": "."},  # 14: off screen, but the pan fails
        ],
    )
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "none")

    views = out["views"]
    assert views[1]["notices"] == [_JUMP_NOTICE] and views[4]["notices"] == [_JUMP_NOTICE]
    assert views[4]["fetchCount"] == views[1]["fetchCount"]
    assert views[6]["notices"] == ['No previous change of "tb.b" before tick 60.']
    assert (views[6]["cursorText"], views[6]["range"]) == ("", views[0]["range"])
    before = out["fetches"][: views[7]["fetchCount"]]
    assert [f["method"] for f in before if f["method"] != "GET"] == []  # no link was minted
    assert [urlsplit(f["url"]).path for f in before[-1:]] == [_JUMP_PATH]  # and nothing followed
    assert views[9]["cursorTitle"].startswith("Tick 70 ") and views[9]["notices"] == []
    assert views[10]["cursorTitle"].startswith("Tick 70 ")
    assert out["fetches"][views[7]["fetchCount"]]["aborted"] is True
    assert views[12]["errorHidden"] is False and views[12]["cursorTitle"].startswith("Tick 70 ")
    assert views[14]["errorHidden"] is False and views[14]["cursorTitle"].startswith("Tick 70 ")
    assert views[14]["range"] == views[13]["range"]  # rolled back to the window before the pan
    assert [q["tick"] for q in _requests(out, "/api/waveform/point")] == [["70"]]


def _titles(layout: str) -> list[str]:
    """Row names of a layout: a lowercase letter is row tb.<letter>, a [G] word is a group name."""
    return [
        f"tb.{x}" if x.isalpha() and len(x) == 1 and x.islower() else x[1:-1]
        for x in layout.split()
    ]


def test_picked_rows_move_one_step_across_group_edges_and_stay_picked(world, tmp_path):
    win = "/api/waveform/window"
    down, up = {"key": "ArrowDown", "altKey": True}, {"key": "ArrowUp", "altKey": True}

    def click(i: int, **keys: bool) -> dict[str, Any]:
        return {"clickRow": {"index": i, **keys}}

    # (step, layout shown after it, picks after it); a [G] word is a group's name line.
    table: list[tuple[dict[str, Any], str, str]] = [
        (click(3), "a b [G] c d [H] e", "00010"),
        ({"holdNext": win}, "a b [G] c d [H] e", "00010"),
        (down, "a b [G] c d [H] e", "00000"),  # the old commit is drawn, the pick hidden
        (down, "a b [G] c d [H] e", "00000"),  # inactive until the redraw
        ({"release": win}, "a b [G] c [H] d e", "00010"),
        ({"contextRow": 3}, "a b [G] c [H] d e", "00010"),
        ({"clickButton": "wave-row-move-up"}, "a b [G] c d [H] e", "00010"),
        ({**down, "targetTag": "INPUT"}, "a b [G] c d [H] e", "00010"),
        (click(2), "a b [G] c d [H] e", "00100"),
        (click(3, ctrlKey=True), "a b [G] c d [H] e", "00110"),
        (up, "a b c d [H] e", "00110"),  # G is emptied and dropped
        (up, "a c d b [H] e", "01100"),
        (up, "c d a b [H] e", "11000"),
        (up, "c d a b [H] e", "11000"),  # top edge
        ({"failNext": win}, "c d a b [H] e", "11000"),
        (down, "c d a b [H] e", "00000"),  # the failed move is rolled back
        (click(3), "c d a b [H] e", "00010"),
        (down, "c d a [H] b e", "00010"),
        (click(2, ctrlKey=True), "c d a [H] b e", "00110"),
        (down, "c d [H] a e b", "00101"),  # straddling picks: one step each
        (down, "c d [H] a e b", "00101"),  # bottom edge
    ]
    moves = ["a b [G] c [H] d e", "a b [G] c d [H] e", "a b c d [H] e", "a c d b [H] e"]
    moves += ["c d a b [H] e", "a c d b [H] e", "c d a [H] b e", "c d [H] a e b"]
    names = [f"tb.{x}" for x in "abcde"]
    signals = [{"name": n, "width": 8} for n in names]
    windows = [
        _ok(_picker_window([(n, 8, "00") for n in _titles(m) if n in names])) for m in moves
    ]
    link = _ok({"url": "/waveform?worktree=w", "record": None})
    trace = wf._named(world.wt)
    scenario = {
        "mode": "page",
        "url": f"/waveform?worktree={world.wt}&trace={trace}&row=tb.a%25h&row=tb.b%25h&group=G"
        "&row=tb.c%25h&row=tb.d%25h&group=H&row=tb.e%25h&ticks=0:100",
        "width": 400,
        "routes": {
            "/api/waveform/info": [_ok({"time_unit": "1ns", "end_tick": 100, "rows": signals})],
            "/api/waveform/scope": [_ok({"scope": None, "scopes": [], "signals": signals})],
            win: [_ok(_picker_window([(n, 8, "00") for n in names])), *windows],
            "/api/waveform/link": [link] * len(moves),
        },
        "steps": [step for step, _, _ in table],
    }
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "move")
        bodies = [json.loads(f["body"]) for f in out["fetches"] if f["method"] == "POST"]
        reopened = wf._link(client, world.wt, bodies[-1])

    views = out["views"]
    for view, (step, layout, picks) in zip(views[1:], table, strict=True):
        assert [x["title"] for x in view["labels"]] == _titles(layout), step
        assert _picked(view) == picks, step
    idle = {i for i in range(1, 22) if views[i]["fetchCount"] == views[i - 1]["fetchCount"]}
    assert {4, 8, 14, 21} <= idle and not {3, 7, 11, 12, 13, 16, 18, 20} & idle
    assert views[6]["rowMenuHidden"] is False and views[7]["rowMenuHidden"] is True
    sent = [parse_qs(urlsplit(f["url"]).query)["row"] for f in out["fetches"] if win in f["url"]]
    assert sent[1:] == [[f"{n}%h" for n in _titles(m) if n in names] for m in moves]
    assert [r["name"] for r in bodies[-1]["rows"]] == ["tb.c", "tb.d"]
    assert [g["name"] for g in bodies[-1]["groups"]] == ["H"]
    assert [r["name"] for r in bodies[-1]["groups"][0]["rows"]] == ["tb.a", "tb.e", "tb.b"]
    params = parse_qsl(urlsplit(reopened.json()["url"]).query)
    assert [(k, v.split("%")[0]) for k, v in params if k in ("row", "group")] == [
        ("row", "tb.c"), ("row", "tb.d"), ("group", "H"), ("row", "tb.a"), ("row", "tb.e"),
        ("row", "tb.b"),
    ]  # fmt: skip


def _marker_scenario(world: Any, markers: str, steps: list[Any], **routes: Any) -> dict[str, Any]:
    info = {"time_unit": "1ns", "end_tick": 1000, "rows": [{"name": "tb.clk", "width": 1}]}
    url = f"/waveform?worktree={world.wt}&trace={wf._named(world.wt)}&row=tb.clk%25b&ticks=0:100"
    return {
        "mode": "page",
        "url": url + markers,
        "width": 400,
        "steps": steps,
        "routes": {
            "/api/waveform/info": [_ok(info)],
            "/api/waveform/window": [_ok(_win_range(0, 1), echoTicks=True)],
            **routes,
        },
    }


def _marker_times(view: dict[str, Any]) -> list[str]:
    return [t["text"] for t in view["markerTimes"]]


def _count(out: dict[str, Any], path: str) -> int:
    return sum(1 for f in out["fetches"] if urlsplit(f["url"]).path == path)


def test_shift_click_places_markers_named_around_existing_ones_and_times_them_from_the_cursor(
    world, tmp_path
):
    win, point = "/api/waveform/window", "/api/waveform/point"
    shift = {"x": 100, "y": 60, "shiftKey": True}
    steps: list[Any] = [
        {"clickCanvas": shift},
        {"clickCanvas": {"x": 320, "y": 60, "shiftKey": True}},
        {"clickCanvas": {"x": 200, "y": 60}},
        {"holdNext": win},
        {"drag": {"fromX": 240, "fromY": 60, "toX": 40}},  # away from the Cursor at 200
        {"clickCanvas": {"x": 40, "y": 60, "shiftKey": True}},
        {"release": win},
        {"clickCanvas": {"x": 40, "y": 10, "shiftKey": True}},
        {"drag": {"fromX": 40, "fromY": 10, "toX": 0, "shiftKey": True}},
    ]
    scenario = _marker_scenario(
        world,
        "&cursor=40&marker=M1:30&marker=M3:60",
        steps,
        **{point: [_ok(_picker_point([("tb.clk", 1, "1")], tick=50))]},
    )
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
    views = out["views"]
    first = views[0]
    assert _marker_times(first) == ["M1 -10 ns", "M3 +20 ns"]
    assert [t["title"] for t in first["markerTimes"]] == ["-10 ticks (-10ns)", "+20 ticks (+20ns)"]
    assert first["cursorText"] == "Cursor: 40 ns"
    # Shift-click names the lowest unused M<n>, and a Marker edit asks for no data.
    assert _marker_times(views[1]) == ["M1 -10 ns", "M3 +20 ns", "M2 -15 ns"]
    assert _marker_times(views[2]) == ["M1 -10 ns", "M3 +20 ns", "M2 -15 ns", "M4 +40 ns"]
    assert views[2]["fetchCount"] == first["fetchCount"] and views[2]["values"] == first["values"]
    assert views[2]["cursorText"] == "Cursor: 40 ns" and views[2]["linkBarHidden"] is True
    # A plain click still places the Cursor and adds no Marker.
    assert _marker_times(views[3]) == ["M1 -20 ns", "M3 +10 ns", "M2 -25 ns", "M4 +30 ns"]
    assert views[3]["cursorText"] == "Cursor: 50 ns"
    assert views[3]["fetchCount"] == views[2]["fetchCount"] + 1
    # A plain drag pans optimistically right away; a Marker placed while its window is in flight survives the answer.
    assert views[5]["fetchCount"] == views[3]["fetchCount"] + 1
    assert views[5]["range"] == "50 ns \u2013 150 ns"
    assert _marker_times(views[6])[-1] == "M5 +10 ns" and views[6]["range"] == views[5]["range"]
    assert views[7]["range"] == "50 ns \u2013 150 ns"
    assert _marker_times(views[7]) == [
        "M1 -20 ns", "M3 +10 ns", "M2 -25 ns", "M4 +30 ns", "M5 +10 ns"
    ]  # fmt: skip
    assert views[6]["fetchCount"] == views[5]["fetchCount"] and _count(out, point) == 1
    # Shift on a flag neither places a Marker nor moves it: a click does nothing, a drag zooms to the interval.
    assert (
        _marker_times(views[8]) == _marker_times(views[7])
        and views[8]["range"] == views[7]["range"]
    )
    assert (
        views[8]["cursorText"] == views[7]["cursorText"]
        and views[8]["fetchCount"] == views[7]["fetchCount"]
    )
    assert _marker_times(views[9]) == _marker_times(views[7])
    assert (
        views[9]["range"] != views[8]["range"]
        and views[9]["fetchCount"] == views[8]["fetchCount"] + 1
    )


def test_dragging_the_cursor_moves_it_and_asks_for_values_once_after_release(world, tmp_path):
    win, point = "/api/waveform/window", "/api/waveform/point"

    def pointer(kind: str, x: int, y: int = 60) -> dict[str, Any]:
        return {"pointer": {"type": kind, "x": x, "y": y}}

    steps: list[Any] = [
        {"hover": {"x": 203, "y": 60}},  # 1: the line
        {"hover": {"x": 197, "y": 45}},  # 2: the triangle
        {"hover": {"x": 100, "y": 60}},  # 3: away
        {"drag": {"fromX": 200, "fromY": 10, "toX": 240}},  # 4: M's flag, above the Cursor
        pointer("down", 202, 45),  # 5
        pointer("move", 240, 45),  # 6
        pointer("move", 280, 45),  # 7
        pointer("up", 280, 45),  # 8
        {"advance": 300},  # 9
        pointer("down", 280),  # 10
        pointer("move", 320),  # 11
        {"key": "Escape"},  # 12
        pointer("up", 320),  # 13
        {"drag": {"fromX": 280, "fromY": 60, "toX": 100, "loseCapture": True}},  # 14
        {"drag": {"fromX": 280, "fromY": 60, "toX": 300, "releaseOutside": True}},  # 15
        {"holdNext": win},  # 16
        {"key": "-"},  # 17: optimistic zoom-out moves the 100 ns Cursor from x=400 to x=200
        pointer("down", 200),  # 18
        pointer("move", 100),  # 19
        {"release": win},  # 20: the window lands mid-drag; Cursor stays under the pointer
        {"key": "Escape"},  # 21
        pointer("up", 100),  # 22
        {"pointer": {"type": "down", "x": 200, "y": 60, "shiftKey": True}},  # 23
        {"hover": {"x": 200, "y": 60}},  # 24
        pointer("move", 300),  # 25
        pointer("up", 300),  # 26
        {"drag": {"fromX": 300, "fromY": 60, "toX": 100}},  # 27
        {"drag": {"fromX": 300, "fromY": 10, "toX": 100}},  # 28
    ]
    answers = [_ok(_picker_point([("tb.clk", 1, "0")], tick=t)) for t in (70, 100)]
    # Ticks 51 to 74 share a thinned column, so the window alone has no exact value there.
    dense = _win_range(0, 1, cols=4)
    dense["rows"][0]["changes"] = [{"tick": 75, "count": 7, "bits": "1", "value": "1"}]
    routes = {win: [_ok(dense, echoTicks=True)], point: answers}
    routes[_LINK_PATH] = [_ok({"url": "/waveform?x=1", "record": None})]
    scenario = _marker_scenario(world, "&cursor=50&marker=M:50", steps, **routes)
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
    v = out["views"]
    cursors = [view["cursorText"].removeprefix("Cursor: ") for view in v]
    assert [view["grab"] for view in v[1:4]] == [True, True, False]
    assert _marker_times(v[4]) == ["M +10 ns"] and cursors[4] == "50 ns"
    # The readout follows the pointer without a request; the release asks once.
    assert cursors[6:9] == ["60 ns", "70 ns", "70 ns"] and _marker_times(v[7]) == ["M -10 ns"]
    assert [v[i]["fetchCount"] - v[0]["fetchCount"] for i in (7, 8)] == [0, 1]
    assert _link_posts(out)[0][1]["cursor"] == "70"
    assert [v[i]["values"][0]["text"] for i in (7, 8, 11, 12)] == ["—", "0", "1", "0"]
    assert v[11]["grab"] is True and v[12]["grab"] is False  # the Cursor left the pointer
    assert cursors[11:15] == ["80 ns", "70 ns", "70 ns", "70 ns"]
    assert v[14]["fetchCount"] == v[9]["fetchCount"]
    assert cursors[15] == "100 ns"  # stays inside the visible window
    assert [q["tick"] for q in _requests(out, point)] == [["70"], ["100"]]
    assert (cursors[19], cursors[20], cursors[22]) == ("50 ns", "50 ns", "100 ns")
    assert v[24]["grab"] is False
    assert _window_ticks(out) == ["0:100", "0:200", "100:150", "125:175", "138:163"]


def test_a_second_contact_cannot_replace_a_cursor_drag(world, tmp_path):
    def touch(kind: str, x: int, pointer_id: int) -> dict[str, Any]:
        return {"pointer": {"type": kind, "x": x, "y": 60, "id": pointer_id}}

    steps: list[Any] = [touch("down", 202, 1), touch("move", 240, 1)]
    steps += [touch("down", 100, 2), touch("up", 100, 2), touch("up", 240, 1), {"advance": 300}]
    routes = {"/api/waveform/point": [_ok(_picker_point([("tb.clk", 1, "0")], tick=60))]}
    routes[_LINK_PATH] = [_ok({"url": "/waveform?x=1", "record": None})]
    scenario = _marker_scenario(world, "&cursor=50", steps, **routes)
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
    cursors = [view["cursorText"].removeprefix("Cursor: ") for view in out["views"]]
    assert cursors[2:7] == ["60 ns"] * 5
    assert _link_posts(out)[0][1]["cursor"] == "60"


def test_wide_shared_flag_keeps_every_marker_draggable(world, tmp_path):
    markers = "&cursor=0&marker=a:50&marker=" + "w" * 100 + ":50&marker=z:50"
    steps: list[Any] = [
        {"drag": {"fromX": 6, "fromY": 10, "toX": 100}},
        {"drag": {"fromX": 394, "fromY": 10, "toX": 200}},
    ]
    with wf._client(world) as client:
        scenario = _marker_scenario(world, markers, steps)
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
    v = out["views"]
    assert v[1]["markerTimes"][0]["text"] == "a +25 ns"
    assert v[2]["markerTimes"][2]["text"] == "z +50 ns"
    assert v[2]["range"] == v[0]["range"] and v[2]["fetchCount"] == v[0]["fetchCount"]


def test_marker_flags_move_and_remove_each_marker_and_the_link_reopens_them(world, tmp_path):
    steps: list[Any] = [
        {"clickCanvas": {"x": 160, "y": 60}},  # 1
        {"contextCanvas": {"x": 5, "y": 10}},  # 2
        {"clickMenuItem": "Remove Marker a"},  # 3
        {"contextCanvas": {"x": 120, "y": 10}},  # 4
        {"clickEmpty": True},  # 5
        {"drag": {"fromX": 140, "fromY": 10, "toX": 200, "moves": [150, 200]}},  # 6
        {"contextCanvas": {"x": 120, "y": 10}},  # 7
        {"clickMenuItem": "Remove Marker boot"},  # 8
        {"drag": {"fromX": 200, "fromY": 10, "toX": 240, "loseCapture": True}},  # 9
        {"clickCanvas": {"x": 100, "y": 60, "shiftKey": True}},  # 10
        {"advance": 300},  # 11
    ]
    scenario = _marker_scenario(
        world,
        "&marker=a:0&marker=b:1&marker=boot:30&marker=sync:30",
        steps,
        **{
            "/api/waveform/point": [_ok(_picker_point([("tb.clk", 1, "1")], tick=40))],
            _LINK_PATH: [_ok({"url": "/waveform?x=1", "record": None})],
        },
    )
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
        posts = _link_posts(out)
        assert len(posts) == 1, "Marker edits must request one updated link"
        body = posts[0][1]
        served = wf._link(client, world.wt, body).json()["url"]
    v = out["views"]
    assert v[0]["markerTimes"] == []  # no Cursor, no times
    assert _marker_times(v[1]) == ["a -40 ns", "b -39 ns", "boot -10 ns", "sync -10 ns"]
    # Flags of ticks 0 and 1 overlap: the menu lists both, and removing one keeps the other.
    assert v[2]["markerMenu"] == {"hidden": False, "items": ["Remove Marker a", "Remove Marker b"]}
    assert v[3]["markerMenu"]["hidden"] is True
    assert _marker_times(v[3]) == ["b -39 ns", "boot -10 ns", "sync -10 ns"]
    # Markers sharing a tick are removable one by one.
    assert v[4]["markerMenu"]["items"] == ["Remove Marker boot", "Remove Marker sync"]
    assert v[4]["markerMenu"]["hidden"] is False and v[5]["markerMenu"]["hidden"] is True
    # Dragging a name off a shared flag moves only that Marker and pans nothing.
    assert _marker_times(v[6]) == ["b -39 ns", "boot -10 ns", "sync +10 ns"]
    assert v[6]["fetchCount"] == v[5]["fetchCount"] and v[6]["range"] == v[5]["range"]
    assert v[7]["markerMenu"]["items"] == ["Remove Marker boot"]
    assert _marker_times(v[8]) == ["b -39 ns", "sync +10 ns"]
    assert v[8]["markerMenu"]["hidden"] is True
    assert _marker_times(v[9]) == ["b -39 ns", "sync +20 ns"]  # losing capture keeps the move
    assert _marker_times(v[10]) == ["b -39 ns", "sync +20 ns", "M1 -15 ns"]
    assert _count(out, "/api/waveform/window") == 1 and _count(out, "/api/waveform/point") == 1
    # The scroll bar's ticks follow each placement, move and removal.
    assert [v[i]["scroll"] and v[i]["scroll"]["ticks"] for i in (0, 1, 3, 6, 8, 10)] == [
        ["marker 0px", "marker 0px", "marker 11px", "marker 11px"],
        ["marker 0px", "marker 0px", "marker 11px", "marker 11px", "cursor 15px"],
        ["marker 0px", "marker 11px", "marker 11px", "cursor 15px"],
        ["marker 0px", "marker 11px", "marker 19px", "cursor 15px"],
        ["marker 0px", "marker 19px", "cursor 15px"],
        ["marker 0px", "marker 23px", "marker 9px", "cursor 15px"],
    ]
    marks = [(m["name"], m["tick"]) for m in body["markers"]]
    assert marks == [("b", "1"), ("sync", "60"), ("M1", "25")] and body["cursor"] == "40"
    assert (body["start"], body["end"]) == ("0", "100")
    query = parse_qs(urlsplit(served).query)
    assert query["marker"] == ["b:1", "sync:60", "M1:25"] and query["cursor"] == ["40"]
    assert out["url"].endswith("&marker=a:0&marker=b:1&marker=boot:30&marker=sync:30")


def test_selected_rows_are_removed_by_keys_and_context_menu_keeping_the_last_row(world, tmp_path):
    windows = [
        _ok(_picker_window([(f"tb.{n}", 8, "00") for n in names]))
        for names in ("aecd", "ae", "a", "ab")
    ]
    link = _ok({"url": "/waveform?worktree=w", "record": None})
    scenario = _row_scenario(world, windows=windows, **{"/api/waveform/link": [link] * 4})
    scenario["steps"] = [
        {"clickRow": {"index": 1}},
        {"key": "Delete"},  # 2
        {"clickRow": {"index": 2}},
        {"clickRow": {"index": 3, "ctrlKey": True}},
        {"contextRow": 3},  # 5: the menu keeps a selection that holds its row
        {"clickButton": "wave-row-remove"},  # 6
        {"clickRow": {"index": 0}},
        {"clickRow": {"index": 1, "shiftKey": True}},
        {"key": "Backspace"},  # 9: every row picked
        {"clickRow": {"index": 0}},
        {"key": "Delete"},  # 11: the sole row
        {"clickRow": {"index": 0}},
        {"contextRow": 0},
        {"clickSignal": "tb.b"},  # 14: a picker edit drops the pick, the menu and the notice
    ]
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "remove")
        bodies = [json.loads(f["body"]) for f in out["fetches"] if f["method"] == "POST"]
        reopened = [wf._link(client, world.wt, body) for body in bodies[2:3]]

    views = out["views"]
    titles = [[x["title"] for x in views[i]["labels"]] for i in (2, 6, 9, 11)]
    assert titles == [["tb.a", "tb.e", "G", "tb.c", "tb.d"], ["tb.a", "tb.e"], ["tb.a"], ["tb.a"]]
    assert {s["name"]: s["selected"] for s in views[2]["pickerSignals"]} == {
        "tb.a": True, "tb.b": False, "tb.e": True, "tb.c": True, "tb.d": True,
    }  # fmt: skip
    assert views[2]["pickerCount"] == "4/256" and views[2]["linkHref"].endswith("worktree=w")
    assert [s["name"] for s in views[6]["pickerSignals"] if s["selected"]] == ["tb.a", "tb.e"]
    assert views[5]["rowMenuHidden"] is False and _picked(views[5]) == "0011"
    assert views[6]["rowMenuHidden"] is True
    assert views[9]["notices"] == ['Kept "tb.a": at least one signal row must remain in the view.']
    assert views[11]["notices"] == ["At least one signal row must remain in the view."]
    assert views[13]["rowMenuHidden"] is False and _picked(views[13]) == "1"
    assert views[14]["notices"] == [] and _picked(views[14]) == "00"
    assert views[14]["rowMenuHidden"] is True
    windows_sent = [
        parse_qs(urlsplit(f["url"]).query)["row"]
        for f in out["fetches"]
        if "/api/waveform/window?" in f["url"]
    ]
    assert windows_sent[1:] == [
        ["tb.a%h", "tb.e%h", "tb.c%h", "tb.d%h"], ["tb.a%h", "tb.e%h"], ["tb.a%h"],
        ["tb.a%h", "tb.b%h"],
    ]  # fmt: skip
    assert [[r["name"] for r in b["rows"]] for b in bodies] == [
        ["tb.a", "tb.e"], ["tb.a", "tb.e"], ["tb.a"], ["tb.a", "tb.b"],
    ]  # fmt: skip
    assert [g["name"] for g in bodies[0]["groups"]] == ["G"] and bodies[1]["groups"] == []
    assert [r.status_code for r in reopened] == [200]
    assert parse_qs(urlsplit(reopened[0].json()["url"]).query)["row"] == ["tb.a%h"]


def test_hierarchy_picker_edits_record_opened_view_without_mutating_original_record(
    world, tmp_path
):
    from booley.bwave import view_records, view_url

    trace = wf._named(world.wt)
    short_sel = view_url.ViewSelection(
        str(world.wt), str(trace), (view_url.ViewRow("tb.clk", "b"),), 0, 100
    )
    short_rec = view_records.write_view_record(world.wt, short_sel)
    short_rec_path = (
        world.wt / ".booley" / "build" / "bwave" / "views" / f"{short_rec.record_id}.json"
    )
    short_bytes_before = short_rec_path.read_bytes()

    long_rows = tuple(view_url.ViewRow(f"tb.long_signal_name_{i:03d}_bus", "h") for i in range(95))
    long_sel = view_url.ViewSelection(str(world.wt), str(trace), long_rows, 0, 100, cursor=45)
    long_rec = view_records.write_view_record(world.wt, long_sel)
    long_rec_path = (
        world.wt / ".booley" / "build" / "bwave" / "views" / f"{long_rec.record_id}.json"
    )
    long_bytes_before = long_rec_path.read_bytes()

    top = {
        "scope": None,
        "scopes": [],
        "signals": [
            {"name": "tb.clk", "width": 1},
            {"name": "tb.extra", "width": 8},
            {"name": "tb.extra2", "width": 8},
        ],
    }
    with wf._client(world) as client:
        assets = _waveform_assets(client)
        short_rec_body = client.get(
            "/api/waveform/record",
            params={"worktree": str(world.wt), "record": short_rec.record_id},
        ).json()
        long_rec_body = client.get(
            "/api/waveform/record",
            params={"worktree": str(world.wt), "record": long_rec.record_id},
        ).json()

    # 1) Short record-opened view switches off original recordId to inline params on edit.
    short_out = _run_probe(
        assets,
        {
            "mode": "page",
            "url": short_rec.url,
            "width": 400,
            "routes": {
                "/api/waveform/record": [_ok(short_rec_body)],
                "/api/waveform/info": [
                    _ok(
                        {
                            "time_unit": "1ns",
                            "end_tick": 100,
                            "rows": [{"name": "tb.clk", "width": 1}],
                        }
                    )
                ],
                "/api/waveform/scope": [_ok(top)],
                "/api/waveform/window": [
                    _ok(_picker_window([("tb.clk", 1, "0")])),
                    _ok(_picker_window([("tb.clk", 1, "0"), ("tb.extra", 8, "FF")])),
                ],
                "/api/waveform/point": [
                    _ok(_picker_point([("tb.clk", 1, "1")])),
                    _ok(_picker_point([("tb.clk", 1, "1"), ("tb.extra", 8, "FF")])),
                ],
                "/api/waveform/link": [
                    _ok(
                        {
                            "url": f"/waveform?worktree={world.wt}&trace={trace}&row=tb.clk%25b&row=tb.extra%25h&ticks=0:100&cursor=25",
                            "record": None,
                        }
                    )
                ],
            },
            "steps": [{"clickCanvas": {"x": 100}}, {"clickSignal": "tb.extra"}],
        },
        tmp_path / "short_rec",
    )
    win_fetches = [
        f for f in short_out["fetches"] if urlsplit(f["url"]).path == "/api/waveform/window"
    ]
    pt_fetches = [
        f for f in short_out["fetches"] if urlsplit(f["url"]).path == "/api/waveform/point"
    ]
    assert len(win_fetches) == 2 and len(pt_fetches) == 2
    assert parse_qs(urlsplit(win_fetches[0]["url"]).query)["record"] == [short_rec.record_id]
    win1_qs = parse_qs(urlsplit(win_fetches[1]["url"]).query)
    assert "record" not in win1_qs and win1_qs["row"] == ["tb.clk%b", "tb.extra%h"]
    assert "record" not in parse_qs(urlsplit(pt_fetches[1]["url"]).query)
    assert short_out["url"] == short_rec.url and short_rec_path.read_bytes() == short_bytes_before

    # 2) Long spillover record-opened view mints fresh record via POST /api/waveform/link first;
    # resize/zoom during held POST keeps querying committed record cleanly on both success & failure,
    # and stale cursorWindow from interim resize is invalidated when the new selection commits.
    fresh_rec = "fedcba9876543210fedcba9876543210"
    thinned = [{"tick": 48, "count": 2, "bits": "00000000", "value": "00"}]
    long_win = _picker_window([(r.name, 8, "00") for r in long_rows], cols=10)
    long_win["rows"][0]["changes"] = thinned
    long_win2 = _picker_window(
        [(r.name, 8, "00") for r in long_rows] + [("tb.extra", 8, "12")], cols=10
    )
    long_win2["rows"][0]["changes"] = thinned
    cwin1, cwin2 = (
        _picker_window([(r.name, 8, "AA") for r in long_rows], cols=1),
        _picker_window([(r.name, 8, "BB") for r in long_rows] + [("tb.extra", 8, "CC")], cols=1),
    )
    long_out = _run_probe(
        assets,
        {
            "mode": "page",
            "url": long_rec.url,
            "width": 400,
            "routes": {
                "/api/waveform/record": [_ok(long_rec_body)],
                "/api/waveform/info": [_ok({"time_unit": "1ns", "end_tick": 100, "rows": []})],
                "/api/waveform/scope": [_ok(top)],
                "/api/waveform/window": [
                    _ok(long_win),
                    _ok(cwin1),  # initial exact cursor
                    _ok(long_win),  # resize while 1st spillover POST held -> committed long_rec
                    _ok(cwin1),  # interim resize exact cursor (for committed long_rec)
                    _ok(long_win2),  # after 1st spillover POST resolves -> fresh_rec
                    _ok(cwin2),  # fresh exact cursor for committed fresh_rec
                    _ok(long_win2),  # zoom while 2nd spillover POST held -> committed fresh_rec
                ],
                "/api/waveform/link": [
                    {
                        **_ok(
                            {
                                "url": f"/waveform?worktree={world.wt}&record={fresh_rec}",
                                "record": fresh_rec,
                            }
                        ),
                        "held": True,
                    },
                    {"status": 500, "body": {"error": "link store full"}, "held": True},
                ],
            },
            "steps": [
                {"clickSignal": "tb.extra"},  # 1: spillover POST held, no window yet
                {"resize": 520},  # 2: queries committed long_rec + interim cursorWindow
                {
                    "release": "/api/waveform/link"
                },  # 3: POST resolves -> window + fresh cursorWindow
                {"clickSignal": "tb.extra2"},  # 4: 2nd spillover POST held
                {"clickButton": "wave-zoom-in"},  # 5: queries committed fresh_rec
                {"advance": 300},  # 6: the refresh waits for the held mint, no extra POST
                {"release": "/api/waveform/link"},  # 7: POST fails -> rolls back to fresh_rec
            ],
        },
        tmp_path / "long_rec",
    )
    long_wins = [
        f
        for f in long_out["fetches"]
        if urlsplit(f["url"]).path == "/api/waveform/window"
        and not parse_qs(urlsplit(f["url"]).query).get("view", [""])[0].endswith("-cursor")
    ]
    assert [parse_qs(urlsplit(f["url"]).query).get("record") for f in long_wins] == [
        [long_rec.record_id],
        [long_rec.record_id],
        [fresh_rec],
        [fresh_rec],
    ]
    assert (
        long_out["views"][3]["values"][-1]["text"] == "CC"
        and fresh_rec in (long_out["views"][3]["linkHref"])
    )
    assert (
        long_out["views"][7]["errorHidden"] is False
        and fresh_rec in (long_out["views"][7]["linkHref"])
    )
    assert long_out["url"] == long_rec.url and long_rec_path.read_bytes() == long_bytes_before
    _assert_inline_to_spillover(assets, world.wt, trace, fresh_rec, tmp_path)


def _assert_inline_to_spillover(
    assets: dict[str, str], wt: Any, trace: Any, fresh_rec: str, tmp_path: Path
) -> None:
    """Rapid inline-to-spillover toggle invalidates superseded inline window failure."""
    near_rows = [f"tb.near_sig_{i:02d}" for i in range(10)]
    near_url = (
        f"/waveform?worktree={wt}&trace={trace}&"
        + "&".join(f"row={n}%25h" for n in near_rows)
        + "&ticks=0:100"
    )
    long_sig = "tb." + "x" * 1700
    near_top = {
        "scope": None,
        "scopes": [],
        "signals": [{"name": "tb.s1", "width": 8}, {"name": long_sig, "width": 8}],
    }
    near_win = _picker_window([(n, 8, "00") for n in near_rows])
    spill_win = _picker_window(
        [(n, 8, "00") for n in near_rows] + [("tb.s1", 8, "11"), (long_sig, 8, "22")]
    )
    spill_out = _run_probe(
        assets,
        {
            "mode": "page",
            "url": near_url,
            "width": 400,
            "routes": {
                "/api/waveform/info": [_ok({"time_unit": "1ns", "end_tick": 100, "rows": []})],
                "/api/waveform/scope": [_ok(near_top)],
                "/api/waveform/window": [
                    _ok(near_win),
                    {
                        "status": 500,
                        "body": {"error": "stale inline"},
                        "held": True,
                        "ignoreAbort": True,
                    },
                    _ok(spill_win),
                ],
                "/api/waveform/link": [
                    {
                        **_ok(
                            {
                                "url": f"/waveform?worktree={wt}&record={fresh_rec}",
                                "record": fresh_rec,
                            }
                        ),
                        "held": True,
                    },
                    _ok(
                        {"url": f"/waveform?worktree={wt}&record={fresh_rec}", "record": fresh_rec}
                    ),
                ],
            },
            "steps": [
                {"clickSignal": "tb.s1"},  # 1: inline window held (will fail)
                {"clickSignal": long_sig},  # 2: crosses into spillover
                {"release": "/api/waveform/window"},  # 3: stale inline 500 must not roll back
            ],
        },
        tmp_path / "inline_to_spill",
    )
    assert spill_out["views"][3]["errorHidden"] is True
    assert fresh_rec in spill_out["views"][3]["linkHref"]
    assert spill_out["views"][3]["labels"][-1]["title"] == long_sig


def _ruler(
    assets: tuple[str, str], tmp_path: Path, window: tuple[int, int, int], unit: str
) -> tuple[list[str], list[str], str]:
    """Axis labels, drawn labels, and range label of a ruler whose drawn labels cannot overlap."""
    start, end, width = window
    out = _run_probe(
        assets,
        {
            "mode": "drawing",
            "info": {"time_unit": unit, "end_tick": str(end), "rows": []},
            # A JSON string, so ticks beyond 2^53 reach the page's own decoder intact.
            "windowJson": f'{{"start":{start},"end":{end},"columns":1,"rows":[]}}',
            "width": width,
            "renderThemes": ["light"],
        },
        tmp_path / f"{start}-{end}-{width}-{unit}",
    )
    ops = out["renders"]["light"]
    drawn = [o["args"][:2] for o in ops if o["op"] == "fillText" and o["align"] == "left"]
    boxes = [(x, x + len(text) * 6.6) for text, x in drawn]  # The probe measures 6.6 px a char.
    assert all(left >= 2 and right <= width - 2 for left, right in boxes)
    assert all(nxt[0] >= prev[1] + 8 for prev, nxt in itertools.pairwise(boxes))
    return (
        [t["label"] for t in out["drawing"]["axis"]],
        [t for t, _ in drawn],
        out["drawing"].get("range", ""),
    )


def test_time_ruler_labels_ticks_in_a_unit_from_the_span_without_overlap(world, tmp_path):
    with wf._client(world) as client:
        assets = _waveform_assets(client)
    # (start end width unit, axis labels, how many leading labels are drawn or None, range label);
    # "~" is an en dash and "^" a micro sign.
    cases: list[tuple[str, str, int | None, str]] = [
        ("0 300000000 280 1ps", "0 ^s,100 ^s,200 ^s,300 ^s", None, "0.000 ^s ~ 300.000 ^s"),
        ("1804271250 3007118750 280 1ps", "2.0 ms,2.5 ms,3.0 ms", None, "1.804 ms ~ 3.007 ms"),
        # A label that would crowd its neighbour loses its text but keeps its tick.
        (
            "1804271250 3007118750 640 1ps",
            ",".join(f"{n / 10:.1f} ms" for n in range(19, 31)),
            11,
            "1.804 ms ~ 3.007 ms",
        ),
        ("0 600 280 1fs", "0.0 ps,0.2 ps,0.4 ps,0.6 ps", None, "0.000 ps ~ 0.600 ps"),
        # Half up, carrying into the integer part.
        ("999500 2999500 280 1ps", "1.0 ^s,1.5 ^s,2.0 ^s,2.5 ^s", None, "1.000 ^s ~ 3.000 ^s"),
        # No round tick inside the window: the end labels keep the readout's precision.
        ("5001 9101 60 1ps", "5.001 ns,9.101 ns", 1, "5.001 ns ~ 9.101 ns"),
        # Beyond 2^53.
        (
            "9007199254740993 9007199255040993 280 1ps",
            "9007199254800 ns,9007199255000 ns",
            None,
            "9007199254740.993 ns ~ 9007199255040.993 ns",
        ),
        # A unit the viewer cannot convert keeps raw ticks, even one named like an Object property.
        (
            "0 600 280 1constructor",
            "0constructor,500constructor",
            None,
            "0constructor ~ 600constructor",
        ),
        ("0 600 280 2 weeks", ",".join(f"{n}t" for n in range(0, 601, 100)), 6, "0t ~ 600t"),
    ]
    for spec, axis_text, n_drawn, range_text in cases:
        *window, unit = spec.split(maxsplit=3)
        axis = axis_text.replace("^", "\u00b5").split(",")
        want = (axis, axis[:n_drawn], range_text.replace("^", "\u00b5").replace("~", "\u2013"))
        assert _ruler(assets, tmp_path, tuple(map(int, window)), unit) == want, spec
        if "300000000" in spec:
            assert all(len(label) <= 8 for label in want[0])


def _edit_rows(body: dict[str, Any]) -> list[str]:
    rows = [*body["rows"], *(r for g in body["groups"] for r in g["rows"])]
    return [f"{r['name']}%{r['radix']}" + (f"@{r['color']}" if r["color"] else "") for r in rows]


def _sent_rows(out: dict[str, Any], path: str) -> list[list[str]]:
    sent = [f["url"] for f in out["fetches"] if f"/api/waveform/{path}?" in f["url"]]
    return [parse_qs(urlsplit(u).query)["row"] for u in sent]


def test_row_menu_sets_the_radix_and_color_of_the_picked_rows_only(world, tmp_path):
    bus = [(f"tb.{n}", 8, "170" if n in "bc" else "00") for n in "abecd"]
    hexbus = [(n, w, "aa" if v == "170" else v) for n, w, v in bus]
    links = [f"/waveform?worktree={world.wt}&edit={i}" for i in range(3)]
    routes = {"/api/waveform/point": [_ok(_picker_point(hexbus)), *[_ok(_picker_point(bus))] * 3]}
    routes[_LINK_PATH] = [_ok({"url": u, "record": None}) for u in links]
    scenario = _row_scenario(world, windows=[_ok(_picker_window(bus))] * 3, **routes)
    pick_bc = [{"clickRow": {"index": 1}}, {"clickRow": {"index": 3, "ctrlKey": True}}]
    pick_ab = [{"clickRow": {"index": 0}}, {"clickRow": {"index": 1, "shiftKey": True}}]
    scenario["steps"] = [
        {"clickCanvas": {"x": 100}},  # 1: the cursor
        *pick_bc, {"contextRow": 3}, {"clickButton": "wave-row-radix-d"},  # 2-5: b and c
        *pick_bc, {"contextRow": 3}, {"clickButton": "wave-row-color-red"},  # 6-9
        *pick_ab, {"contextRow": 1}, {"clickButton": "wave-row-color-default"},  # 10-13: mixed
    ]  # fmt: skip
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "radix_color")
        posts = [json.loads(f["body"]) for f in out["fetches"] if f["method"] == "POST"]
        reopened = wf._link(client, world.wt, posts[-1]).json()["url"] if posts else ""
    views, ops = out["views"], out["ops"]
    assert [views[i]["rowMenuChecked"] for i in (4, 8, 12)] == [
        ["wave-row-radix-h", "wave-row-color-default"], ["wave-row-radix-d", "wave-row-color-default"], [],
    ]  # fmt: skip
    edit = _edit_rows(posts[0])
    assert _sent_rows(out, "window")[1:] == [edit] * 3 and _sent_rows(out, "point")[1] == edit
    drawn = ops[views[4]["opCount"] : views[5]["opCount"]]
    assert "170" in [o["args"][0] for o in drawn if o["op"] == "fillText"]
    assert [v["text"] for v in views[5]["values"]] == ["00", "170", "00", "", "170", "00"]
    assert [views[i]["linkHref"].rsplit("=")[-1] for i in (5, 9, 13)] == ["0", "1", "2"]
    assert [[x["color"] for x in views[i]["labels"]] for i in (9, 13)] == [
        [None, "red", None, None, "red", None], [None, None, None, None, "red", None],
    ]  # fmt: skip
    assert "oklch(72% 0.19 25)" in {o["stroke"] for o in ops[views[8]["opCount"] :]}
    final = ["tb.a%h", "tb.b%d", "tb.e%h", "tb.c%d@red", "tb.d%h"]
    assert [_edit_rows(b) for b in posts] == [  # the cursor click shares the first edit's link
        ["tb.a%h", "tb.b%d", "tb.e%h", "tb.c%d", "tb.d%h"],
        ["tb.a%h", "tb.b%d@red", "tb.e%h", "tb.c%d@red", "tb.d%h"], final,
    ]  # fmt: skip
    query = parse_qs(urlsplit(reopened).query)
    assert (query["row"], query["group"]) == (final, ["G"])


def test_row_menu_edits_a_stored_view_and_keeps_rows_of_one_signal_apart(world, tmp_path):
    from booley.bwave import view_records, view_url

    names = [f"tb.long_signal_name_{i:03d}_bus" for i in range(94)]
    rows = tuple(view_url.ViewRow(n, "h") for n in [names[0], *names])  # names[0] fills rows 0, 1
    sel = view_url.ViewSelection(str(world.wt), str(wf._named(world.wt)), rows, 0, 100)
    rec = view_records.write_view_record(world.wt, sel)
    fresh = ["f" * 32, "0123456789abcdef" * 2]
    links = [f"/waveform?worktree={world.wt}&record={r}" for r in fresh]
    signals = [{"name": n, "width": 8} for n in names]
    with wf._client(world) as client:
        params = {"worktree": str(world.wt), "record": rec.record_id}
        record = _ok(client.get("/api/waveform/record", params=params).json())
        routes = {
            "/api/waveform/record": [record],
            "/api/waveform/info": [_ok({"time_unit": "1ns", "end_tick": 100, "rows": []})],
            "/api/waveform/scope": [_ok({"scope": None, "scopes": [], "signals": signals})],
            "/api/waveform/window": [_ok(_picker_window([(r.name, 8, "00") for r in rows]))] * 3,
            _LINK_PATH: [_ok({"url": u, "record": r}) for u, r in zip(links, fresh, strict=True)],
        }
        steps = [{"contextRow": 0}, {"clickButton": "wave-row-radix-b"}, {"contextRow": 1}]
        steps.append({"clickButton": "wave-row-color-green"})
        scenario = {"mode": "page", "url": rec.url, "width": 400, "routes": routes, "steps": steps}
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "stored")
        posts = [json.loads(f["body"]) for f in out["fetches"] if f["method"] == "POST"]
        params["record"] = wf._link(client, world.wt, posts[-1]).json()["record"]
        reopened = client.get("/api/waveform/record", params=params).json()
    urls = [f["url"] for f in out["fetches"] if "/api/waveform/window?" in f["url"]]
    assert [parse_qs(urlsplit(u).query)["record"][0] for u in urls] == [rec.record_id, *fresh]
    n0, n1 = names[:2]
    assert [_edit_rows(b)[:3] for b in posts] == [
        [f"{n0}%b", f"{n0}%h", f"{n1}%h"], [f"{n0}%b", f"{n0}%h@green", f"{n1}%h"],
    ]  # fmt: skip
    assert _edit_rows(reopened["selection"])[:3] == [f"{n0}%b", f"{n0}%h@green", f"{n1}%h"]


def _splitter(col: str, *moves: int, release: bool = True) -> dict[str, Any]:
    return {"splitter": {"id": f"wave-{col}-splitter", "moves": list(moves), "release": release}}


def test_column_splitters_resize_redraw_then_refetch_once_and_persist(world, tmp_path):
    steps = [
        {"key": "+"},
        {"advance": 300},
        _splitter("values", 40, 200, release=False),
        {"splitterUp": "wave-values-splitter"},
        _splitter("values", 400),
        _splitter("names", -500),
        _splitter("names", 900),
    ]
    scenario = _link_view(world, [("A", {})], steps)
    scenario["layout"] = {"view": 1000, "names": 160}
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
    views = out["views"]
    link = views[2]["linkHref"]
    assert link.endswith("&x=A") and views[2]["linkCopyDisabled"] is False
    assert len(_link_posts(out)) == 1
    # Dragging redraws the waves at the plot's new width without asking for a window.
    assert views[3]["columns"] == {"names": "", "values": "328px"}
    assert (
        _window_columns(out, 3) == ["712", "712"] and views[3]["canvas"]["styleWidth"] == "512px"
    )
    assert _window_columns(out, 4) == ["712", "712", "512"] and views[4]["storage"] == {
        "values": 328
    }
    # A value column can grow until the plot keeps its minimum; names never collapse.
    assert views[5]["columns"]["values"] == "680px" and views[5]["canvas"]["styleWidth"] == "160px"
    assert views[6]["columns"]["names"] == "80px"
    assert views[7]["columns"] == {"names": "160px", "values": "680px"}
    assert _window_columns(out)[2:] == ["512", "160", "240", "160"]
    assert out["storage"] == {"names": 160, "values": 680}
    # The widths are not part of the view: same link, no new link request, same page URL.
    assert (
        len(_link_posts(out)) == 1 and out["linkHref"] == link and out["linkCopyDisabled"] is False
    )
    assert out["url"] == scenario["url"] and out["errorHidden"] is True


@pytest.mark.parametrize(
    ("case", "storage", "view", "columns", "first"),
    [
        pytest.param(
            "restored",
            {"names": 200, "values": 300},
            1000,
            ("200px", "300px"),
            "500",
            id="restored",
        ),
        pytest.param("clamped", {"values": 900}, 700, ("", "380px"), "160", id="clamped"),
        pytest.param("throws", "throws", 1000, ("", "228px"), "712", id="throws"),
    ],
)
def test_column_widths_restore_clamp_and_fall_back(
    world, tmp_path, case, storage, view, columns, first
):
    steps = [_splitter("values", 100)] if case == "throws" else []
    scenario = _link_view(world, [], steps)
    scenario["layout"] = {"view": view, "names": 160}
    scenario["storage"] = storage
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
    assert (out["columns"]["names"], out["columns"]["values"]) == columns
    assert out["viewState"] == "ready" and out["errorHidden"] is True
    assert _window_columns(out) == ([first, "612"] if case == "throws" else [first])
    assert out["storage"] == (None if case == "throws" else storage)


def test_a_width_released_during_a_failing_refetch_is_fetched_afterwards(world, tmp_path):
    path = "/api/waveform/window"
    steps = [
        {"key": "+"},
        {"advance": 300},
        {"failNext": path},
        {"holdNext": path},
        _splitter("values", 40),
        _splitter("values", 100, release=False),
        {"release": path},
        {"splitterUp": "wave-values-splitter"},
    ]
    scenario = _link_view(world, [("A", {})], steps)
    scenario["layout"] = {"view": 1000, "names": 160}
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "page")
    # The first release asks for 672 and fails; the second width (572) was deferred, so it is asked next.
    assert [_window_columns(out, i)[2:] for i in (7, 8)] == [["672"], ["672", "572"]]


def test_a_later_cursor_click_or_a_failed_pan_beats_a_jump_still_answering(world, tmp_path):
    held = {"held": True, "ignoreAbort": True}
    clicked = _jump_view(
        world,
        [_jump_answer(50, **held)],
        [
            {"clickRow": {"index": 1}},
            {"key": "."},  # 2: held
            {"clickCanvas": {"x": 100}},  # 3: the newer placement, tick 45
            {"release": _JUMP_PATH},
            {"advance": 1000},
        ],
    )
    panned = _jump_view(
        world,
        [_jump_answer(900), _jump_answer(905), _jump_answer(900)],
        [
            {"clickRow": {"index": 1}},
            {"holdNext": "/api/waveform/window"},
            {"key": "ArrowRight"},  # 3: 44:64, held
            {"key": "."},  # 4: 900 is off screen: its pan waits for 44:64, then fails
            {"key": "."},  # 5: 905 is inside the pending window: it waits for that pan
            {"advance": 1000},
            {"failNext": "/api/waveform/window"},
            {"release": "/api/waveform/window"},
            {"advance": 1000},  # 9
            *({step: "/api/waveform/window"} for step in ("failNext", "holdNext")),
            {"key": "ArrowRight"},  # 12: held, then fails
            {"key": "."},
            {"release": "/api/waveform/window"},  # 14: the jump's own window answers: it lands
        ],
    )
    grabbed = _jump_view(
        world,
        [_jump_answer(55, **held), _jump_answer(57)],
        [
            {"clickRow": {"index": 1}},
            {"key": "."},  # 2: held
            {"pointer": {"type": "down", "x": 200, "y": 60}},
            {"pointer": {"type": "move", "x": 100, "y": 60}},  # 4: the Cursor drag drops the jump
            {"key": "."},  # 5: ignored during the drag
            {"release": _JUMP_PATH},
            {"key": "Escape"},
        ],
        cursor=50,
    )
    with wf._client(world) as client:
        asset = _waveform_assets(client)
        out_grab = _run_probe(asset, grabbed, tmp_path / "grab")
        out_click = _run_probe(asset, clicked, tmp_path / "click")
        out_pan = _run_probe(asset, panned, tmp_path / "pan")

    assert [q["tick"] for q in _requests(out_click, "/api/waveform/point")] == [["45"]]
    assert out_click["views"][-1]["cursorTitle"].startswith("Tick 45 ")
    assert _requests(out_grab, "/api/waveform/point") == []
    assert [v["cursorTitle"].split()[1] for v in out_grab["views"][4:]] == ["45"] * 3 + ["50"]
    assert [q["tick"] for q in _requests(out_pan, "/api/waveform/point")] == [["900"]]
    last = out_pan["views"][9]
    assert last["errorHidden"] is False and last["range"] == "44 ns \u2013 64 ns"
    assert last["cursorText"] == ""


def test_optimistic_viewport_draws_immediately_and_reverts_on_window_error(world, tmp_path):
    win = "/api/waveform/window"
    steps: list[Any] = [
        {"holdNext": win},
        {"key": "ArrowRight"},  # 2: pans 200:400 -> 240:440 immediately before answer
        {"failNext": win},
        {"holdNext": win},
        {"key": "+"},  # 5: zooms 240:440 -> 290:390 immediately before answer
        {"release": win},  # 6: superseded pan resolves (ignored)
        {"release": win},  # 7: zoom fails -> range reverts to committed 200:400
    ]
    scenario = _link_view(world, [("A", {})], steps)
    initial_win = {
        "start": 200,
        "end": 400,
        "columns": 400,
        "rows": [
            {
                "name": "tb.clk",
                "width": 1,
                "initial": {"bits": "0", "value": "0"},
                "changes": [{"tick": 300, "count": 1, "bits": "1", "value": "1"}],
            }
        ],
    }
    scenario["routes"][win] = [_ok(initial_win)]
    with wf._client(world) as client:
        out = _run_probe(_waveform_assets(client), scenario, tmp_path / "opt")

    def _edge_xs(step: int) -> list[float]:
        lo = out["views"][step - 1]["opCount"] if step > 0 else 0
        hi = out["views"][step]["opCount"]
        ops = out["ops"][lo:hi]
        # Vertical transition edge: moveTo(x, y1) followed by lineTo(x, y2) with y1 != y2.
        return [
            ops[i]["args"][0]
            for i in range(len(ops) - 1)
            if ops[i]["op"] == "moveTo"
            and ops[i + 1]["op"] == "lineTo"
            and ops[i]["args"][0] == ops[i + 1]["args"][0]
            and ops[i]["args"][1] != ops[i + 1]["args"][1]
        ]

    # Committed view 200:400 across 400px -> transition at tick 300 sits at x=200.
    assert 200 in _edge_xs(0)
    # Optimistic pan to 240:440 -> tick 300 shifts to (300 - 240) / 200 * 400 = 120.
    assert out["views"][2]["range"] == "240 ns \u2013 440 ns"
    assert 120 in _edge_xs(2)
    # Optimistic 2x zoom to 290:390 -> tick 300 shifts to (300 - 290) / 100 * 400 = 40.
    assert out["views"][5]["range"] == "290 ns \u2013 390 ns"
    assert 40 in _edge_xs(5)
    # After the failed fetch settles, viewport and transition edge revert to 200:400 (x=200).
    assert out["views"][7]["range"] == "200 ns \u2013 400 ns"
    assert 200 in _edge_xs(7)
    assert out["views"][7]["errorHidden"] is False
