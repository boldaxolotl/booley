"""`booley dashboard`: how the waveform routes bound the engine processes they run."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from booley.harness.dashboard import web_waveform
from tests.bwave.native_binary import fake_native_binary
from tests.execution_test_support import wait_for
from tests.harness import test_dashboard_web_waveform as route_tests
from tests.harness.test_dashboard_web_waveform import _client, _info, _named, _point, _window
from tests.time_budget import hang_guard_s, scaled

pytestmark = [
    route_tests.pytestmark,
    pytest.mark.skipif(
        sys.platform == "win32",
        reason="the fake engine runs under cmd.exe, and killing cmd.exe leaves its Python child "
        "holding the pipes",
    ),
]
world = route_tests.world

CAP = 4


def _engine(tmp_path, monkeypatch):
    """An engine that never answers a one-column window and answers a two-column one at once."""
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("window", "--columns=1", hang_s=10 * hang_guard_s())
    fake.answer("window", "--columns=2", stdout="{}")
    fake.answer("list", stdout="{}")
    return fake


@contextmanager
def _hanging(client, worktree, trace, count: int) -> Iterator[list[Future]]:
    """*count* window requests the engine never answers, each its own view; superseded on exit."""
    with ThreadPoolExecutor(count) as pool:
        requests = [
            pool.submit(_window, client, worktree, trace, view=f"v{n}", columns=1)
            for n in range(count)
        ]
        try:
            yield requests
        finally:
            for n, request in enumerate(requests):
                if not request.done():
                    _window(client, worktree, trace, view=f"v{n}", columns=2)


def _settled(fake, requests: list[Future]) -> None:
    """Wait until every request has either answered or started an engine."""
    wait_for(
        lambda: len(fake.calls()) + sum(r.done() for r in requests) >= len(requests),
        failure="a window request neither answered nor started an engine",
        timeout_s=hang_guard_s(),
    )


def test_a_newer_window_request_stops_the_older_engine_process(
    world, feature_flags, tmp_path, monkeypatch
):
    fake = _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)

    with _client(world, feature_flags) as client, _hanging(client, world.wt, trace, CAP) as held:
        _settled(fake, held)
        assert len(fake.calls()) == CAP, "engine processes started"
        newer = _window(client, world.wt, trace, view="v0", columns=2)
        # The older request answers only once its hung engine process has exited.
        older = held[0].result(timeout=hang_guard_s())

    assert newer.status_code == 200, newer.text
    assert older.status_code == 409, older.text


def test_engine_cap_answers_429_and_the_snapshot_stays_prompt(
    world, feature_flags, tmp_path, monkeypatch
):
    fake = _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)
    # One more request than the 40 threads that run the routes.
    with _client(world, feature_flags) as client, _hanging(client, world.wt, trace, 41) as held:
        _settled(fake, held)
        assert len(fake.calls()) == CAP, "engine processes started"
        assert {r.result().status_code for r in held if r.done()} == {429}
        assert _info(client, world.wt, trace).status_code == 429
        assert _point(client, world.wt, trace).status_code == 429
        with ThreadPoolExecutor(1) as pool:
            snapshot = pool.submit(client.get, "/api/snapshot", params={"worktree": str(world.wt)})
            assert snapshot.result(timeout=hang_guard_s()).status_code == 200


# A child of the engine that keeps the engine's pipes open after the engine is killed, so
# the server cannot finish reaping it until the test writes ``release``.
_PIPE_HOLDER = """
import os, sys, time
from pathlib import Path

here, end = Path(sys.argv[1]), time.monotonic() + float(sys.argv[2])
engine = os.getppid()
(here / "holding").touch()
while os.getppid() == engine and time.monotonic() < end:
    time.sleep(0.01)
(here / "stopped").touch()
while not (here / "release").exists() and time.monotonic() < end:
    time.sleep(0.01)
