"""Integration and lifecycle tests for the Dashboard's persistent ``bwave serve`` engine."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from booley.bwave import sessions
from booley.harness.dashboard import web_waveform
from tests.bwave.native_binary import require_native_binary
from tests.harness import test_dashboard_web_waveform as route_tests
from tests.harness.test_dashboard_web import _web

pytestmark = route_tests.pytestmark
world = route_tests.world

_VCD_1 = """\
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! clk $end
$var wire 8 " bus $end
$upscope $end
$enddefinitions $end
#0
0!
b00000000 "
#10
1!
b00001010 "
#20
0!
b11111111 "
"""

_VCD_2 = """\
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! clk $end
$upscope $end
$enddefinitions $end
#0
1!
#50
0!
"""


def _build_fst(binary: Path, vcd_text: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    vcd = dest.with_suffix(".vcd")
    vcd.write_text(vcd_text, encoding="utf-8")
    subprocess.run([str(binary), "build", "-o", str(dest), str(vcd)], check=True)
    vcd.unlink()
    return dest


def _write_fake_serve_binary(tmp_path: Path, name: str, script_body: str) -> str:
    """Write a POSIX executable speaking the framed ``serve`` protocol."""
    py_script = tmp_path / f"{name}.py"
    py_script.write_text(script_body, encoding="utf-8")
    launcher = tmp_path / name
    launcher.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n', encoding="utf-8"
    )
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(launcher)


@pytest.mark.native_bwave
def test_persistent_engine_matches_cold_routes_and_reloads_modified_trace(
    world, tmp_path, monkeypatch
):
    binary = require_native_binary()
    monkeypatch.setenv("BOOLEY_BWAVE_BIN", str(binary))
    trace = _build_fst(binary, _VCD_1, world.wt / "sim" / "trace.fst")
    sessions.register_trace(trace, "a", store=sessions.session_store(world.wt))

    cold_app = _web().create_app(
        world.main, world.booley, proc_root=world.proc, cgroup=world.cgroup
    )
    warm_app = _web().create_app(
        world.main, world.booley, proc_root=world.proc, cgroup=world.cgroup, persistent_engine=True
    )

    with (
        TestClient(cold_app, base_url="http://127.0.0.1:8090") as cold,
        TestClient(warm_app, base_url="http://127.0.0.1:8090") as warm,
    ):
        for path, params in (
            (
                "/api/waveform/info",
                [
                    ("worktree", str(world.wt)),
                    ("trace", str(trace)),
                    ("row", "tb.clk"),
                    ("row", "tb.bus"),
                ],
            ),
            (
                "/api/waveform/window",
                [
                    ("worktree", str(world.wt)),
                    ("trace", str(trace)),
                    ("view", "v1"),
                    ("row", "tb.clk%b"),
                    ("row", "tb.bus%h"),
                    ("ticks", "0:20"),
                    ("columns", "10"),
                ],
            ),
            (
                "/api/waveform/point",
                [
                    ("worktree", str(world.wt)),
                    ("trace", str(trace)),
                    ("view", "v1"),
                    ("row", "tb.clk%b"),
                    ("row", "tb.bus%h"),
                    ("tick", "10"),
                ],
            ),
            (
                "/api/waveform/jump",
                [
                    ("worktree", str(world.wt)),
                    ("trace", str(trace)),
                    ("view", "v1"),
                    ("row", "tb.bus%h"),
                    ("tick", "0"),
                    ("direction", "next"),
                    ("match", "change"),
                ],
            ),
            ("/api/waveform/scope", [("worktree", str(world.wt)), ("trace", str(trace))]),
        ):
            r_cold = cold.get(path, params=params)
            r_warm = warm.get(path, params=params)
            assert r_cold.status_code == 200, r_cold.text
            assert r_warm.status_code == 200, r_warm.text
            assert r_warm.json() == r_cold.json(), path

        # Caller error returns 400 with the same ERROR: prefix as one-shot.
        bad_params = [
            ("worktree", str(world.wt)),
            ("trace", str(trace)),
            ("view", "v1"),
            ("row", "tb.nope%h"),
            ("ticks", "0:20"),
            ("columns", "10"),
        ]
        bad_cold = cold.get("/api/waveform/window", params=bad_params)
        bad_warm = warm.get("/api/waveform/window", params=bad_params)
        assert bad_warm.status_code == 400
        assert bad_warm.json() == bad_cold.json()

        # Replacing the store invalidates the warm cache immediately.
        _build_fst(binary, _VCD_2, trace)
        refreshed = warm.get(
            "/api/waveform/info",
            params=[("worktree", str(world.wt)), ("trace", str(trace)), ("row", "tb.clk")],
        )
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["end_tick"] == 50

        # Non-viable store is rejected with 409 without an extra preflight slot.
        trace.write_bytes(b"not-an-fst")
        corrupt = warm.get(
            "/api/waveform/window",
            params=[
                ("worktree", str(world.wt)),
                ("trace", str(trace)),
                ("view", "v1"),
                ("row", "tb.clk%b"),
                ("ticks", "0:50"),
                ("columns", "10"),
            ],
        )
        assert corrupt.status_code == 409
        _build_fst(binary, _VCD_2, trace)

        # Output cap still returns 413 cleanly.
        monkeypatch.setattr(  # boundary: output size limit
            web_waveform, "MAX_WINDOW_OUTPUT_BYTES", 8
        )
        too_big = warm.get(
            "/api/waveform/window",
            params=[
                ("worktree", str(world.wt)),
                ("trace", str(trace)),
                ("view", "v1"),
                ("row", "tb.clk%b"),
                ("ticks", "0:50"),
                ("columns", "10"),
            ],
        )
        assert too_big.status_code == 413


_FAKE_SERVE_BODY = """\
import json, os, sys, time
from pathlib import Path

