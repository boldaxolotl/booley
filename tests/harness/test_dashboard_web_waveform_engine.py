"""`booley dashboard`: how the trace-info route answers when the engine or the request falls short."""

from __future__ import annotations

import json

import pytest

from tests.harness import test_dashboard_web_waveform as route_tests
from tests.harness.test_dashboard_web_waveform import LISTING, _client, _engine, _info, _named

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
    world, feature_flags, tmp_path, monkeypatch, answer, rows, status, text
):
    fake = _engine(tmp_path, monkeypatch)
    fake.rules[0].update(answer)
    fake.save()
    trace = _named(world.wt)

    with _client(world, feature_flags) as client:
        response = _info(client, world.wt, trace, rows)

    assert response.status_code == status
    assert text in response.json()["error"]
