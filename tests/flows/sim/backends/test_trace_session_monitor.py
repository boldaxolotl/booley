"""Unit tests for TraceSession.start_monitor's stall-kill escalation.

Uses long-sleeping python subprocesses as stand-ins for sim_proc and
bwave_proc, so the test runs cross-platform without needing iverilog,
verilator, or bwave on PATH.  Every test that starts a monitor stops it with
``stop_monitor``, bounded where a kill may be in flight, so no monitor thread
outlives the test.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Protocol

import pytest
from tests.bwave.native_binary import fake_native_binary
from tests.conftest import MINIMAL_FST_BYTES
from tests.time_budget import hang_guard_s, scaled

from booley.bwave.waveform_store import ConversionAttempt, ConversionResult, inspect_store
from booley.flows.sim.trace_session import TraceSession
from booley.runtime import platform_paths, process_group

#: Bound on one stall kill, from monitor start to every process dead: ``stop_monitor``'s
#: docstring puts the kill path at about 30 s on Windows (about 10 s on POSIX). Kept below
#: the per-test limit so a kill that never happens fails as an assertion.
_MONITOR_KILL_DEADLINE_S = scaled(40)
#: Bound on the ``finally`` stop. Cleanup runs after the test body, which may already have
#: spent its deadline: a short bound keeps a hung kill inside the per-test limit, so the
#: body's assertion message survives instead of an unattributed worker timeout.
_CLEANUP_STOP_S = scaled(5)
#: Sleeper lifetime: far beyond every deadline here, so a sleeper can only die early
#: by being killed. (A 30 s sleeper would exit on its own inside a 40 s deadline and
#: turn a missing kill into a pass.)
_SLEEPER_LIFETIME_S = 600
#: Extra time the AC1 test adds to the tree-kill, so the kill finishes well past the
#: 5 s window the old fixed wait allowed.
_SLOW_TREE_KILL_S = 5.0


def _spawn_sleeper() -> subprocess.Popen:
    """Spawn a Python subprocess that sleeps for ``_SLEEPER_LIFETIME_S`` — long
    enough to outlast any wait here, so the only way it exits is if the monitor
    kills it.

    Spawned in its *own* process group (as real sim/bwave procs are) so that the monitor's
    kill_process_tree → killpg targets only this child. Without it, the
    sleeper shares pytest's group and the SIGTERM takes the test runner down
    with it.
    """
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({_SLEEPER_LIFETIME_S})"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **process_group.new_group_kwargs(),
    )


def _spawn_orphaning_launcher() -> subprocess.Popen:
    """An exited launcher that left a sleeper on its stdout, in its own group (POSIX)."""
    sleeper = f"[sys.executable, '-c', 'import time; time.sleep({_SLEEPER_LIFETIME_S})']"
    command = [sys.executable, "-c", f"import subprocess, sys; subprocess.Popen({sleeper})"]
    launcher = subprocess.Popen(
        command, stdout=subprocess.PIPE, **process_group.new_group_kwargs()
    )
    launcher.wait(timeout=hang_guard_s())
    return launcher


class _Killable(Protocol):
    """What the kill wait needs from a process or stream: an id and ``poll()``."""

    @property
    def pid(self) -> int: ...

    def poll(self) -> object: ...


def _poll_until(predicate: Callable[[], bool], deadline: float) -> bool:
    """Evaluate ``predicate`` at least once, then every 50 ms until true or ``deadline``.

    ``deadline`` is an absolute ``time.monotonic()`` value. Returns the last result.
    """
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _stop_monitor_within(session: TraceSession, timeout_s: float) -> bool:
    """Run ``session.stop_monitor`` on a helper thread; True if it returned in time.

    ``stop_monitor`` joins an in-flight stall kill without a bound, so a kill that
    never ends would hang the test. The helper thread is a daemon: a stuck join
    cannot keep the interpreter alive.
    """
    helper = threading.Thread(target=session.stop_monitor, daemon=True)
    helper.start()
    helper.join(timeout=max(0.0, timeout_s))
    return not helper.is_alive()


def _await_monitor_kill(
    session: TraceSession,
    *killed: _Killable,
    reported: Callable[[], bool] | None = None,
    deadline_s: float = _MONITOR_KILL_DEADLINE_S,
) -> None:
    """Wait in event order for the monitor's kill, one deadline over all steps.

    1. the monitor reports the kill (default: ``session.stall_killed``);
    2. ``stop_monitor`` returns, which joins the in-flight kill work;
    3. every process in ``killed`` is dead.

    Raises ``AssertionError`` naming the step that missed the deadline.
    """
    deadline = time.monotonic() + deadline_s
    is_reported = reported if reported is not None else (lambda: session.stall_killed)
    assert _poll_until(is_reported, deadline), "the monitor never reported a stall kill"
    assert _stop_monitor_within(session, deadline - time.monotonic()), (
        "stop_monitor did not return: the stall kill outlived its bound"
    )
    for proc in killed:
        assert _poll_until(lambda proc=proc: proc.poll() is not None, deadline), (
            f"pid {proc.pid} survived the stall kill"
        )


def _declared_stream_stalled_recorded(session: TraceSession) -> bool:
    """True once the manifest records a ``declared_stream_stalled`` event.

    A missing manifest means "not yet": ``TraceSession`` keeps its status in memory
    until the first write, and the spare-simulator path writes first at that event.
    The write is an atomic replace, so a present file is always complete JSON.
    """
    try:
        manifest = json.loads(session.manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    return any(event.get("kind") == "declared_stream_stalled" for event in manifest["events"])


def _kill_all(*procs: subprocess.Popen) -> None:
    """Kill and reap every process still running (test cleanup)."""
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=hang_guard_s())


class _StreamStub:
    def __init__(self, process: subprocess.Popen, store_path) -> None:
        self._process = process
        self.store_path = store_path
        self.pid = process.pid

    def poll(self):
        return self._process.poll()

    def kill(self):
        return self._process.kill()

    def progress_size(self) -> int:
        return self.store_path.stat().st_size if self.store_path.exists() else 0

    def stderr_tail(self, _limit: int = 4000) -> str:
        return ""


class _AliveStub:
    """A process or stream that stays alive and never grows."""

    pid = 4242
    store_path = None  # read by the stall-window log line

    def poll(self) -> None:
        return None

    def progress_size(self) -> int:
        return 0

    def stderr_tail(self, _limit: int = 4000) -> str:
        return ""

    def kill(self) -> None:
        pass


class TestStallKill:
    """The monitor must kill sim+bwave when .bwave never grows."""

    def test_kills_after_stall_threshold(self, tmp_path, monkeypatch):
        # The tree-kill is slowed past the old fixed 5 s window: the wait must follow
        # the monitor's kill, not a guess at how long the kill takes.
        real_kill_process_tree = platform_paths.kill_process_tree

        def slow_kill_process_tree(proc):
            time.sleep(_SLOW_TREE_KILL_S)
            real_kill_process_tree(proc)

        monkeypatch.setattr(
            "booley.runtime.platform_paths.kill_process_tree", slow_kill_process_tree
        )
        # .bwave file is never created → size stays at 0 forever
        ts = TraceSession(work_dir=tmp_path)
        sim_proc = _spawn_sleeper()
        bwave_proc = _spawn_sleeper()
        try:
            ts.start_monitor(
                _StreamStub(bwave_proc, ts.bwave_path),
                sim_proc,
                stall_timeout=scaled(0.2),
                poll_interval=0.05,
                kill_after_stalls=2,
            )
            _await_monitor_kill(
                ts, sim_proc, bwave_proc, deadline_s=_MONITOR_KILL_DEADLINE_S + _SLOW_TREE_KILL_S
            )
            assert ts.stall_killed is True
            assert ts.stall_message is not None
            assert "stalled" in ts.stall_message
            text = (tmp_path / "trace_incident.txt").read_text(encoding="utf-8")
            assert "bwave trace pipeline stalled" in text
            assert "cache_dir:" in text
            assert "processes:" in text
        finally:
            _kill_all(sim_proc, bwave_proc)
            _stop_monitor_within(ts, _CLEANUP_STOP_S)

    @pytest.mark.skipif(os.name != "posix", reason="select on a pipe needs POSIX")
    def test_kills_a_descendant_that_outlived_the_simulator_launcher(self, tmp_path):
        ts = TraceSession(work_dir=tmp_path)
        launcher, bwave = _spawn_orphaning_launcher(), _spawn_sleeper()
        stream = _StreamStub(bwave, ts.bwave_path)
        try:
            ts.start_monitor(
                stream, launcher, stall_timeout=0.2, poll_interval=0.05, kill_after_stalls=2
            )
            _await_monitor_kill(ts, bwave)
            # Nothing is ever written, so a readable stdout is end of file: the sleeper died.
            closed = select.select([launcher.stdout], [], [], hang_guard_s())[0]
            assert closed, "the descendant survived the stall kill"
        finally:
            platform_paths.kill_process_tree(launcher)
            _kill_all(bwave)
            _stop_monitor_within(ts, _CLEANUP_STOP_S)
            launcher.stdout.close()

    def test_stall_kill_wait_fails_when_the_tree_survives(self, tmp_path, monkeypatch):
        # The monitor reports the kill but never kills the process tree: the wait
        # must fail instead of passing on the report alone.
        monkeypatch.setattr("booley.runtime.platform_paths.kill_process_tree", lambda _proc: None)
        ts = TraceSession(work_dir=tmp_path)
        sim_proc = _spawn_sleeper()
        bwave_proc = _spawn_sleeper()
        try:
            ts.start_monitor(
                _StreamStub(bwave_proc, ts.bwave_path),
                sim_proc,
                stall_timeout=scaled(0.2),
                poll_interval=0.05,
                kill_after_stalls=2,
            )
            assert _poll_until(
                lambda: ts.stall_killed, time.monotonic() + _MONITOR_KILL_DEADLINE_S
            )
            # Join here so only the liveness step spends the short budget below.
            assert _stop_monitor_within(ts, _MONITOR_KILL_DEADLINE_S)
            with pytest.raises(AssertionError, match="survived the stall kill"):
                _await_monitor_kill(ts, sim_proc, deadline_s=scaled(1))
        finally:
            _kill_all(sim_proc, bwave_proc)
            _stop_monitor_within(ts, _CLEANUP_STOP_S)

    def test_natural_exit_during_incident_io_is_not_claimed_as_a_stall_kill(
        self, tmp_path, monkeypatch
    ):
        class Proc:
            pid = 4_194_305  # above the kernel's PID limit
            exited = False

            def poll(self):
                return 0 if self.exited else None

        class Stream:
            pid = 456

            def kill(self):
                raise AssertionError("completed pipeline must not be killed")

        proc = Proc()
        session = TraceSession(tmp_path)

        def finish_during_incident(*_args, **_kwargs):
            proc.exited = True
            return tmp_path / "incident.json"

        monkeypatch.setattr(session, "write_incident", finish_during_incident)
        monkeypatch.setattr(
            "booley.runtime.platform_paths.kill_process_tree",
            lambda _proc: pytest.fail("completed process must not be tree-killed"),
        )

        # Private seam: the race needs the process to exit inside incident I/O at the kill
        # decision, which `start_monitor` cannot schedule.
        session._kill_stalled_pipeline(0, 30.0, proc, Stream())

        assert session.stall_killed is False
        assert session.stall_message is None

    def test_stop_wakes_an_idle_monitor_at_once(self, tmp_path):
        """AC2: stopping does not wait out the poll interval."""
        session = TraceSession(tmp_path)
        monitors: list[threading.Thread] = []
        # Private seam: the thread that `start_monitor` spawns is not exposed, so the test
        # wraps `_monitor_stalls` to hold it.
        real_monitor = session._monitor_stalls

        def recording_monitor(*args):
            monitors.append(threading.current_thread())
            real_monitor(*args)

        session._monitor_stalls = recording_monitor  # type: ignore[method-assign]
        session.start_monitor(_AliveStub(), _AliveStub(), stall_timeout=30.0, poll_interval=30.0)
        try:
            # Wait until the monitor thread is running.
            deadline = time.monotonic() + hang_guard_s()
            while not monitors and time.monotonic() < deadline:
                time.sleep(0.01)
            assert len(monitors) == 1
            started = time.monotonic()
            session.stop_monitor()
            elapsed = time.monotonic() - started
        finally:
            session.stop_monitor()
        assert elapsed < scaled(5)
        assert not monitors[0].is_alive()
        session.stop_monitor()  # idempotent

    def test_stop_without_a_started_monitor_does_nothing(self, tmp_path):
        TraceSession(tmp_path).stop_monitor()

    def test_stop_waits_for_an_in_flight_stall_kill(self, tmp_path, monkeypatch):
        """A stop that arrives during a stall kill returns only after that kill finished."""
        session = TraceSession(tmp_path)
        entered, release = threading.Event(), threading.Event()
        events: list[str] = []
        sim, bwave = _AliveStub(), _AliveStub()

        def blocked_incident(*_args, **_kwargs):
            entered.set()
            release.wait(timeout=hang_guard_s())
            return tmp_path / "incident.txt"

        monkeypatch.setattr(session, "write_incident", blocked_incident)
        monkeypatch.setattr(
            "booley.runtime.platform_paths.kill_process_tree",
            lambda _proc: events.append("tree_kill"),
        )
        bwave.kill = lambda: events.append("bwave_kill")  # type: ignore[method-assign]
        snapshot: dict[str, bool] = {}
        monitors: list[threading.Thread] = []
        # Private seam: the thread that `start_monitor` spawns is not exposed, so the test
        # wraps `_monitor_stalls` to hold it.
        real_monitor = session._monitor_stalls

        def recording_monitor(*args):
            monitors.append(threading.current_thread())
            real_monitor(*args)

        session._monitor_stalls = recording_monitor  # type: ignore[method-assign]

        def stop_and_snapshot() -> None:
            session.stop_monitor()
            snapshot["killed"] = "bwave_kill" in events
            snapshot["monitor_alive"] = monitors[0].is_alive()

        helper = threading.Thread(target=stop_and_snapshot)
        try:
            session.start_monitor(
                bwave, sim, stall_timeout=0.0, poll_interval=0.01, kill_after_stalls=1
            )
            assert entered.wait(timeout=hang_guard_s()), "the stall kill never started"
            helper.start()
            # A bounded join would have returned by now.
            helper.join(timeout=2.0)
            assert helper.is_alive(), "stop_monitor returned while the stall kill was in flight"
        finally:
            release.set()
            if helper.ident is not None:
                helper.join(timeout=hang_guard_s())
            session.stop_monitor()
        assert not helper.is_alive()
        assert snapshot == {"killed": True, "monitor_alive": False}
        assert events == ["tree_kill", "bwave_kill"]
        assert session.stall_killed is True


_posix_only = pytest.mark.skipif(os.name != "posix", reason="named pipes need POSIX")


def _declared_stream(tmp_path):
    from booley.bwave.waveform_store import start_streaming_conversion

    conversion = start_streaming_conversion(
        tmp_path / "pipe.vcd",
        tmp_path / "out.fst",
        stderr_path=tmp_path / "out.stderr",
        replace_existing=False,
    )
    assert conversion is not None
    return conversion


@_posix_only
def test_spare_simulator_monitor_ignores_idle_pipe(tmp_path, monkeypatch):
    """No unread bytes means no stall, however long the converter sits idle."""
    fake_native_binary(tmp_path / "bwave", monkeypatch).answer("build", hang_s=hang_guard_s())
    conversion = _declared_stream(tmp_path)
    sim_proc = _spawn_sleeper()
    session = TraceSession(tmp_path / "work")
    threads_before = set(threading.enumerate())
    try:
        session.start_monitor(
            conversion,
            sim_proc,
            stall_timeout=0.1,
            poll_interval=0.05,
            kill_after_stalls=2,
            spare_simulator=True,
        )
        monitors = [t for t in threading.enumerate() if t not in threads_before]
        assert monitors, "start_monitor spawned no thread"
        time.sleep(1.0)  # ten stall windows with nothing written
        assert conversion.poll() is None
        assert sim_proc.poll() is None
        sim_proc.kill()
        sim_proc.wait(timeout=hang_guard_s())
        # The monitor ends by itself once the simulator is gone, before any stop request.
        for monitor in monitors:
            monitor.join(timeout=hang_guard_s())
        assert not any(monitor.is_alive() for monitor in monitors)
    finally:
        _kill_all(sim_proc)
        session.stop_monitor()
        conversion.kill()
        conversion.finish(timeout_s=hang_guard_s())


@_posix_only
@pytest.mark.parametrize(
    "spawn", [_spawn_sleeper, _spawn_orphaning_launcher], ids=["leader-alive", "launcher-exited"]
)
def test_spare_simulator_monitor_kills_only_stalled_converter(tmp_path, monkeypatch, spawn):
    """A converter that stopped reading is killed; the blocked writer is then drained."""
    fake_native_binary(tmp_path / "bwave", monkeypatch).answer("build", hang_s=hang_guard_s())
    conversion = _declared_stream(tmp_path)
    sim_proc = spawn()
    session = TraceSession(tmp_path / "work")

    def write_a_megabyte() -> None:
        descriptor = os.open(str(tmp_path / "pipe.vcd"), os.O_WRONLY)
        try:
            os.write(descriptor, b"x" * (1 << 20))
        finally:
            os.close(descriptor)

    writer = threading.Thread(target=write_a_megabyte, daemon=True)
    try:
        writer.start()
        session.start_monitor(
            conversion,
            sim_proc,
            stall_timeout=scaled(0.1),
            poll_interval=0.05,
            kill_after_stalls=2,
            spare_simulator=True,
        )
        _await_monitor_kill(
            session, conversion, reported=lambda: _declared_stream_stalled_recorded(session)
        )
        writer.join(timeout=_MONITOR_KILL_DEADLINE_S)
        assert not writer.is_alive(), "the writer must be drained, not left blocked"
        assert process_group.owned_tree_running(sim_proc), "the simulator was not spared"
        assert session.stall_killed is False
    finally:
        platform_paths.kill_process_tree(sim_proc)
        if sim_proc.stdout is not None:
            sim_proc.stdout.close()
        _stop_monitor_within(session, _CLEANUP_STOP_S)
        conversion.kill()
        conversion.finish(timeout_s=hang_guard_s())


class TestTraceStatusManifest:
    @pytest.mark.parametrize(
        ("data", "scope", "usable", "top_scope", "signal_count", "reason", "total_ticks"),
        [
            (
                {
                    "scope_prefix": "tb.dut",
                    "root_scopes": ["tb"],
                    "signal_count": 42,
                    "total_ticks": 900,
                },
                "",
                True,
                "tb.dut",
                42,
                "",
                900,
            ),
            # Cocotb/Verilator exposes $rootio beside the DUT, so no common prefix exists.
            (
                {
                    "scope_prefix": "",
                    "root_scopes": ["$rootio", "uart16550"],
                    "signal_count": 148,
                    "total_ticks": 1705,
                },
                "",
                True,
                "$rootio, uart16550",
                148,
                "",
                1705,
            ),
            (
                {
                    "scope_prefix": "other_dut",
                    "root_scopes": ["other_dut"],
                    "signal_count": 12,
                    "total_ticks": 20,
                },
                "uart16550",
                False,
                None,
                None,
                "expected DUT scope 'uart16550'",
                None,
            ),
        ],
        ids=["metadata", "multiple-root-scopes", "different-dut-scope"],
    )
    def test_inspection_of_a_queryable_trace(
        self,
        tmp_path,
        monkeypatch,
        data,
        scope,
        usable,
        top_scope,
        signal_count,
        reason,
        total_ticks,
    ):
        trace = tmp_path / "trace.fst"
        trace.write_bytes(MINIMAL_FST_BYTES)
        monkeypatch.setattr(
            "booley.bwave.waveform_store.native_bwave_binary", lambda: "/bin/bwave"
        )
        stdout = json.dumps({"data": {**data, "signals": [{"name": "clk"}]}})
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, stdout=stdout, stderr=""),
        )

        inspection = TraceSession(tmp_path, trace_scope=scope).inspect(trace)

        assert inspection.usable is usable
        assert reason in (inspection.failure_reason or "")
        if usable:
            assert inspection.artifact is not None
            assert inspection.artifact.top_scope == top_scope
            assert inspection.artifact.signal_count == signal_count
            status = json.loads((tmp_path / "trace_status.json").read_text(encoding="utf-8"))
            assert status["trace_metadata"]["total_ticks"] == total_ticks

    def test_postprocess_retries_unscoped_when_scoped_build_writes_no_cache(
        self, tmp_path, monkeypatch
    ):
        from booley.bwave import waveform_store

        vcd = tmp_path / "trace.vcd"
        vcd.write_text(
            "$date\nnow\n$end\n$timescale 1ns $end\n"
            "$scope module tb $end\n$upscope $end\n$enddefinitions $end\n#0\n",
            encoding="utf-8",
        )
        bwave = tmp_path / "trace.fst"
        calls: list[list[str]] = []

        def fake_run(cmd, stdin, capture_output, check, timeout):
            assert timeout == 900
            calls.append(list(cmd))
            if "--scope" in cmd:
                bwave.write_bytes(b"")
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=b"", stderr=b"WARNING: --scope matched 0 signals"
                )
            bwave.write_bytes(MINIMAL_FST_BYTES)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        monkeypatch.setattr(waveform_store, "native_bwave_binary", lambda: "bwave")
        monkeypatch.setattr(waveform_store.subprocess, "run", fake_run)

        result = waveform_store.convert_vcd(
            vcd, bwave, scope="tb.missing_dut", allow_unscoped_fallback=True
        )

        assert result.success is True
        assert len(calls) == 2
        assert calls[0][-2:] == ["--scope", "tb.missing_dut"]
        assert "--scope" not in calls[1]
        assert bwave.read_bytes() == MINIMAL_FST_BYTES

    @staticmethod
    def _budgeted_session(tmp_path, monkeypatch, *, start_s: float):
        """A session whose bwave builds always fail, on a fake clock at *start_s*."""
        from booley.bwave import waveform_store
        from booley.flows.sim import trace_session

        cache = tmp_path / "cache"
        cache.mkdir()
        monkeypatch.setattr(trace_session, "waveform_cache_dir", lambda *_a, **_k: cache)
        monkeypatch.setattr(waveform_store, "native_bwave_binary", lambda: "bwave")
        clock = {"now": start_s}
        monkeypatch.setattr(waveform_store, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(trace_session, "monotonic", lambda: clock["now"])
        builds: list[float] = []

        def fake_run(cmd, **kwargs):
            builds.append(kwargs["timeout"])
            clock["now"] += kwargs["timeout"]  # a failing build that uses all it was given
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"boom")

        monkeypatch.setattr(waveform_store.subprocess, "run", fake_run)
        vcd = tmp_path / "work" / "dump.vcd"
        vcd.parent.mkdir()
        vcd.write_text("$date now $end\n$scope module tb $end\n", encoding="utf-8")
        return TraceSession(work_dir=tmp_path / "work", trace_scope="tb"), builds, vcd

    def test_one_budget_covers_postprocess_and_find(self, tmp_path, monkeypatch):
        session, builds, vcd = self._budgeted_session(tmp_path, monkeypatch, start_s=0.0)
        session.start_conversion_budget(60)

        session.postprocess(vcd)  # scoped build consumes the whole 60 s; retry skipped
        found = session.find()  # the retained VCD is not converted a second time

        assert builds == [60]
        assert found == tmp_path / "work" / "trace.vcd"

    def test_exhausted_budget_is_trace_incident(self, tmp_path, monkeypatch, capsys):
        session, builds, vcd = self._budgeted_session(tmp_path, monkeypatch, start_s=0.0)
        session.start_conversion_budget(0)  # already spent

        session.postprocess(vcd)
        session.report_failed_conversions(declared_trace_used=False)

        assert builds == []  # no bwave build ran
        assert "trace_convert_timeout_ms" in capsys.readouterr().out
        status = json.loads(session.manifest_path.read_text(encoding="utf-8"))
        assert status["attempts"][-1]["status"] == "vcd_only"
        assert session.find() == tmp_path / "work" / "trace.vcd"  # raw VCD, never a waveform

    @pytest.mark.parametrize(
        ("returncode", "published", "status"),
        [(0, True, "success"), (7, False, "no_artifact")],
        ids=["converted", "failed-conversion"],
    )
    def test_cleanup_fifo_publishes_only_a_successful_conversion(
        self, tmp_path, returncode, published, status
    ):
        ts = TraceSession(work_dir=tmp_path)
        ts.bwave_path.parent.mkdir(parents=True, exist_ok=True)
        ts.bwave_path.write_bytes(MINIMAL_FST_BYTES)

        class FakeConversion:
            def finish(self):
                return ConversionResult(
                    ts.bwave_path,
                    attempts=(ConversionAttempt(None, returncode),),
                    inspection=inspect_store(ts.bwave_path, probe_reader=False),
                )

        ts.cleanup_fifo(FakeConversion())

        assert ts.work_bwave_path.exists() is published
        if published:
            assert ts.bwave_path.exists()
            assert ts.work_bwave_path.read_bytes() == ts.bwave_path.read_bytes()
        data = json.loads((tmp_path / "trace_status.json").read_text(encoding="utf-8"))
        assert any(e["kind"] == "bwave_published" for e in data["events"]) is published
        assert data["attempts"][-1]["status"] == status

    def test_recovered_fifo_timeout_keeps_its_reason_in_the_evidence(self, tmp_path, capsys):
        ts = TraceSession(work_dir=tmp_path)

        class HungConversion:
            def finish(self):
                return ConversionResult(
                    ts.bwave_path,
                    failure_kind="timeout",
                    events=("WARNING: bwave killed (FIFO hung)",),
                )

        ts.cleanup_fifo(HungConversion())
        ts.report_failed_conversions(declared_trace_used=True)

        assert capsys.readouterr().out.count("[trace] note:") == 1
        data = json.loads((tmp_path / "trace_status.json").read_text(encoding="utf-8"))
        assert data["attempts"][-1]["detail"] == "WARNING: bwave killed (FIFO hung)"

    def test_incident_manifest_records_failure_and_return_codes(self, tmp_path):
        ts = TraceSession(work_dir=tmp_path)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.exit(7)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        proc.wait(timeout=hang_guard_s())

        ts.write_incident("no artifact", sim_proc=proc)

        data = json.loads((tmp_path / "trace_status.json").read_text(encoding="utf-8"))
        assert data["current_status"] == "failed"
        assert data["failure_reason"] == "no artifact"
        assert data["return_codes"]["sim"] == 7
        assert data["events"][-1]["kind"] == "incident"

    def test_no_kill_when_bwave_grows(self, tmp_path):
        ts = TraceSession(work_dir=tmp_path)
        # Force the monitor to look at our growing file by writing to the
        # session's bwave_path target.
        target = ts.bwave_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x00")

        sim_proc = _spawn_sleeper()
        bwave_proc = _spawn_sleeper()
        stall_s = scaled(0.2)
        try:
            ts.start_monitor(
                _StreamStub(bwave_proc, ts.bwave_path),
                sim_proc,
                stall_timeout=stall_s,
                poll_interval=0.05,
                kill_after_stalls=3,
            )
            # Grow the file every quarter stall window for three windows: that exceeds the
            # total kill window (3 stalls) but no individual stall lasts long enough.
            for _i in range(12):
                with target.open("ab") as f:
                    f.write(b"x")
                time.sleep(stall_s / 4)
            # Both procs must still be alive.
            assert sim_proc.poll() is None, "sim_proc was killed despite growth"
            assert bwave_proc.poll() is None, "bwave_proc was killed despite growth"
            assert ts.stall_killed is False
            assert ts.stall_message is None
        finally:
            ts.stop_monitor()
            for p in (sim_proc, bwave_proc):
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=hang_guard_s())