if sys.argv[1:] != ["serve"]:
    sys.stderr.write("error: unrecognized subcommand\\n")
    raise SystemExit(2)

for raw in sys.stdin:
    req = json.loads(raw)
    if "started_file" in req:
        Path(req["started_file"]).write_text(str(os.getpid()), encoding="utf-8")
    if "wait_file" in req:
        while not Path(req["wait_file"]).exists():
            time.sleep(0.01)
    if req.get("sleep_s"):
        time.sleep(req["sleep_s"])
    if req.get("crash_stderr"):
        sys.stderr.write(req["crash_stderr"] + "\\n")
        sys.stderr.flush()
        os._exit(1)
    if req.get("err_code") is not None:
        sys.stdout.buffer.write(
            f"ERR {req['err_code']} {req.get('err_msg', 'failed')}\\n".encode("utf-8")
        )
        sys.stdout.buffer.flush()
        continue
    if req.get("raw_line") is not None:
        sys.stdout.buffer.write((req["raw_line"] + "\\n").encode("utf-8"))
        sys.stdout.buffer.flush()
        if req.get("hang_after"):
            time.sleep(req["hang_after"])
        continue
    if req.get("raw_bytes") is not None:
        sys.stdout.buffer.write(req["raw_bytes"].encode("utf-8"))
        sys.stdout.buffer.flush()
        continue
    if req.get("op") == "info":
        if Path(req["store"]).read_bytes() == b"bad":
            sys.stdout.buffer.write(b"ERR 3 malformed\\n")
            sys.stdout.buffer.flush()
            continue
        payload = json.dumps(
            {
                "time_unit": "1ns",
                "end_tick": 20,
                "rows": [{"name": r, "width": 1} for r in req["rows"]],
            }
        ).encode("utf-8")
    elif req.get("op") == "window":
        if any("nope" in s for s in req["signals"]):
            sys.stdout.buffer.write(b"ERR 2 no such signal\\n")
            sys.stdout.buffer.flush()
            continue
        payload = json.dumps(
            {
                "start": 0,
                "end": 20,
                "columns": req["columns"],
                "rows": [
                    {
                        "name": "tb.clk",
                        "width": 1,
                        "initial": {"bits": "0", "value": "0"},
                        "changes": [],
                    }
                ],
            }
        ).encode("utf-8")
    elif req.get("op") == "seek":
        payload = json.dumps(
            {
                "name": "tb.clk",
                "width": 1,
                "from": 0,
                "direction": req["direction"],
                "match": req["match"],
                "change": None,
            }
        ).encode("utf-8")
    elif req.get("op") == "scope":
        payload = json.dumps({"scope": req["scope"], "scopes": [], "signals": []}).encode("utf-8")
    else:
        payload = json.dumps({"pid": os.getpid(), "tag": req.get("tag")}).encode("utf-8")
    sys.stdout.buffer.write(f"OK {len(payload)}\\n".encode("utf-8") + payload + b"\\n")
    sys.stdout.buffer.flush()
