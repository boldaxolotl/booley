"""The one supervised simulator runner shared by the native adapters."""

from __future__ import annotations

import functools
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.bwave.native_binary import fake_native_binary
from tests.time_budget import hang_guard_s, scaled

from booley.bwave import waveform_store
from booley.flows.run_log import RUN_LOG_IN_PROGRESS_PREFIX, begin_run_log
from booley.flows.sim.backends import shared
from booley.flows.sim.backends import supervision as sup
from booley.flows.sim.backends.declared_streams import DeclaredTraceStreams
from booley.flows.sim.backends.supervision import SimulatorLaunch, run_supervised
from booley.flows.sim.run_guard import SIM_TIME_STALL_MARKER
from booley.flows.sim.trace_session import TraceSession
from booley.runtime.platform_paths import kill_process_tree

FATAL_LINE = "%Warning: tb.sv:9: $readmemh: Cannot open memory.hex"
SLEEP = "import time; time.sleep(60)"
FATAL_THEN_SLEEP = f"import time; print({FATAL_LINE!r}, flush=True); time.sleep(60)"
# Generous wall-clock bound for runs the runner must end in about a second.
KILLED_WITHIN_S = scaled(20)


def _launch(tmp_path: Path, script: str, **overrides: Any) -> SimulatorLaunch:
    """A launch of a tiny Python child in an empty run directory."""
    run_cwd = tmp_path / "run"
    run_cwd.mkdir(exist_ok=True)
    fields: dict[str, Any] = {
        "label": "fake",
        "command": [sys.executable, "-u", "-c", script],
        "run_cwd": run_cwd,
        "env": os.environ.copy(),
        "timeout_s": hang_guard_s(),
    }
    return SimulatorLaunch(**{**fields, **overrides})


def _orphaning(then: str) -> str:
    """A launcher that exits, leaving a descendant on its stdout that then runs *then*."""
    # The descendant's stdin reaches end of file when the launcher has exited.
    child = "import os, sys, time; sys.stdin.read(); print('orphaned', flush=True); "
    child += f"{then}; time.sleep({hang_guard_s()})"
    # os._exit: shutdown would close the pipe milliseconds before the launcher is gone.
    popen = f"s.Popen([sys.executable, '-c', {child!r}], stdin=s.PIPE)"
    return f"import os, subprocess as s, sys; {popen}; os._exit(0)"


def _guard(message: str | None = None, *, finish: Any = None) -> SimpleNamespace:
    """Disk or stall guard whose verdict is fixed: tripped exactly when a message is given."""
    return SimpleNamespace(
        tripped=message is not None,
        message=message or "",
        start=lambda: None,
        stop=lambda: None,
        observe=lambda _line: None,
        finish=finish or (lambda: None),
    )


def _guards(monkeypatch, *, disk: str | None = None, stall: str | None = None, finish: Any = None):
    monkeypatch.setattr(sup, "DiskBudgetGuard", lambda *_a, **_k: _guard(disk, finish=finish))
    monkeypatch.setattr(sup, "SimTimeStallGuard", lambda *_a, **_k: _guard(stall))


class _FakeTrace:
    """Trace session seam: records monitor and incident calls."""

    def __init__(self, tmp_path: Path, stall_message: str | None = None):
        self.stall_killed, self.stall_message = stall_message is not None, stall_message
        self.incident_path = tmp_path / "trace_incident.txt"
        self.monitored: list[tuple[object, object]] = []
        self.incidents: list[tuple[str, object, object]] = []

    def stop_monitor(self) -> None:
        pass

    def start_monitor(self, conversion: object, proc: object) -> None:
        self.monitored.append((conversion, proc))

    def write_incident(self, reason: str, *, sim_proc: Any = None, bwave_proc: Any = None):
        self.incidents.append((reason, sim_proc, bwave_proc))
        return self.incident_path


# --- precedence: $readmemh fatal > disk budget > sim-time stall > trace stall > timeout ---


