"""`booley dashboard`: how the waveform routes bound the engine processes they run."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

from booley.harness.dashboard import web_waveform
from tests.bwave.native_binary import fake_native_binary
from tests.execution_test_support import wait_for
from tests.file_lock_probe import handle_lock_is_held
from tests.harness import test_dashboard_web_waveform as route_tests
from tests.harness.test_dashboard_web_waveform import (
    SCOPE_CHILD,
    SCOPE_TOP,
    _client,
    _info,
    _jump,
    _named,
    _point,
    _scope,
    _window,
)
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


def test_a_newer_window_request_stops_the_older_engine_process(world, tmp_path, monkeypatch):
    fake = _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)

    with _client(world) as client, _hanging(client, world.wt, trace, CAP) as held:
        _settled(fake, held)
        assert len(fake.calls()) == CAP, "engine processes started"
        newer = _window(client, world.wt, trace, view="v0", columns=2)
        # The older request answers only once its hung engine process has exited.
        older = held[0].result(timeout=hang_guard_s())

    assert newer.status_code == 200, newer.text
    assert older.status_code == 409, older.text


def test_engine_cap_answers_429_and_the_snapshot_stays_prompt(world, tmp_path, monkeypatch):
    fake = _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)
    # One more request than the 40 threads that run the routes.
    with _client(world) as client, _hanging(client, world.wt, trace, 41) as held:
        _settled(fake, held)
        assert len(fake.calls()) == CAP, "engine processes started"
        assert {r.result().status_code for r in held if r.done()} == {429}
        assert _info(client, world.wt, trace).status_code == 429
        assert _point(client, world.wt, trace).status_code == 429
        assert _jump(client, world.wt, trace).status_code == 429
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


def test_a_superseded_request_stops_waiting_and_starts_no_engine(world, tmp_path, monkeypatch):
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

    with _client(world) as client, ThreadPoolExecutor(3) as pool:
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


def test_a_listing_past_its_deadline_is_refused(world, tmp_path, monkeypatch):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("list", hang_s=10 * hang_guard_s())
    trace = _named(world.wt)
    monkeypatch.setattr(  # boundary: the listing's deadline (clock); no input shortens 60 s
        web_waveform, "LIST_TIMEOUT_S", scaled(0.5)
    )

    with _client(world) as client:
        response = _info(client, world.wt, trace)

    assert response.status_code == 503, response.text


def test_a_window_query_past_its_deadline_is_stopped_and_frees_its_slot(
    world, tmp_path, monkeypatch
):
    _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)

    with _client(world) as client:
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
    world, tmp_path, monkeypatch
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
    fake.answer("window", "--time=30t:31t", script=_OVERFLOW_WRITE)
    fake.answer("window", "--time=0t:100t", hang_s=10 * hang_guard_s())
    fake.answer("window", "--time=0t:200t", stdout="{}")
    trace = _named(world.wt)

    with _client(world) as client, ThreadPoolExecutor(2) as pool:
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
            oversized_point = _point(client, world.wt, trace, view="v0", tick=30)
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
    assert oversized_point.status_code == 413, oversized_point.text


_OVERFLOW_WRITE = (
    "import sys, time\n"
    "try:\n"
    f"    sys.stdout.buffer.write(b'x' * ({16 * 1024 * 1024 + 1}))\n"
    "    sys.stdout.buffer.flush()\n"
    "except OSError:\n"
    "    pass\n"
)


def _lock_held(path: Path) -> bool:
    with path.open("rb") as handle:
        return handle_lock_is_held(handle)


def test_a_window_query_over_the_output_cap_stops_the_engine_and_frees_its_slot(
    world, tmp_path, monkeypatch
):
    lock_path = tmp_path / "engine.lock"
    overflow = (
        "import fcntl\n"
        f"lock = open({str(lock_path)!r}, 'wb')\n"
        "fcntl.flock(lock.fileno(), fcntl.LOCK_EX)\n"
        f"{_OVERFLOW_WRITE}time.sleep({10 * hang_guard_s()})\n"
    )
    fake = _engine(tmp_path, monkeypatch)
    fake.answer("window", "--columns=3", script=overflow)
    trace = _named(world.wt)

    with _client(world) as client, _hanging(client, world.wt, trace, CAP - 1) as held:
        _settled(fake, held)
        assert len(fake.calls()) == CAP - 1
        oversized = _window(client, world.wt, trace, view="over", columns=3)
        assert oversized.status_code == 413, oversized.text
        assert "16 MiB" in oversized.json()["error"]
        assert lock_path.exists()
        assert not _lock_held(lock_path), "oversized engine process was not terminated and reaped"
        after = _window(client, world.wt, trace, view="after", columns=2)

    assert after.status_code == 200, after.text


def test_a_jump_keeps_the_window_routes_deadline_output_cap_and_supersede(
    world, tmp_path, monkeypatch
):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("seek", "--from=1t", hang_s=10 * hang_guard_s())
    fake.answer("seek", "--from=2t", script=_OVERFLOW_WRITE)
    fake.answer("seek", "--from=3t", stdout="{}")
    trace = _named(world.wt)

    with _client(world) as client, ThreadPoolExecutor(1) as pool:
        older = pool.submit(_jump, client, world.wt, trace, view="a", tick=1)
        try:
            wait_for(
                lambda: len(fake.calls()) >= 1,
                failure="the older jump's engine process did not start",
                timeout_s=hang_guard_s(),
            )
            newer = _jump(client, world.wt, trace, view="a", tick=3)
            older_result = older.result(timeout=hang_guard_s())
        finally:
            if not older.done():
                _jump(client, world.wt, trace, view="a", tick=3)
                older.result(timeout=hang_guard_s())
        oversized = _jump(client, world.wt, trace, view="b", tick=2)
        with monkeypatch.context() as short:
            short.setattr(  # boundary: the window query's deadline (clock); no input shortens 30 s
                web_waveform, "WINDOW_TIMEOUT_S", scaled(0.5)
            )
            late = _jump(client, world.wt, trace, view="c", tick=1)

    assert newer.status_code == 200, newer.text
    assert older_result.status_code == 409, older_result.text
    assert oversized.status_code == 413, oversized.text
    assert "16 MiB" in oversized.json()["error"]
    assert late.status_code == 503, late.text


_STDERR_HOLDER = """
import fcntl, sys, time
from pathlib import Path