"""


def _wait_file(path: Path, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not path.exists():
        assert time.monotonic() < deadline, f"timed out waiting for {path}"
        time.sleep(0.01)


def _run_expecting_refused(
    queries: web_waveform.EngineQueries,
    binary: str,
    payload: dict[str, object],
    *,
    view: str,
    errors: list[web_waveform.WaveformRefusedError],
) -> None:
    try:
        queries.serve_request(binary, payload, timeout_s=5.0, view=view)
    except web_waveform.WaveformRefusedError as exc:
        errors.append(exc)


def test_persistent_worker_supersede_preserves_warm_worker_and_kills_stuck(tmp_path):
    binary = _write_fake_serve_binary(tmp_path, "fake-serve", _FAKE_SERVE_BODY)
    queries = web_waveform.EngineQueries(persistent=True)
    try:
        r0 = queries.serve_request(binary, {"tag": "warm"}, timeout_s=5.0, view="window:v1")
        assert r0 is not None
        warm_pid = json.loads(r0.stdout)["pid"]

        # Fast supersede: old finishes inside grace -> 409, new reuses the same warm worker PID.
        started, gate = tmp_path / "fast.started", tmp_path / "fast.go"
        errors: list[web_waveform.WaveformRefusedError] = []
        t = threading.Thread(
            target=_run_expecting_refused,
            args=(queries, binary, {"started_file": str(started), "wait_file": str(gate)}),
            kwargs={"view": "window:v1", "errors": errors},
        )
        t.start()
        _wait_file(started)
        release = threading.Timer(0.03, lambda: gate.write_text("go", encoding="utf-8"))
        release.start()
        r_new = queries.serve_request(binary, {"tag": "new"}, timeout_s=5.0, view="window:v1")
        t.join(timeout=5.0)
        release.cancel()
        assert r_new is not None and json.loads(r_new.stdout)["pid"] == warm_pid
        assert len(errors) == 1 and errors[0].status == 409

        # Stuck supersede: old hangs past grace -> killed (409), new spawns a fresh worker PID.
        stuck_started, never = tmp_path / "stuck.started", tmp_path / "stuck.never"
        stuck_errors: list[web_waveform.WaveformRefusedError] = []
        t2 = threading.Thread(
            target=_run_expecting_refused,
            args=(queries, binary, {"started_file": str(stuck_started), "wait_file": str(never)}),
            kwargs={"view": "window:v1", "errors": stuck_errors},
        )
        t2.start()
        _wait_file(stuck_started)
        r_fresh = queries.serve_request(binary, {"tag": "fresh"}, timeout_s=5.0, view="window:v1")
        t2.join(timeout=5.0)
        assert r_fresh is not None and json.loads(r_fresh.stdout)["pid"] != warm_pid
        assert len(stuck_errors) == 1 and stuck_errors[0].status == 409
    finally:
        queries.close()


def test_persistent_worker_cap_429_and_supersede_under_full_load(tmp_path):
    binary = _write_fake_serve_binary(tmp_path, "fake-serve", _FAKE_SERVE_BODY)
    queries = web_waveform.EngineQueries(persistent=True)
    try:
        gates = [tmp_path / f"g{i}" for i in range(web_waveform.ENGINE_CAP)]
        started = [tmp_path / f"s{i}" for i in range(web_waveform.ENGINE_CAP)]
        with ThreadPoolExecutor(max_workers=web_waveform.ENGINE_CAP) as pool:
            futs = [
                pool.submit(
                    queries.serve_request,
                    binary,
                    {"started_file": str(started[i]), "wait_file": str(gates[i])},
                    timeout_s=5.0,
                    view=f"window:v{i}",
                )
                for i in range(web_waveform.ENGINE_CAP)
            ]
            for s in started:
                _wait_file(s)
            with pytest.raises(web_waveform.WaveformRefusedError) as over_cap:
                queries.serve_request(binary, {"tag": "extra"}, timeout_s=5.0, view="window:extra")
            assert over_cap.value.status == 429
            gates[0].write_text("go", encoding="utf-8")
            sup = queries.serve_request(binary, {"tag": "sup0"}, timeout_s=5.0, view="window:v0")
            assert sup is not None
            for g in gates[1:]:
                g.write_text("go", encoding="utf-8")
            for fut in futs[1:]:
                assert fut.result() is not None
    finally:
        queries.close()


def test_persistent_worker_timeout_crash_stderr_and_unsupported_detection(tmp_path):
    binary = _write_fake_serve_binary(tmp_path, "fake-serve", _FAKE_SERVE_BODY)
    queries = web_waveform.EngineQueries(persistent=True)
    try:
        with pytest.raises(web_waveform.WaveformRefusedError) as timed_out:
            queries.serve_request(binary, {"sleep_s": 5.0}, timeout_s=0.1, view="window:t")
        assert timed_out.value.status == 503
        assert queries.serve_request(binary, {"tag": "ok"}, timeout_s=5.0, view="window:t")

        fresh_queries = web_waveform.EngineQueries(persistent=True)
        try:
            with pytest.raises(web_waveform.WaveformRefusedError) as crashed:
                fresh_queries.serve_request(
                    binary, {"crash_stderr": "simulated panic boom"}, timeout_s=5.0
                )
            assert crashed.value.status == 500
            assert "simulated panic boom" in str(crashed.value)
            assert fresh_queries.can_serve(binary)
        finally:
            fresh_queries.close()

        old_bin = _write_fake_serve_binary(
            tmp_path,
            "old-bwave",
            "import sys; sys.stderr.write(\"error: unrecognized subcommand 'serve'\\n\"); raise SystemExit(2)\n",
        )
        assert queries.serve_request(old_bin, {"tag": "x"}, timeout_s=5.0) is None
        assert not queries.can_serve(old_bin)
    finally:
        queries.close()


def test_persistent_worker_close_reaps_in_flight_worker_on_release(tmp_path):
    binary = _write_fake_serve_binary(tmp_path, "fake-serve", _FAKE_SERVE_BODY)
    queries = web_waveform.EngineQueries(persistent=True)
    close_started, close_gate = tmp_path / "close.started", tmp_path / "close.go"
    worker_pid: list[int] = []

    def _in_flight() -> None:
        reply = queries.serve_request(
            binary,
            {"started_file": str(close_started), "wait_file": str(close_gate)},
            timeout_s=5.0,
        )
        assert reply is not None
        worker_pid.append(json.loads(reply.stdout)["pid"])

    t = threading.Thread(target=_in_flight)
    t.start()
    _wait_file(close_started)
    queries.close()
    close_gate.write_text("go", encoding="utf-8")
    t.join(timeout=5.0)
    assert len(worker_pid) == 1 and queries._idle_workers == []
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(worker_pid[0], 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        pytest.fail(f"worker pid {worker_pid[0]} remained alive after close()")


def _wait_pid_gone(pid: int, timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.02)
    pytest.fail(f"worker pid {pid} remained alive after {timeout_s} s")


def test_persistent_worker_repeated_supersedes_do_not_extend_grace(tmp_path):
    binary = _write_fake_serve_binary(tmp_path, "fake-serve", _FAKE_SERVE_BODY)
    queries = web_waveform.EngineQueries(persistent=True)
    try:
        started, never = tmp_path / "rep.started", tmp_path / "rep.never"
        errors: list[web_waveform.WaveformRefusedError] = []
        stuck = threading.Thread(
            target=_run_expecting_refused,
            args=(queries, binary, {"started_file": str(started), "wait_file": str(never)}),
            kwargs={"view": "window:rep", "errors": errors},
        )
        stuck.start()
        _wait_file(started)
        stuck_pid = int(started.read_text(encoding="utf-8"))

        # Send repeated supersedes faster than the 0.25 s grace window.
        # The stuck worker must still die at ~first_superseded + grace, not keep resetting.
        t0 = time.monotonic()
        threads: list[threading.Thread] = []
        for i in range(6):
            th = threading.Thread(
                target=_run_expecting_refused,
                args=(queries, binary, {"tag": f"r{i}"}),
                kwargs={"view": "window:rep", "errors": errors},
            )
            th.start()
            threads.append(th)
            time.sleep(0.08)
        stuck.join(timeout=2.0)
        elapsed = time.monotonic() - t0
        for th in threads:
            th.join(timeout=2.0)
        assert not stuck.is_alive()
        assert elapsed < 1.5, f"repeated supersedes delayed kill ({elapsed:.2f} s)"
        _wait_pid_gone(stuck_pid)
    finally:
        queries.close()


def test_persistent_worker_idle_ttl_reaps_without_further_requests(tmp_path, monkeypatch):
    monkeypatch.setattr(  # boundary: idle worker expiry clock
        web_waveform, "IDLE_WORKER_TTL_S", 0.15
    )
    binary = _write_fake_serve_binary(tmp_path, "fake-serve", _FAKE_SERVE_BODY)
    queries = web_waveform.EngineQueries(persistent=True)
    try:
        reply = queries.serve_request(binary, {"tag": "idle"}, timeout_s=5.0)
        assert reply is not None
        pid = json.loads(reply.stdout)["pid"]
        # With zero subsequent requests, the reaper timer must exit the idle worker.
        _wait_pid_gone(pid, timeout_s=2.0)
        assert queries._idle_workers == []
    finally:
        queries.close()


def test_persistent_routes_and_error_mapping_with_fake_serve(world, tmp_path, monkeypatch):
    binary = _write_fake_serve_binary(tmp_path, "fake-serve", _FAKE_SERVE_BODY)
    monkeypatch.setenv("BOOLEY_BWAVE_BIN", binary)
    trace = world.wt / "sim" / "trace.fst"
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_bytes(b"ok")
    sessions.register_trace(trace, "a", store=sessions.session_store(world.wt))
    app = _web().create_app(
        world.main, world.booley, proc_root=world.proc, cgroup=world.cgroup, persistent_engine=True
    )
    with TestClient(app, base_url="http://127.0.0.1:8090") as client:
        info = client.get(
            "/api/waveform/info",
            params=[("worktree", str(world.wt)), ("trace", str(trace)), ("row", "tb.clk")],
        )
        assert info.status_code == 200 and info.json()["end_tick"] == 20
        win = client.get(
            "/api/waveform/window",
            params=[
                ("worktree", str(world.wt)),
                ("trace", str(trace)),
                ("view", "v1"),
                ("row", "tb.clk%b"),
                ("ticks", "0:20"),
                ("columns", "10"),
            ],
        )
        assert win.status_code == 200
        pt = client.get(
            "/api/waveform/point",
            params=[
                ("worktree", str(world.wt)),
                ("trace", str(trace)),
                ("view", "v1"),
                ("row", "tb.clk%b"),
                ("tick", "0"),
            ],
        )
        assert pt.status_code == 200
        jmp = client.get(
            "/api/waveform/jump",
            params=[
                ("worktree", str(world.wt)),
                ("trace", str(trace)),
                ("view", "v1"),
                ("row", "tb.clk%b"),
                ("tick", "0"),
                ("direction", "next"),
            ],
        )
        assert jmp.status_code == 200
        scp = client.get(
            "/api/waveform/scope", params=[("worktree", str(world.wt)), ("trace", str(trace))]
        )
        assert scp.status_code == 200
        bad = client.get(
            "/api/waveform/window",
            params=[
                ("worktree", str(world.wt)),
                ("trace", str(trace)),
                ("view", "v1"),
                ("row", "tb.nope%b"),
                ("ticks", "0:20"),
                ("columns", "10"),
            ],
        )
        assert bad.status_code == 400 and "ERROR: no such signal" in bad.json()["error"]
        trace.write_bytes(b"bad")
        unusable = client.get(
            "/api/waveform/info",
            params=[("worktree", str(world.wt)), ("trace", str(trace)), ("row", "tb.clk")],
        )
        assert unusable.status_code == 409
        trace.write_bytes(b"ok")
        monkeypatch.setattr(  # boundary: output size limit
            web_waveform, "MAX_WINDOW_OUTPUT_BYTES", 8
        )
        too_big = client.get(
            "/api/waveform/window",
            params=[
                ("worktree", str(world.wt)),
                ("trace", str(trace)),
                ("view", "v1"),
                ("row", "tb.clk%b"),
                ("ticks", "0:20"),
                ("columns", "10"),
            ],
        )
        assert too_big.status_code == 413


def test_serve_worker_framing_errors_stderr_tail_and_payload_timeout(tmp_path):
    from booley.harness.dashboard.waveform_worker import ServeWorker, WorkerClosedError

    binary = _write_fake_serve_binary(tmp_path, "fake-serve", _FAKE_SERVE_BODY)

    # Malformed header raises WorkerClosedError.
    w1 = ServeWorker(binary)
    try:
        with pytest.raises(WorkerClosedError, match="malformed worker header"):
            w1.request({"raw_line": "BOGUS"}, timeout_s=2.0)
    finally:
        w1.close()

    # Missing trailing newline raises WorkerClosedError.
    w2 = ServeWorker(binary)
    try:
        with pytest.raises(WorkerClosedError, match="missing trailing newline"):
            w2.request({"raw_bytes": "OK 2\nab!"}, timeout_s=2.0)
    finally:
        w2.close()

    # Header arrives, payload hangs past deadline -> timed_out=True.
    w3 = ServeWorker(binary)
    try:
        reply = w3.request({"raw_line": "OK 10", "hang_after": 5.0}, timeout_s=0.1)
        assert reply.timed_out
    finally:
        w3.close()

    # Over-4 KiB stderr is truncated to the tail in WorkerClosedError.
    w4 = ServeWorker(binary)
    try:
        with pytest.raises(WorkerClosedError) as exc_info:
            w4.request({"crash_stderr": ("x" * 5000) + "END_MARKER"}, timeout_s=2.0)
        assert "END_MARKER" in str(exc_info.value)
        assert len(exc_info.value.stderr) <= 4096
    finally:
        w4.close()
