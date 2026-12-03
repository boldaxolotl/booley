"""`booley dashboard`: the trace-info route, behind the `waveform-view` flag."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from booley.bwave import sessions
from booley.config.feature_flags import enabled_features
from tests.bwave.native_binary import fake_native_binary
from tests.bwave.session_store_support import isolate_temporary_store
from tests.conftest import MINIMAL_FST_BYTES, symlink_or_skip
from tests.harness import test_dashboard_web as web_tests
from tests.harness.test_dashboard_web import _web

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

world = web_tests.world

FLAG = "waveform-view"
LISTING = {
    "data": {
        "scope_prefix": "tb",
        "root_scopes": ["tb"],
        "signal_count": 3,
        "total_ticks": 200,
        "time_unit": "10ps",
        "signals": [
            {"name": "clk", "width": 1, "var_type": "wire"},
            {"name": "dut.data[7:0]", "width": 8, "var_type": "wire"},
            {"name": "gen[0].x", "width": 4, "var_type": "wire"},
        ],
    }
}


def _client(world, feature_flags, *, on=True) -> TestClient:
    if on:
        feature_flags.enable(world.booley, FLAG)
    app = _web().create_app(
        world.main,
        world.booley,
        proc_root=world.proc,
        cgroup=world.cgroup,
        features=enabled_features(world.main),
    )
    return TestClient(app, base_url="http://127.0.0.1:8090")


def _engine(tmp_path, monkeypatch):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("list", stdout=json.dumps(LISTING))
    return fake


def _named(checkout: Path, name: str = "sim/trace.fst", *, write: bool = True) -> Path:
    """A trace the checkout's own sessions name."""
    trace = checkout / name
    trace.parent.mkdir(parents=True, exist_ok=True)
    if write:
        trace.write_bytes(MINIMAL_FST_BYTES)
    sessions.register_trace(trace, "a", store=sessions.session_store(checkout))
    return trace


def _info(client, worktree, trace, rows=("tb.clk",), **headers):
    params = {"worktree": str(worktree), "row": list(rows)}
    if trace is not None:
        params["trace"] = str(trace)
    return client.get("/api/waveform/info", params=params, headers=headers)


@pytest.mark.parametrize("which", ["main", "linked"])
def test_trace_info_answers_for_a_trace_a_session_names(
    world, feature_flags, tmp_path, monkeypatch, which
):
    fake = _engine(tmp_path, monkeypatch)
    checkout = world.main if which == "main" else world.wt
    trace = _named(checkout)
    rows = ["tb.gen[0].x", "tb.dut.data[7:0]", "tb.clk", "tb.gone"]

    with _client(world, feature_flags) as client:
        response = _info(client, checkout, trace, rows)

    widths = [4, 8, 1, None]
    assert response.status_code == 200, response.text
    assert response.json() == {
        "time_unit": "10ps",
        "end_tick": 200,
        "rows": [{"name": n, "width": w} for n, w in zip(rows, widths, strict=True)],
    }
    (call,) = fake.calls()
    assert call.args[-2:] == ["--", str(trace.resolve())]


def _other_worktree(world, tmp_path):
    return world.wt, _named(world.main)


def _shared_store(world, tmp_path):
    trace = world.other / "sim" / "trace.fst"
    trace.parent.mkdir(parents=True)
    trace.write_bytes(MINIMAL_FST_BYTES)
    sessions.register_trace(trace, "a", store=sessions.session_store(None))
    return world.other, trace


def _relative(world, tmp_path):
    _named(world.wt)
    return world.wt, Path("sim/trace.fst")


def _symlink_outside(world, tmp_path):
    _named(world.wt)
    outside = tmp_path / "outside.fst"
    outside.write_bytes(MINIMAL_FST_BYTES)
    link = world.wt / "link.fst"
    symlink_or_skip(link, outside)
    return world.wt, link


def _unbuilt(world, tmp_path):
    return world.wt, _named(world.wt, write=False)


@pytest.mark.parametrize(
    ("case", "status"),
    [
        (_other_worktree, 404),
        (_shared_store, 404),
        (_relative, 400),
        (_symlink_outside, 404),
        (_unbuilt, 409),
    ],
    ids=["other-worktree", "shared-store", "relative", "symlink-outside", "unbuilt"],
)
def test_trace_info_refuses_a_trace_no_session_of_the_worktree_names(
    world, feature_flags, tmp_path, monkeypatch, case, status
):
    fake = _engine(tmp_path, monkeypatch)
    isolate_temporary_store(monkeypatch, tmp_path)
    worktree, trace = case(world, tmp_path)

    with _client(world, feature_flags) as client:
        response = _info(client, worktree, trace)

    assert (response.status_code, response.headers["content-type"]) == (status, "application/json")
    assert list(response.json()) == ["error"]
    assert ("bwave gui" in response.json()["error"]) == (status == 409)
    assert fake.calls() == []
    if status == 409:
        assert not trace.exists()


@pytest.mark.parametrize(("host", "status"), [("evil.example", 403), ("localhost:8090", 200)])
def test_trace_info_refuses_a_foreign_host(
    world, feature_flags, tmp_path, monkeypatch, host, status
):
    fake = _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)

    with _client(world, feature_flags) as client:
        response = _info(client, world.wt, trace, Host=host)

    assert response.status_code == status
    assert len(fake.calls()) == (status == 200)


def test_trace_info_is_unknown_while_the_flag_is_off(world, feature_flags, tmp_path, monkeypatch):
    _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)

    with _client(world, feature_flags, on=False) as client:
        off = _info(client, world.wt, trace)
        unknown = client.get("/api/no-such-route")
    with _client(world, feature_flags) as client:
        on = _info(client, world.wt, trace)

    assert (off.status_code, off.content) == (unknown.status_code, unknown.content)
    assert on.status_code == 200