@pytest.mark.parametrize(
    ("disk", "stall", "trace_stall", "script", "kind", "fragment"),
    [
        ("DISK", None, None, FATAL_THEN_SLEEP, "fatal_init", "missing $readmemh"),
        ("DISK", "STALL", None, "print('x')", "disk_budget", ""),
        (None, SIM_TIME_STALL_MARKER, "TRACE", "print('x')", "sim_time_stall", ""),
    ],
)
def test_the_higher_precedence_abort_is_reported(
    tmp_path: Path, monkeypatch, disk, stall, trace_stall, script, kind, fragment
):
    _guards(monkeypatch, disk=disk, stall=stall)
    trace = _FakeTrace(tmp_path, stall_message=trace_stall) if trace_stall else None

    lines, _, termination = run_supervised(_launch(tmp_path, script, trace=trace))

    assert termination.kind == kind
    assert fragment in "".join(lines)
    if kind == "disk_budget":
        assert termination.detail == "DISK"


def test_trace_stall_beats_timeout(tmp_path: Path, instant_timer):
    trace = _FakeTrace(tmp_path, stall_message="trace pipeline stalled")

    _, _, termination = run_supervised(_launch(tmp_path, SLEEP, trace=trace))

    assert (termination.kind, termination.failure_kind) == ("trace_stall", "infrastructure")


def test_deadline_line_leaves_a_dying_child_to_the_abort_that_started_it(
    tmp_path: Path, monkeypatch, never_firing_timer
):
    """A line past the deadline must not re-kill or write a timeout incident after a guard kill."""
    _guards(monkeypatch, disk="DISK")
    trace = _FakeTrace(tmp_path)
    script = "import time; print('x', flush=True); time.sleep(1)"

    _, _, termination = run_supervised(_launch(tmp_path, script, timeout_s=0, trace=trace))

    assert termination.kind == "disk_budget"
    assert trace.incidents == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_simulator_killed_by_booley_is_not_reported(tmp_path: Path, monkeypatch):
    report = tmp_path / "kills"
    monkeypatch.setenv("BOOLEY_JOB_KILL_REPORT", str(report))
    # Ignores SIGTERM, so the deadline's kill ends in SIGKILL, sent by Booley.
    booley_killed = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); time.sleep(60)"
    )
    self_killed = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"

    _, proc, termination = run_supervised(_launch(tmp_path, booley_killed, timeout_s=scaled(3)))
    assert (proc.returncode, termination.kind) == (-signal.SIGKILL, "timeout")
    _, proc, termination = run_supervised(_launch(tmp_path, self_killed))
    assert (proc.returncode, termination.kind) == (-signal.SIGKILL, "completed")

    # Only the second death, which nobody in Booley caused, was reported.
    assert len(report.read_text(encoding="utf-8").splitlines()) == 1


CLOSED_STDOUT = (
    "import os, time; null = os.open(os.devnull, os.O_WRONLY); "
    "os.dup2(null, 1); os.dup2(null, 2); time.sleep(60)"
)


@pytest.mark.parametrize(
    "script",
    [SLEEP, CLOSED_STDOUT, _orphaning("pass")],
    ids=["silent", "closed-stdout", "launcher-exited"],
)
def test_a_quiet_simulator_is_killed_at_the_deadline(tmp_path: Path, script: str):
    """F-13/F-21: a sim that prints nothing, or closes stdout, is still killed at its budget."""
    start = time.monotonic()
    # The launcher-exited case starts two interpreters before the deadline.
    budget = scaled(1 if script in (SLEEP, CLOSED_STDOUT) else 5)
    lines, _, termination = run_supervised(_launch(tmp_path, script, timeout_s=budget))

    assert time.monotonic() - start < KILLED_WITHIN_S
    assert (termination.kind, termination.failure_kind) == ("timeout", "timeout")
    if script == SLEEP:
        assert "printed NO output at all" in "".join(lines)
    assert "orphaned\n" in lines or script in (SLEEP, CLOSED_STDOUT)


