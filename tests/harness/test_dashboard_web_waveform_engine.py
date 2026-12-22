"""`booley dashboard`: how the waveform routes answer when the engine or the request falls short."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from booley.bwave import sessions
from tests.bwave.native_binary import fake_native_binary
from tests.conftest import MINIMAL_FST_BYTES, symlink_or_skip
from tests.harness import test_dashboard_web_waveform as route_tests
from tests.harness.test_dashboard_web_waveform import (
    LISTING,
    _client,
    _info,
    _jump,
    _named,
    _point,
    _window,
)

pytestmark = route_tests.pytestmark
world = route_tests.world


@pytest.mark.parametrize(
    ("answer", "rows", "status", "text"),
    [
        (
            {"returncode": 1, "stderr": "ERROR: broken\nERROR: store is torn\n"},
            ["tb.clk"],
            500,
            "torn",
        ),
        ({"stdout": "not json"}, ["tb.clk"], 500, "could not list"),
        (
            {"stdout": json.dumps({"data": {**LISTING["data"], "signal_count": 9}})},
            ["tb.clk"],
            500,
            "3 of 9",
        ),
        ({"stdout": json.dumps(LISTING)}, [], 400, "row is required"),
    ],
    ids=["exit", "not-json", "cut-listing", "no-row"],
)
def test_trace_info_refuses_what_the_engine_or_request_cannot_answer(
    world, tmp_path, monkeypatch, answer, rows, status, text
):
    fake_native_binary(tmp_path / "engine", monkeypatch).answer(
        "list", **{"stdout": json.dumps(LISTING), **answer}
    )
    trace = _named(world.wt)

    with _client(world) as client:
        response = _info(client, world.wt, trace, rows)

    assert response.status_code == status
    assert text in response.json()["error"]


def _answering_engine(tmp_path, monkeypatch) -> None:
    fake_native_binary(tmp_path / "engine", monkeypatch).answer("list", stdout=json.dumps(LISTING))


def test_trace_info_accepts_a_symlink_to_a_named_trace(world, tmp_path, monkeypatch):
    _answering_engine(tmp_path, monkeypatch)
    trace = _named(world.wt)
    link = world.wt / "link.fst"
    symlink_or_skip(link, trace)

    with _client(world) as client:
        response = _info(client, world.wt, link)

    assert response.status_code == 200, response.text


def test_trace_info_ignores_a_session_alias_that_cannot_resolve(world, tmp_path, monkeypatch):
    _answering_engine(tmp_path, monkeypatch)
    trace = _named(world.wt)
    broken = world.wt / "sim" / "broken.fst"
    broken.write_bytes(MINIMAL_FST_BYTES)
    sessions.register_trace(broken, "b", store=sessions.session_store(world.wt))
    real_resolve = Path.resolve

    def resolve(self, *args, **kwargs):
        if self.name == "broken.fst":  # what Python 3.11 and 3.12 do on a symlink loop
            raise RuntimeError(f"Symlink loop from {self}")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)

    with _client(world) as client:
        named = _info(client, world.wt, trace)
        loop = _info(client, world.wt, broken)

    assert named.status_code == 200, named.text
    assert loop.status_code == 404


@pytest.mark.parametrize(
    ("answer", "request_", "status", "text"),
    [
        ({"returncode": 2, "stderr": "ERROR: no signal 'tb.gone'\n"}, {}, 400, "tb.gone"),
        ({"returncode": 1}, {}, 500, "exit status 1"),
        (None, {"view": ""}, 400, "view is required"),
        (None, {"rows": ()}, 400, "row is required"),
        (None, {"rows": ["tb.clk%h"] * 257}, 400, "at most 256"),
        (None, {"rows": ["tb.clk%x"]}, 400, "row: the radix"),
        (None, {"rows": ["tb.\0%h"]}, 400, "NUL"),
        (None, {"ticks": "20:10"}, 400, "ticks"),
        (None, {"columns": 0}, 400, "columns"),
        (None, {"rows": [f"tb.s{i}%h" for i in range(257)]}, 400, "256"),
        (None, {"columns": 8193}, 400, "8192"),
    ],
    ids=[
        "engine-usage",
        "engine-exit",
        "no-view",
        "no-row",
        "too-many-rows",
        "radix",
        "nul",
        "ticks",
        "columns",
        "too-many-rows",
        "too-many-columns",
    ],
)
def test_window_refuses_what_the_engine_or_request_cannot_answer(
    world, tmp_path, monkeypatch, answer, request_, status, text
):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("window", **(answer or {}))
    trace = _named(world.wt)

    with _client(world) as client:
        response = _window(client, world.wt, trace, **request_)

    assert response.status_code == status, response.text
    assert text in response.json()["error"]
    assert len(fake.calls()) == (answer is not None)


def test_window_accepts_requests_at_the_exact_upper_bounds(world, tmp_path, monkeypatch):
    limit = 16 * 1024 * 1024
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("window", script=f'stdout = \'{{"pad":"\' + "a" * ({limit} - 10) + \'"}}\'')
    trace = _named(world.wt)
    rows = [f"tb.s{i}%h" for i in range(256)]

    with _client(world) as client:
        response = _window(client, world.wt, trace, rows=rows, columns=8192)
        over = _window(client, world.wt, trace, rows=[*rows, "tb.extra%h"], columns=8192)

    assert response.status_code == 200, response.text
    assert over.status_code == 400, over.text
    assert len(response.content) == limit
    assert len(response.json()["pad"]) == limit - 10
    calls = fake.calls()
    assert len(calls) == 1
    assert sum(arg.startswith("--signals=") for arg in calls[0].args) == 256
    assert "--columns=8192" in calls[0].args


def test_window_refuses_output_over_the_16_mib_limit(world, tmp_path, monkeypatch):
    limit = 16 * 1024 * 1024
    script = (
        "import sys\n"
        "try:\n"
        f"    sys.stdout.buffer.write(b'x' * ({limit} + 1))\n"
        "    sys.stdout.buffer.flush()\n"
        "except OSError:\n"
        "    pass\n"
        "raise SystemExit(0)\n"
    )
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("window", script=script)
    trace = _named(world.wt)

    with _client(world) as client:
        response = _window(client, world.wt, trace)

    assert response.status_code == 413, response.text
    assert response.headers["content-type"] == "application/json"
    assert "16 MiB" in response.json()["error"]


def test_window_reports_an_engine_that_cannot_start(world, tmp_path, monkeypatch):
    broken = tmp_path / "bwave.exe"
    broken.write_bytes(b"\0 not a program")
    broken.chmod(0o755)
    monkeypatch.setenv("BOOLEY_BWAVE_BIN", str(broken))
    trace = _named(world.wt)

    with _client(world) as client:
        response = _window(client, world.wt, trace)

    assert response.status_code == 500, response.text
    assert "could not start" in response.json()["error"]


@pytest.mark.parametrize(
    ("answer", "request_", "status", "text"),
    [
        ({"returncode": 2, "stderr": "ERROR: no signal 'tb.gone'\n"}, {}, 400, "tb.gone"),
        ({"returncode": 1}, {}, 500, "exit status 1"),
        ({"stdout": "not json"}, {}, 500, "unreadable point"),
        (None, {"view": ""}, 400, "view is required"),
        (None, {"rows": ()}, 400, "row is required"),
        (None, {"rows": ["tb.clk%h"] * 257}, 400, "at most 256"),
        (None, {"rows": ["tb.clk%x"]}, 400, "row: the radix"),
        (None, {"rows": ["tb.\0%h"]}, 400, "NUL"),
        (None, {"tick": None}, 400, "tick"),
        (None, {"tick": "-1"}, 400, "tick"),
        (None, {"tick": "abc"}, 400, "tick"),
        (None, {"tick": "01"}, 400, "tick"),
        (None, {"tick": str(1 << 64)}, 400, "tick"),
        (None, {"tick": "9" * 4400}, 400, "tick"),
    ],
    ids=[
        "engine-usage",
        "engine-exit",
        "bad-json",
        "no-view",
        "no-row",
        "too-many-rows",
        "radix",
        "nul",
        "no-tick",
        "negative-tick",
        "alpha-tick",
        "leading-zero",
        "u64-overflow",
        "too-many-digits",
    ],
)
def test_point_refuses_what_the_engine_or_request_cannot_answer(
    world, tmp_path, monkeypatch, answer, request_, status, text
):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("window", **(answer or {}))
    trace = _named(world.wt)

    with _client(world) as client:
        response = _point(client, world.wt, trace, **request_)

    assert response.status_code == status, response.text
    assert text in response.json()["error"]
    assert len(fake.calls()) == (answer is not None)


@pytest.mark.parametrize(
    ("answer", "request_", "status", "text"),
    [
        (
            {"returncode": 2, "stderr": "ERROR: --match 'zz' is not a literal\n"},
            {},
            400,
            "--match",
        ),
        ({"returncode": 1}, {}, 500, "exit status 1"),
        (None, {"view": ""}, 400, "view is required"),
        (None, {"rows": ()}, 400, "row is required"),
        (None, {"rows": ["tb.clk%h", "tb.dut%h"]}, 400, "exactly one row"),
        (None, {"rows": ["tb.clk%h"] * 257}, 400, "at most 256"),
        (None, {"rows": ["tb.clk%x"]}, 400, "row: the radix"),
        (None, {"rows": ["tb.\0%h"]}, 400, "NUL"),
        (None, {"tick": None}, 400, "tick"),
        (None, {"tick": "-1"}, 400, "tick"),
        (None, {"tick": "abc"}, 400, "tick"),
        (None, {"tick": str(1 << 64)}, 400, "tick"),
        (None, {"direction": None}, 400, "direction: must be next or previous"),
        (None, {"direction": "up"}, 400, "direction: must be next or previous"),
        (None, {"match": "8'h\0f"}, 400, "match"),
    ],
    ids=[
        "engine-usage",
        "engine-exit",
        "no-view",
        "no-row",
        "two-rows",
        "too-many-rows",
        "radix",
        "nul-row",
        "no-tick",
        "negative-tick",
        "alpha-tick",
        "u64-overflow",
        "no-direction",
        "bad-direction",
        "nul-match",
    ],
)
def test_jump_refuses_what_the_engine_or_request_cannot_answer(
    world, tmp_path, monkeypatch, answer, request_, status, text
):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("seek", **(answer or {}))
    trace = _named(world.wt)

    with _client(world) as client:
        response = _jump(client, world.wt, trace, **request_)

    assert response.status_code == status, response.text
    assert text in response.json()["error"]
    assert len(fake.calls()) == (answer is not None)
