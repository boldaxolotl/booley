"""`booley dashboard`: how the trace-info route answers when the engine or the request falls short."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from booley.bwave import sessions
from tests.bwave.native_binary import fake_native_binary
from tests.conftest import MINIMAL_FST_BYTES, symlink_or_skip
from tests.harness import test_dashboard_web_waveform as route_tests
from tests.harness.test_dashboard_web_waveform import LISTING, _client, _info, _named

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
    fake_native_binary(tmp_path / "engine", monkeypatch).answer(
        "list", **{"stdout": json.dumps(LISTING), **answer}
    )
    trace = _named(world.wt)

    with _client(world, feature_flags) as client:
        response = _info(client, world.wt, trace, rows)

    assert response.status_code == status
    assert text in response.json()["error"]


def _answering_engine(tmp_path, monkeypatch) -> None:
    fake_native_binary(tmp_path / "engine", monkeypatch).answer("list", stdout=json.dumps(LISTING))


def test_trace_info_accepts_a_symlink_to_a_named_trace(
    world, feature_flags, tmp_path, monkeypatch
):
    _answering_engine(tmp_path, monkeypatch)
    trace = _named(world.wt)
    link = world.wt / "link.fst"
    symlink_or_skip(link, trace)

    with _client(world, feature_flags) as client:
        response = _info(client, world.wt, link)

    assert response.status_code == 200, response.text


def test_trace_info_ignores_a_session_alias_that_cannot_resolve(
    world, feature_flags, tmp_path, monkeypatch
):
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

    with _client(world, feature_flags) as client:
        named = _info(client, world.wt, trace)
        loop = _info(client, world.wt, broken)

    assert named.status_code == 200, named.text
    assert loop.status_code == 404