@pytest.mark.parametrize(
    ("line", "limits", "kind"),
    [(FATAL_LINE, {}, "fatal_init"), ("x", {"timeout_s": 0}, "timeout")],
    ids=["readmemh-fatal", "past-deadline"],
)
def test_a_line_after_the_launcher_exited_stops_the_tree(
    tmp_path: Path, never_firing_timer, line: str, limits: dict[str, Any], kind: str
):
    trace = _FakeTrace(tmp_path)
    script = _orphaning(f"print({line!r}, flush=True)")

    start = time.monotonic()
    _, _, termination = run_supervised(_launch(tmp_path, script, trace=trace, **limits))

    assert time.monotonic() - start < KILLED_WITHIN_S
    assert termination.kind == kind
    assert len(trace.incidents) == 1


def test_lines_buffered_behind_the_deadline_kill_are_still_read(
    tmp_path: Path, never_firing_timer
):
    script = "import sys, time; sys.stdout.write('a\\nb\\n'); sys.stdout.flush(); time.sleep(1)"

    lines, _, termination = run_supervised(_launch(tmp_path, script, timeout_s=0))

    assert termination.kind == "timeout"
    assert list(lines)[:2] == ["a\n", "b\n"]


def test_disk_baseline_is_taken_before_the_spawn(tmp_path: Path, monkeypatch):
    """A baseline taken after the Popen would absorb what the sim dumps meanwhile."""
    order: list[str] = []
    real_snapshot, real_popen = sup.snapshot_dir_baseline, subprocess.Popen

    def snapshot(*args: Any):
        order.append("baseline")
        return real_snapshot(*args)

    def popen(*args: Any, **kwargs: Any):
        order.append("spawn")
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(sup, "snapshot_dir_baseline", snapshot)
    monkeypatch.setattr(subprocess, "Popen", popen)

    run_supervised(_launch(tmp_path, "pass", max_rundir_bytes=1 << 20))

    assert order == ["baseline", "spawn"]


@pytest.mark.skipif(sys.platform == "win32", reason="the pid probe below is POSIX-only")
def test_kill_reaches_the_whole_process_group(tmp_path: Path):
    """A grandchild the simulator spawned dies with it (F-13)."""
    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(child.pid, flush=True)\n"
        f"print({FATAL_LINE!r}, flush=True)\n"  # ends the run once the pid is out, at any load
        "time.sleep(60)\n"
    )
    lines, _, _ = run_supervised(_launch(tmp_path, script))

    grandchild = int(lines[0])
    deadline = time.monotonic() + KILLED_WITHIN_S
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail(f"grandchild {grandchild} survived the group kill")


def test_readmemh_fatal_kills_the_child_and_names_the_trace_incident(tmp_path: Path):
    """SETUP-23: the warning ends the run fast, with a trace incident when tracing."""
    trace, conversion = _FakeTrace(tmp_path), object()

    start = time.monotonic()
    lines, proc, termination = run_supervised(
        _launch(tmp_path, FATAL_THEN_SLEEP, trace=trace, conversion=conversion)
    )

    assert time.monotonic() - start < KILLED_WITHIN_S
    assert termination.kind == "fatal_init"
    assert trace.monitored == [(conversion, proc)]
    assert trace.incidents == [(termination.detail, proc, conversion)]
    assert f"TRACE_INCIDENT: {trace.incident_path}" in "".join(lines)


def test_kill_does_not_claim_a_process_that_exits_during_incident_io(tmp_path: Path, monkeypatch):
    killed: list[object] = []
    monkeypatch.setattr(sup, "kill_process_tree", killed.append)

    class ExitingTrace(_FakeTrace):
        def write_incident(self, reason: str, *, sim_proc: Any = None, bwave_proc: Any = None):
            sim_proc.kill()
            sim_proc.wait()
            return super().write_incident(reason, sim_proc=sim_proc, bwave_proc=bwave_proc)

    _, _, termination = run_supervised(
        _launch(tmp_path, FATAL_THEN_SLEEP, trace=ExitingTrace(tmp_path))
    )

    assert termination.kind == "completed"
    assert killed == []


def _record_spawned(monkeypatch) -> list[subprocess.Popen[str]]:
    """Record every process the supervisor spawns, so a test can inspect or reap the leader."""
    spawned: list[subprocess.Popen[str]] = []
    real_popen = subprocess.Popen

    def recording_popen(*args: Any, **kwargs: Any):
        spawned.append(real_popen(*args, **kwargs))
        return spawned[-1]

    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    return spawned


