"""`booley dashboard`: waveform view page URL parsing, requests, drawing data, and error display."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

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
CASES: list[dict[str, Any]] = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]
BASE_URL = "/waveform?worktree=/w&trace=/w/t.fst&row=a%25h&ticks=0:9"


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


def test_page_parses_the_shared_url_contract_fixture(world, feature_flags, tmp_path):
    with wf._client(world, feature_flags) as client:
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
        (BASE_URL.replace("0:9", "x:9"), "ticks"),
        (BASE_URL.replace("0:9", "5:5"), "ticks"),
        (BASE_URL.replace("0:9", "00:9"), "ticks"),
        (BASE_URL.replace("0:9", "0:" + "9" * 5000), "ticks"),
        (BASE_URL.replace("&row=a%25h", ""), "row"),
    ]
    urls = (
        [c["url"] for c in CASES] + ["http://127.0.0.1:8090" + BASE_URL] + [u for u, _ in bad_urls]
    )
    out = _run_probe(assets, {"mode": "parse", "urls": urls}, tmp_path)["results"]
    for idx, case in enumerate(CASES):
        assert out[idx] == {"ok": True, "value": case["selection"]}
    assert out[len(CASES)]["ok"] is True
    for (url, expected), result in zip(bad_urls, out[len(CASES) + 1 :], strict=True):
        assert not result["ok"], url
        assert expected in result["error"].lower(), (url, result["error"])


def test_page_requests_match_the_waveform_routes_for_url_and_width(
    world, feature_flags, tmp_path, monkeypatch
):
    fake = wf._engine(tmp_path, monkeypatch)
    trace = wf._named(world.wt, "sim/dump 1.fst")
    view_url = (
        f"/waveform?worktree={world.wt}&trace={trace}"
        "&row=tb.clk%25b&row=tb.dut.data%5B7%3A0%5D%25h&ticks=9007199254740993:18446744073709551615"
    )
    with wf._client(world, feature_flags) as client:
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
                },
            },
            tmp_path / "probe",
        )
        assert [urlsplit(f["url"]).path for f in page_out["fetches"]] == [
            "/api/waveform/info",
            "/api/waveform/window",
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


def test_drawing_data_covers_bit_bus_xz_and_many_changes_columns(world, feature_flags, tmp_path):
    with wf._client(world, feature_flags) as client:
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
    assert drawing["axis"][0]["label"].endswith("ps")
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
    assert {
        "oklch(99.2% 0 0)",
        "oklch(63.7% 0.237 25.331 / 0.14)",
        "oklch(48.8% 0.217 264 / 0.35)",
    } <= light_fills
    assert {
        "#000",
        "oklch(63.7% 0.237 25.331 / 0.24)",
        "oklch(57.1% 0.21 264 / 0.45)",
    } <= dark_fills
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
            "windowData": {"start": 1, "end": 48, "columns": 250, "rows": []},
            "width": 250,
        },
        tmp_path / "narrow",
    )["drawing"]
    assert [t["label"] for t in narrow["axis"]] == ["1ns", "48ns"]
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


def test_resize_refetches_at_new_width_and_ignores_superseded_responses(
    world, feature_flags, tmp_path
):
    with wf._client(world, feature_flags) as client:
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
                {"theme": "dark"},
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
    assert out["views"][-2]["opCount"] == out["views"][-3]["opCount"]
    assert out["views"][-2]["lastBg"] == "oklch(99.2% 0 0)"
    assert out["views"][-1]["lastBg"] == "#000"
    final_bit_lines = [
        o
        for o in out["ops"][out["views"][-2]["opCount"] :]
        if o["op"] == "lineTo" and o["stroke"] == "oklch(76.5% 0.177 163.223)"
    ]
    assert final_bit_lines and final_bit_lines[-1]["args"][1] == 34  # level "1" at yTop, not "0"


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("bad_url", "ticks"),
        ("refused_trace", "a B-Wave session or a Job of this worktree"),
        ("unbuilt_store", "has no built waveform store"),
        ("unknown_signal", "unknown signal"),
        ("non_json_500", "HTTP 500"),
        ("network_error", "did not answer"),
    ],
)
def test_page_shows_error_message_without_a_blank_canvas(
    world, feature_flags, tmp_path, monkeypatch, kind, expected
):
    trace = wf._named(world.wt)
    info_ok = {
        "status": 200,
        "body": {"time_unit": "1ns", "end_tick": 10, "rows": [{"name": "tb.clk", "width": 1}]},
    }
    with wf._client(world, feature_flags) as client:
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


def test_zoom_pan_and_fit_update_window_within_trace_bounds_without_changing_url(
    world, feature_flags, tmp_path
):
    with wf._client(world, feature_flags) as client:
        assets = _waveform_assets(client)
    big_end, mid = str((1 << 64) - 1), str(1 << 63)
    calls = [
        {"fn": "zoomWindow", "args": [_big(100), _big(200), _big(1000), 0.25, 0.5]},
        {"fn": "panWindow", "args": [_big(10), _big(60), _big(200), _big(-50)]},
        {"fn": "panWindow", "args": [_big(150), _big(200), _big(200), _big(80)]},
        {"fn": "fitWindow", "args": [_big(0)]},
        {"fn": "fitWindow", "args": [_big(big_end)]},
        {"fn": "xToTick", "args": [200, _big(mid), _big(big_end), 400]},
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
    assert out["url"] == url and out["range"] == "0:1000" and out["dragging"] == ""


def test_navigation_cancels_superseded_window_requests_and_drops_stale_responses(
    world, feature_flags, tmp_path
):
    with wf._client(world, feature_flags) as client:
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
    assert win_f[1]["aborted"] is True and win_f[2]["aborted"] is False
    assert out["views"][3]["range"] == "150:250" and out["views"][4]["range"] == "150:250"
    assert out["views"][4]["errorHidden"] is False and out["views"][4]["viewHidden"] is False
    assert pt_f[0]["aborted"] is True and pt_f[1]["aborted"] is True
    assert out["views"][9]["values"][0]["text"] == "FRESH" and out["views"][9]["errorHidden"]
    assert out["views"][10]["values"][0]["text"] == "—" and not out["views"][10]["errorHidden"]
    assert not out["views"][10]["viewHidden"] and out["values"][0]["text"] == "FRESH"
    assert out["errorHidden"] is True


def test_click_places_cursor_and_displays_exact_point_values(
    world, feature_flags, tmp_path, monkeypatch
):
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
    with wf._client(world, feature_flags) as client:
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
                "steps": [{"clickCanvas": {"x": 100}}],
                "routes": {
                    "/api/waveform/info": [_ok(info)],
                    "/api/waveform/window": [
                        _ok({**point_window, "start": 0, "end": 100, "columns": 400})
                    ],
                    "/api/waveform/point": [_ok(pt_resp.json())],
                },
            },
            tmp_path / "cursor",
        )
        pt_fetches = [
            f for f in out["fetches"] if urlsplit(f["url"]).path == "/api/waveform/point"
        ]
        assert len(pt_fetches) == 1 and client.get(pt_fetches[0]["url"]).json() == pt_resp.json()
    assert out["url"] == url and "25t" in out["cursorText"] and "250ps" in out["cursorText"]
    assert [v["text"] for v in out["values"]] == ["0A", "10"]
    assert out["canvas"]["styleWidth"] == "320px"
    assert any(o["op"] == "lineTo" and o["stroke"] == "oklch(48.8% 0.217 264)" for o in out["ops"])