here, end = Path(sys.argv[1]), time.monotonic() + float(sys.argv[2])
lock = (here / "holder.lock").open("wb")
fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
(here / "holding").touch()
while not (here / "release").exists() and time.monotonic() < end:
    time.sleep(0.01)
"""


def test_an_oversized_window_returns_413_even_if_a_child_holds_stderr(
    world, tmp_path, monkeypatch
):
    limit = 10 * hang_guard_s()
    holder = [sys.executable, "-c", _STDERR_HOLDER, str(tmp_path), str(limit)]
    overflow = (
        "import subprocess, time\n"
        "from pathlib import Path\n"
        f"subprocess.Popen({holder!r}, stdout=subprocess.DEVNULL)\n"
        f"marker, end = Path({str(tmp_path / 'holding')!r}), time.monotonic() + {hang_guard_s()}\n"
        "while not marker.exists() and time.monotonic() < end:\n    time.sleep(0.01)\n"
        f"{_OVERFLOW_WRITE}time.sleep({limit})\n"
    )
    fake = _engine(tmp_path, monkeypatch)
    fake.answer("window", "--columns=3", script=overflow)
    trace, holder_lock = _named(world.wt), tmp_path / "holder.lock"
    monkeypatch.setattr(  # boundary: the post-kill drain wait (clock); no input shortens 5 s
        web_waveform, "REAP_WAIT_S", scaled(0.2)
    )
    try:
        with _client(world) as client, _hanging(client, world.wt, trace, CAP - 1) as held:
            _settled(fake, held)
            assert len(fake.calls()) == CAP - 1
            oversized = _window(client, world.wt, trace, view="over", columns=3)
            assert oversized.status_code == 413, oversized.text
            assert "16 MiB" in oversized.json()["error"]
            assert _lock_held(holder_lock), "stderr holder should still be alive"
            after = _window(client, world.wt, trace, view="after", columns=2)
    finally:
        (tmp_path / "release").touch()
        if holder_lock.exists():
            wait_for(
                lambda: not _lock_held(holder_lock),
                failure="holder stuck",
                timeout_s=hang_guard_s(),
            )

    assert after.status_code == 200, after.text


def test_scope_route_enforces_load_limits_without_superseding_siblings(
    world, tmp_path, monkeypatch
):
    lock_path = tmp_path / "scope-overflow.lock"
    overflow = (
        f"import fcntl\nlock = open({str(lock_path)!r}, 'wb')\n"
        f"fcntl.flock(lock.fileno(), fcntl.LOCK_EX)\n{_OVERFLOW_WRITE}time.sleep({10 * hang_guard_s()})\n"
    )
    gate, started = tmp_path / "release-siblings", tmp_path / "sib-started"
    sib = (
        f"import sys, time\nfrom pathlib import Path\n"
        f"m, g, end = Path({str(started)!r}), Path({str(gate)!r}), time.monotonic() + {hang_guard_s()}\n"
        f"with m.open('a', encoding='utf-8') as f: f.write('1\\n')\n"
        f"while not g.exists() and time.monotonic() < end: time.sleep(0.01)\n"
        f"sys.stdout.write({json.dumps(SCOPE_CHILD)!r})\n"
    )
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("window", "--columns=1", hang_s=10 * hang_guard_s())
    fake.answer("window", "--columns=2", stdout="{}")
    fake.answer("list", "--children", "--scope=tb.sib1", script=sib)
    fake.answer("list", "--children", "--scope=tb.sib2", script=sib)
    fake.answer("list", "--children", "--scope=tb.slow", hang_s=10 * hang_guard_s())
    fake.answer("list", "--children", "--scope=tb.huge", script=overflow)
    fake.answer("list", "--children", stdout=json.dumps(SCOPE_TOP))
    trace = _named(world.wt)

    with _client(world) as client:
        with _hanging(client, world.wt, trace, CAP) as held:
            _settled(fake, held)
            assert _scope(client, world.wt, trace).status_code == 429
        with ThreadPoolExecutor(2) as pool:
            f1 = pool.submit(_scope, client, world.wt, trace, scope="tb.sib1")
            f2 = pool.submit(_scope, client, world.wt, trace, scope="tb.sib2")
            try:
                wait_for(
                    lambda: started.exists() and len(started.read_text().splitlines()) >= 2,
                    failure="sibling scope queries did not run concurrently",
                    timeout_s=hang_guard_s(),
                )
            finally:
                gate.touch()
            assert [
                f1.result(timeout=hang_guard_s()).status_code,
                f2.result(timeout=hang_guard_s()).status_code,
            ] == [200, 200]
        with monkeypatch.context() as short:
            short.setattr(  # boundary: the scope query's deadline (clock); no input shortens 30 s
                web_waveform, "WINDOW_TIMEOUT_S", scaled(0.5)
            )
            assert _scope(client, world.wt, trace, scope="tb.slow").status_code == 503
        assert _scope(client, world.wt, trace).status_code == 200
        oversized = _scope(client, world.wt, trace, scope="tb.huge")
        assert oversized.status_code == 413 and "16 MiB" in oversized.json()["error"]
        assert lock_path.exists() and not _lock_held(lock_path)
        assert _scope(client, world.wt, trace).status_code == 200