def _reap(spawned: list[subprocess.Popen[str]]) -> None:
    """Leave no simulator behind if the fix regresses."""
    for proc in spawned[:1]:
        if proc.poll() is None:
            kill_process_tree(proc)
        proc.wait(timeout=KILLED_WITHIN_S)


@pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
def test_streaming_failure_kills_the_simulator_and_reraises(
    tmp_path: Path, monkeypatch, error_type: type[BaseException]
):
    """#3183: a raise out of streaming must not leave a silent sim running untimed."""
    error = error_type("streaming boom")  # fresh per run: no traceback growth under --count
    spawned = _record_spawned(monkeypatch)

    def raising_on_line(_line: str) -> None:
        raise error

    script = "import time; print('x', flush=True); time.sleep(60)"
    try:
        with pytest.raises(error_type) as raised:
            run_supervised(_launch(tmp_path, script, on_line=raising_on_line))
        assert raised.value is error
        assert spawned[0].poll() is not None
    finally:
        _reap(spawned)


@pytest.mark.skipif(sys.platform == "win32", reason="the pid probe below is POSIX-only")
@pytest.mark.parametrize(
    ("orphaned", "error_type"),
    [(False, RuntimeError), (True, RuntimeError), (True, KeyboardInterrupt)],
    ids=["leader-alive-error", "launcher-exited-error", "launcher-exited-interrupt"],
)
def test_streaming_failure_kills_the_whole_process_group(
    tmp_path: Path, monkeypatch, orphaned: bool, error_type: type[BaseException]
):
    """#3183: the exception-path kill is a tree kill, not a leader-only kill."""
    spawned = _record_spawned(monkeypatch)
    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    if orphaned:
        script = _orphaning("print(os.getpid(), flush=True)")
    grandchildren: list[int] = []

    def record_then_raise(line: str) -> None:
        if line != "orphaned\n":
            grandchildren.append(int(line))
            raise error_type("streaming boom")

    try:
        with pytest.raises(error_type, match="streaming boom"):
            run_supervised(_launch(tmp_path, script, on_line=record_then_raise))

        deadline = time.monotonic() + KILLED_WITHIN_S
        while time.monotonic() < deadline:
            try:
                os.kill(grandchildren[0], 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(grandchildren[0], signal.SIGKILL)
        pytest.fail(f"grandchild {grandchildren[0]} survived the streaming-failure kill")
    finally:
        _reap(spawned)


_FILL = "open('big.bin', 'wb').write(b'0' * 200_000)"
_ZERO_NS = "print('     0.00ns INFO     cocotb   running', flush=True)"
_DISK = ("DiskBudgetGuard", {"max_rundir_bytes": 1024}, "disk_budget", "max_rundir_bytes")
_CLOCK = ("SimTimeStallGuard", {"sim_time_grace_s": 0.05}, "sim_time_stall", SIM_TIME_STALL_MARKER)


@pytest.mark.parametrize(
    ("guard", "limits", "kind", "fragment", "script"),
    [
        (*_DISK, f"import time; {_FILL}; time.sleep(60)"),
        (*_DISK, _orphaning(_FILL)),
        (*_CLOCK, _orphaning(_ZERO_NS)),
    ],
    ids=["disk-silent", "disk-launcher-exited", "frozen-clock-launcher-exited"],
)
def test_a_tripped_guard_stops_the_simulator_tree(
    tmp_path: Path, monkeypatch, guard, limits, kind, fragment, script
):
    """SETUP-25: the watchdog polls while the stdout loop is blocked."""
    # SimulatorLaunch has no field for a guard's poll interval.
    monkeypatch.setattr(sup, guard, functools.partial(getattr(sup, guard), interval=0.02))

    start = time.monotonic()
    lines, _, termination = run_supervised(_launch(tmp_path, script, **limits))

    assert time.monotonic() - start < KILLED_WITHIN_S
    assert termination.kind == kind
    assert fragment in "".join(lines)


@pytest.mark.parametrize("returncode", [0, 1])
def test_final_disk_budget_after_natural_exit(tmp_path: Path, returncode: int):
    script = f"import sys; open('output.bin', 'wb').write(b'x' * 9); sys.exit({returncode})"

    lines, proc, termination = run_supervised(_launch(tmp_path, script, max_rundir_bytes=8))

    assert (termination.kind, termination.failure_kind) == ("disk_budget", "infrastructure")
    assert proc.returncode == returncode
    assert "simulation aborted:" in "".join(lines)


@pytest.mark.parametrize("prior", ["fatal_init", "timeout", "sim_time_stall", "trace_stall"])
def test_prior_abort_skips_the_final_disk_scan(tmp_path: Path, monkeypatch, request, prior: str):
    def no_final_scan() -> None:
        pytest.fail("an earlier abort must skip the final disk scan")

    stall = SIM_TIME_STALL_MARKER if prior == "sim_time_stall" else None
    _guards(monkeypatch, stall=stall, finish=no_final_scan)
    if prior == "timeout":
        request.getfixturevalue("instant_timer")
    trace = _FakeTrace(tmp_path, stall_message="stalled" if prior == "trace_stall" else None)
    script = {"fatal_init": FATAL_THEN_SLEEP, "timeout": SLEEP}.get(prior, "print('PASS')")

    _, _, termination = run_supervised(_launch(tmp_path, script, trace=trace))

    assert termination.kind == prior


def test_run_log_is_refreshed_while_running(tmp_path: Path, monkeypatch):
    """F-18: run.log carries a live tail mid-run, not just a placeholder."""
    monkeypatch.setattr(shared, "RUN_LOG_PROGRESS_INTERVAL_S", 0.0)
    work = tmp_path / "work"
    work.mkdir()
    begin_run_log(work, flow="sim", target="sim_x", run="run-live")

    run_supervised(_launch(tmp_path, "print('cycle 1'); print('cycle 2')", work_dir=work))

    content = (work / "run.log").read_text(encoding="utf-8")
    assert "cycle 2" in content and "output line(s)" in content
    # The adapter's verdict has not landed: the log still reads as in progress.
    assert RUN_LOG_IN_PROGRESS_PREFIX in content


class _IdleConversion:
    """A bwave stream that never exits and never grows: only a stop can end the monitor."""

    pid = 0
    store_path = None  # read by the stall-window log line

    def poll(self) -> None:
        return None

    def progress_size(self) -> int:
        return 0

    def backlog(self) -> int:
        return 0

    def stderr_tail(self, _limit: int = 4000) -> str:
        return ""


class _FirstPollAlive:
    """Simulator handle whose first ``poll()`` says alive, so the monitor always enters its wait."""

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        self.proc = proc
        self._polled = False

    def poll(self) -> int | None:
        if not self._polled:
            self._polled = True
            return None
        return self.proc.poll()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.proc, name)