"""


def test_a_superseded_request_stops_waiting_and_starts_no_engine(
    world, feature_flags, tmp_path, monkeypatch
):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    limit = 10 * hang_guard_s()
    holder = [sys.executable, "-c", _PIPE_HOLDER, str(tmp_path), str(limit)]
    hang = f"import subprocess, time; subprocess.Popen({holder!r}); time.sleep({limit})"
    fake.answer("window", "--columns=1", script=hang)
    fake.answer("window", stdout="{}")
    trace = _named(world.wt)
    monkeypatch.setattr(  # boundary: the wait for a reap (clock); no input lengthens 5 s
        web_waveform, "REAP_WAIT_S", limit
    )
    monkeypatch.setattr(  # boundary: the window query's deadline (clock); it must not end the reap
        web_waveform, "WINDOW_TIMEOUT_S", limit
    )

    def seen(marker: str) -> None:
        wait_for((tmp_path / marker).exists, failure=f"no {marker!r}", timeout_s=hang_guard_s())

    with _client(world, feature_flags) as client, ThreadPoolExecutor(3) as pool:
        try:
            first = pool.submit(_window, client, world.wt, trace, columns=1)
            seen("holding")
            second = pool.submit(_window, client, world.wt, trace, columns=2)
            seen("stopped")
            third = pool.submit(_window, client, world.wt, trace, columns=3)
            dropped = second.result(timeout=hang_guard_s())
            assert not first.done(), "the first engine process was reaped too early"
        finally:
            (tmp_path / "release").touch()
        statuses = [first.result().status_code, dropped.status_code, third.result().status_code]

    assert statuses == [409, 409, 200]
    assert [call.args[-3] for call in fake.calls()] == ["--columns=3"]


def test_a_listing_past_its_deadline_is_refused(world, feature_flags, tmp_path, monkeypatch):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("list", hang_s=10 * hang_guard_s())
    trace = _named(world.wt)
    monkeypatch.setattr(  # boundary: the listing's deadline (clock); no input shortens 60 s
        web_waveform, "LIST_TIMEOUT_S", scaled(0.5)
    )

    with _client(world, feature_flags) as client:
        response = _info(client, world.wt, trace)

    assert response.status_code == 503, response.text


def test_a_window_query_past_its_deadline_is_stopped_and_frees_its_slot(
    world, feature_flags, tmp_path, monkeypatch
):
    _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)

    with _client(world, feature_flags) as client:
        with monkeypatch.context() as short:
            short.setattr(  # boundary: the window query's deadline (clock); no input shortens 30 s
                web_waveform, "WINDOW_TIMEOUT_S", scaled(0.5)
            )
            with _hanging(client, world.wt, trace, CAP) as held:
                late = [r.result(timeout=hang_guard_s()) for r in held]
        after = _window(client, world.wt, trace, columns=2)

    assert [r.status_code for r in late] == [503] * CAP
    assert after.status_code == 200, after.text


def test_a_newer_point_request_stops_the_older_engine_process_without_stopping_window(
    world, feature_flags, tmp_path, monkeypatch
):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    point_body = json.dumps(
        {
            "start": 20,
            "end": 21,
            "columns": 1,
            "rows": [
                {
                    "name": "tb.clk",
                    "width": 1,
                    "initial": {"bits": "1", "value": "1"},
                    "changes": [],
                }
            ],
        }
    )
    fake.answer("window", "--time=10t:11t", hang_s=10 * hang_guard_s())
    fake.answer("window", "--time=20t:21t", stdout=point_body)
    fake.answer("window", "--time=0t:100t", hang_s=10 * hang_guard_s())
    fake.answer("window", "--time=0t:200t", stdout="{}")
    trace = _named(world.wt)

    with _client(world, feature_flags) as client, ThreadPoolExecutor(2) as pool:
        win_req = pool.submit(
            _window, client, world.wt, trace, view="v0", ticks="0:100", columns=2
        )
        old_point = pool.submit(_point, client, world.wt, trace, view="v0", tick=10)
        try:
            wait_for(
                lambda: len(fake.calls()) >= 2,
                failure="window and older point engine processes did not start",
                timeout_s=hang_guard_s(),
            )
            new_point = _point(client, world.wt, trace, view="v0", tick=20)
            old_point_res = old_point.result(timeout=hang_guard_s())
            assert not win_req.done(), "a point request must not supersede a window request"
            win_finish = _window(client, world.wt, trace, view="v0", ticks="0:200", columns=2)
            win_old_res = win_req.result(timeout=hang_guard_s())
        finally:
            if not old_point.done():
                _point(client, world.wt, trace, view="v0", tick=20)
                old_point.result(timeout=hang_guard_s())
            if not win_req.done():
                _window(client, world.wt, trace, view="v0", ticks="0:200", columns=2)
                win_req.result(timeout=hang_guard_s())

    assert new_point.status_code == 200, new_point.text
    assert old_point_res.status_code == 409, old_point_res.text
    assert win_finish.status_code == 200, win_finish.text
    assert win_old_res.status_code == 409, win_old_res.text