@pytest.mark.parametrize("ending", ["completed", "timeout", "on_line_raises"])
def test_no_stall_monitor_outlives_the_run(tmp_path: Path, monkeypatch, request, ending: str):
    """AC1: however the run ends, its stall-monitor thread is gone when run_supervised returns."""
    # Private seam: the monitor thread is private to `TraceSession`; the test must wrap
    # `_monitor_stalls` to hold its thread and slow its poll.
    monitors: list[tuple[threading.Thread, subprocess.Popen[str]]] = []
    real_monitor = TraceSession._monitor_stalls

    def recording_monitor(self, bwave_proc, sim_proc, stall_timeout, _poll_interval, *rest):
        monitors.append((threading.current_thread(), sim_proc))
        # A minute-long poll: an unstopped monitor is certainly still asleep when we assert.
        real_monitor(self, bwave_proc, _FirstPollAlive(sim_proc), stall_timeout, 60.0, *rest)

    monkeypatch.setattr(TraceSession, "_monitor_stalls", recording_monitor)
    session = TraceSession(tmp_path / "work")
    launch = {"trace": session, "conversion": _IdleConversion()}
    on_line_calls: list[str] = []

    def raising_on_line(line: str) -> None:
        on_line_calls.append(line)
        raise RuntimeError("on_line boom")

    def assert_monitor_joined() -> None:
        # Checked before the simulator is reaped below: that delay would let a merely
        # woken (not joined) monitor finish and hide a missing join.
        assert len(monitors) == 1
        assert not monitors[0][0].is_alive()

    try:
        if ending == "completed":
            run_supervised(_launch(tmp_path, "print('x')", **launch))
            assert_monitor_joined()
        elif ending == "timeout":
            request.getfixturevalue("instant_timer")
            _, _, termination = run_supervised(_launch(tmp_path, SLEEP, **launch))
            assert termination.kind == "timeout"
            assert_monitor_joined()
        else:
            script = "import time; print('x', flush=True); time.sleep(60)"
            with pytest.raises(RuntimeError, match="on_line boom"):
                run_supervised(_launch(tmp_path, script, on_line=raising_on_line, **launch))
            assert on_line_calls
            assert_monitor_joined()
    finally:
        for _, sim_proc in monitors:
            # Leave no simulator behind if the #3183 kill regresses.
            if sim_proc.poll() is None:
                kill_process_tree(sim_proc)
            sim_proc.wait(timeout=KILLED_WITHIN_S)


def test_declared_stream_monitor_stops_with_the_run(tmp_path: Path, request, monkeypatch):
    """Declared streams run without a trace session on the launch; their monitor must still end."""
    request.getfixturevalue("instant_timer")
    fake_native_binary(tmp_path / "bwave", monkeypatch).answer("build", hang_s=hang_guard_s())
    monkeypatch.setattr(waveform_store, "can_stream_waveform", lambda: True)  # sim conftest: off
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    session = TraceSession(tmp_path / "work")
    streams = DeclaredTraceStreams.start(session, ("fpu.vcd",), run_dir)
    before = set(threading.enumerate())

    try:
        _, _, termination = run_supervised(_launch(tmp_path, SLEEP, streams=streams))
        # The default poll interval is 2 s, so an unstopped monitor is still asleep here.
        leaked = [t.name for t in set(threading.enumerate()) - before if t.is_alive()]
    finally:
        session.start_conversion_budget(0)
        streams.close_inputs()
        streams.finish()

    assert termination.kind == "timeout"
    assert leaked == []


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="oom_score_adj is a Linux /proc file"
)
def test_supervised_simulator_launch_inherits_static_oom_score_adj(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib
    import importlib.util

    proc_oom = Path("/proc/self/oom_score_adj")
    parent_before = int(proc_oom.read_text(encoding="utf-8").strip())
    if parent_before >= 1000:
        pytest.skip(f"parent oom_score_adj is already {parent_before} (cannot raise further)")
    if parent_before >= 500:
        assert importlib.util.find_spec("booley.runtime.oom_launcher") is not None, (
            "booley.runtime.oom_launcher module is missing"
        )
        oom_launcher = importlib.import_module("booley.runtime.oom_launcher")
        assert oom_launcher.EDA_OOM_SCORE_ADJ == 500
        target_adj = min(1000, parent_before + 100)
        monkeypatch.setattr(
            oom_launcher, "EDA_OOM_SCORE_ADJ", target_adj
        )  # boundary: unprivileged Linux cannot lower /proc/self/oom_score_adj below parent
    else:
        target_adj = 500
    script = (
        "import pathlib, subprocess, sys\n"
        "p = pathlib.Path('/proc/self/oom_score_adj')\n"
        "child = p.read_text(encoding='utf-8').strip()\n"
        "grand = subprocess.check_output(\n"
        "    [sys.executable, '-c', \"import pathlib; print(pathlib.Path('/proc/self/oom_score_adj').read_text(encoding='utf-8').strip())\"],\n"
        "    text=True,\n"
        ").strip()\n"
        "print(f'{child},{grand}', flush=True)\n"
    )
    lines, proc, termination = run_supervised(_launch(tmp_path, script))
    assert (proc.returncode, termination.kind) == (0, "completed")
    assert lines[0].strip() == f"{target_adj},{target_adj}"
    assert int(proc_oom.read_text(encoding="utf-8").strip()) == parent_before
