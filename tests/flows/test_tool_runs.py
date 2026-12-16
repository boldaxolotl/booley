"""The Mutation Flow's tool boundary: a run is captured, measured and recorded."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from booley.flows.base import SubprocessResult
from booley.flows.job_resources import JobResourceMonitor, MeasuredPopen, ResourceLabel
from booley.flows.tool_runs import run_tool
from booley.runtime import resource_history
from tests.canned_process_support import canned_command
from tests.oom_events_support import rising_oom_events
from tests.pipe_holding_tree import (
    heartbeat_tree,
    parent_argv,
    wait_for_tree_start,
    wait_until_heartbeat_stops,
)
from tests.time_budget import hang_guard_s, scaled

_LABEL = ResourceLabel("default", "sim_build")


def test_a_failed_tool_is_recorded_with_its_outcome(tmp_path: Path) -> None:
    done = run_tool(
        canned_command(SubprocessResult(returncode=3, stdout="out", stderr="err")),
        flow="mutation",
        label=_LABEL,
        cwd=tmp_path,
        env=os.environ,
        timeout=hang_guard_s(),
    )

    assert (done.returncode, done.stdout, done.stderr) == (3, "out", "err")
    [record] = resource_history.load_records(tmp_path)
    assert (record["flow"], record["outcome"], record["returncode"]) == (
        "mutation",
        "exit_nonzero",
        3,
    )


def test_a_timed_out_tool_is_recorded_and_keeps_its_partial_output(tmp_path: Path) -> None:
    sleeper = [
        sys.executable,
        "-c",
        f"import time; print('started', flush=True); time.sleep({hang_guard_s()})",
    ]

    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run_tool(
            sleeper, flow="mutation", label=_LABEL, cwd=tmp_path, env=os.environ, timeout=scaled(1)
        )

    assert "started" in str(raised.value.stdout)
    [record] = resource_history.load_records(tmp_path)
    assert record["outcome"] == "timeout"


def test_a_tool_that_reports_its_own_timeout_is_recorded_as_one(tmp_path: Path) -> None:
    run_tool(
        canned_command(SubprocessResult(returncode=1, stdout="it timed out")),
        flow="mutation",
        label=_LABEL,
        cwd=tmp_path,
        env=os.environ,
        timeout=hang_guard_s(),
        timed_out=lambda text: "timed out" in text,
    )

    [record] = resource_history.load_records(tmp_path)
    assert record["outcome"] == "timeout"


def test_a_tool_that_cannot_start_raises_and_records_nothing(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        run_tool(
            ["booley-no-such-tool"], flow="mutation", label=_LABEL, cwd=tmp_path, env=os.environ
        )

    assert resource_history.load_records(tmp_path) == []


def test_a_monitor_that_cannot_start_kills_the_tool_and_records_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("sampler cannot start")

    monkeypatch.setattr(JobResourceMonitor, "start", refuse)
    sleeper = [sys.executable, "-c", f"import time; time.sleep({hang_guard_s()})"]

    with pytest.raises(RuntimeError, match="sampler cannot start"):
        run_tool(sleeper, flow="mutation", label=_LABEL, cwd=tmp_path, env=os.environ)

    assert resource_history.load_records(tmp_path) == []


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL is POSIX")
@pytest.mark.parametrize(
    ("limit_reached", "kill", "outcome"),
    [(True, "sandbox_limit", "oom_kill"), (False, "host", "host_oom_kill")],
)
def test_a_tool_the_oom_killer_took_names_which_kill_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit_reached: bool, kill: str, outcome: str
) -> None:
    rising_oom_events(monkeypatch, limit_reached=limit_reached)
    killed = [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"]

    done = run_tool(
        killed, flow="mutation", label=_LABEL, cwd=tmp_path, env=os.environ, timeout=hang_guard_s()
    )

    assert done.oom_kill == kill
    [record] = resource_history.load_records(tmp_path)
    assert record["outcome"] == outcome


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL is POSIX")
def test_oom_killed_tool_run_records_limit_context_and_doctor_omission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.job_estimates import ResourceEstimator, memory_margin
    from booley.flows.job_resources import judged_commands
    from booley.flows.memory_admission import held_claim
    from booley.runtime.job_slots import MemoryClaim, SlotToken
    from tests.memory_budget_support import MIB, pin_budget

    pin_budget(monkeypatch, 8192, swap_mib=2048)
    rising_oom_events(monkeypatch, limit_reached=True)
    killed = [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"]
    held_token = SlotToken(
        job_class="memory",
        role="interactive",
        priority=0,
        seq=1,
        pid=os.getpid(),
        n=1,
        argv=[],
        created_at="2026-01-01T00:00:00Z",
        timeout_s=None,
        path=tmp_path / "lease-1",
        lease_id="lease-1",
        memory=MemoryClaim(budget_mb=8192.0, reservation_mb=600.0),
    )

    with judged_commands():
        with held_claim(held_token):
            first = run_tool(
                killed,
                flow="mutation",
                label=_LABEL,
                cwd=tmp_path,
                env=os.environ,
                timeout=hang_guard_s(),
            )
        second = run_tool(
            killed,
            flow="mutation",
            label=_LABEL,
            cwd=tmp_path,
            env=os.environ,
            timeout=hang_guard_s(),
        )
        assert resource_history.load_records(tmp_path) == []

    first_ctx = getattr(first, "oom_context", None)
    second_ctx = getattr(second, "oom_context", None)
    assert first_ctx is not None
    assert (first_ctx.limit_bytes, first_ctx.swap_bytes, first_ctx.record_history) == (
        8192 * MIB,
        2048 * MIB,
        True,
    )
    assert first_ctx.next_reservation_mb == 900.0
    assert second_ctx is not None
    assert second_ctx.next_reservation_mb == 900.0
    flushed = resource_history.load_records(tmp_path)
    estimated = ResourceEstimator(flushed, memory_margin=memory_margin(2048 * MIB)).estimate_keys(
        [resource_history.history_key(flushed[0])]
    )
    assert second_ctx.next_reservation_mb == estimated.reservation_mb

    monkeypatch.setenv(resource_history.DOCTOR_RUN_ENV, "1")
    doctor_run = run_tool(
        killed, flow="mutation", label=_LABEL, cwd=tmp_path, env=os.environ, timeout=hang_guard_s()
    )
    doctor_ctx = getattr(doctor_run, "oom_context", None)
    assert doctor_ctx is not None
    assert (doctor_ctx.limit_bytes, doctor_ctx.swap_bytes, doctor_ctx.record_history) == (
        8192 * MIB,
        2048 * MIB,
        False,
    )
    assert doctor_ctx.next_reservation_mb is None


def _start_monitor_after_tree_start(
    monkeypatch: pytest.MonkeyPatch, paths: dict[str, Path]
) -> None:
    """Hold the run's wait until the tool's child exists, so no deadline beats it."""
    real_start = JobResourceMonitor.start

    def start(self: JobResourceMonitor, pid: int) -> None:
        real_start(self, pid)
        wait_for_tree_start(paths)

    monkeypatch.setattr(JobResourceMonitor, "start", start)


@pytest.mark.parametrize(
    "mode",
    [pytest.param("live-until-stop", id="tool-running"), pytest.param("exit", id="tool-exited")],
)
def test_a_timed_out_tool_leaves_none_of_its_tree_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    with heartbeat_tree(tmp_path) as paths:
        _start_monitor_after_tree_start(monkeypatch, paths)

        with pytest.raises(subprocess.TimeoutExpired):
            run_tool(
                parent_argv(tmp_path, sys.executable, paths, mode),
                flow="mutation",
                label=_LABEL,
                cwd=tmp_path,
                env=os.environ,
                timeout=scaled(1),
            )

        assert not paths["done"].exists(), "the run waited for the tool's child to end"
        assert wait_until_heartbeat_stops(paths["heartbeat"]), "the tool's child was left running"


@pytest.mark.parametrize(
    "mode",
    [pytest.param("live-until-stop", id="tool-running"), pytest.param("exit", id="tool-exited")],
)
def test_an_interrupted_tool_leaves_none_of_its_tree_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # This is the stdlib's ``Popen.communicate`` (outside Booley), the one place a real
    # Ctrl-C lands while the run waits on the tool's pipes.
    real_communicate = MeasuredPopen.communicate
    first_timeouts: list[float | None] = []

    def communicate(self: MeasuredPopen, *args: object, **kwargs: float | None) -> tuple[str, str]:
        if first_timeouts:  # the drain after the stop
            return real_communicate(self, *args, **kwargs)  # type: ignore[arg-type]
        first_timeouts.append(kwargs.get("timeout"))
        wait_for_tree_start(paths)
        if mode == "exit":  # the interrupt lands after the tool itself is gone
            self.wait(timeout=hang_guard_s())
        with pytest.raises(subprocess.TimeoutExpired):
            real_communicate(self, timeout=0.05)
        raise KeyboardInterrupt

    with heartbeat_tree(tmp_path) as paths:
        monkeypatch.setattr(MeasuredPopen, "communicate", communicate)

        with pytest.raises(KeyboardInterrupt):
            run_tool(
                parent_argv(tmp_path, sys.executable, paths, mode),
                flow="mutation",
                label=_LABEL,
                cwd=tmp_path,
                env=os.environ,
            )

        assert wait_until_heartbeat_stops(paths["heartbeat"]), "the tool's child was left running"
    [first] = first_timeouts
    assert first is not None and first <= 1, "an untimed wait cannot be interrupted"


def test_a_tool_killed_mid_character_still_times_out_and_is_recorded(tmp_path: Path) -> None:
    writer = [
        sys.executable,
        "-c",
        f"import sys, time; sys.stdout.buffer.write(b'\\xe2'); sys.stdout.flush(); "
        f"time.sleep({hang_guard_s()})",
    ]

    with pytest.raises(subprocess.TimeoutExpired):
        run_tool(
            writer, flow="mutation", label=_LABEL, cwd=tmp_path, env=os.environ, timeout=scaled(1)
        )

    [record] = resource_history.load_records(tmp_path)
    assert record["outcome"] == "timeout"


def test_limit_oom_context_sees_enclosing_pending_and_applies_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.core.timefmt import utc_now_rfc3339
    from booley.flows import job_resources, memory_admission
    from booley.flows.base import SubprocessResult
    from booley.flows.job_estimates import JobRequest, ResourceEstimator
    from booley.flows.job_resources import JobMeasurement, ResourceLabel, Usage
    from tests.memory_budget_support import pin_budget

    def _meas(mib: int) -> JobMeasurement:
        peak = mib * 1024 * 1024
        return JobMeasurement(
            interval_s=0.25,
            overall=Usage(peak_rss=peak, peak_memory=peak, first_seen=0.0, last_seen=1.0),
            phases={},
            cpu_s=None,
            oom_kill_delta=0,
            solo=True,
        )

    pin_budget(monkeypatch, 4096)
    monkeypatch.delenv(resource_history.DOCTOR_RUN_ENV, raising=False)

    # 1. Enclosing pending records remain visible inside unjudged_commands().
    big_label = ResourceLabel(target="soc", phase="yosys")
    small_label = ResourceLabel(target="soc", phase="check")
    req = JobRequest("synth", "soc", split_phases=("yosys", "check"))
    ok_res = SubprocessResult(returncode=0, stdout="", stderr="", duration_s=1.0)
    oom_res = SubprocessResult(
        returncode=-9, stdout="", stderr="", duration_s=1.0, oom_killed=True
    )
    with (
        job_resources.common_booley_dir_scope(tmp_path),
        memory_admission.held_claim(None, requests=(req,)),
        job_resources.judged_commands(),
    ):
        job_resources.record_command("synth", big_label, (), _meas(1000), ok_res)
        with job_resources.unjudged_commands():
            ctx = job_resources.limit_oom_context("synth", small_label, (), _meas(100), oom_res)
            assert ctx.next_reservation_mb == 1250.0

    # 2. Retention/eviction boundary: appending the 21st Job evicts the oldest high-peak Job.
    evict_dir = tmp_path / "evict"
    evict_dir.mkdir()
    now = utc_now_rfc3339()
    seed = [
        {
            "key": {"target": "evict", "phase": "sim_run", "flags": [], "test_run": ""},
            "finished_at": now,
            "peak_memory_mb": 1000.0 if i == 0 else 100.0,
            "wall_s": 1.0,
        }
        for i in range(resource_history.MAX_JOBS_PER_KEY)
    ]
    resource_history.append_records(evict_dir, seed)
    evict_label = ResourceLabel(target="evict", phase="sim_run")
    oom_meas = _meas(100)
    with job_resources.common_booley_dir_scope(evict_dir):
        ctx = job_resources.limit_oom_context("sim", evict_label, (), oom_meas, oom_res)
        job_resources.record_command("sim", evict_label, (), oom_meas, oom_res)
    post = ResourceEstimator(
        resource_history.load_records(evict_dir), memory_margin=memory_admission.ESTIMATE_MARGIN
    )
    assert ctx.next_reservation_mb == 150.0
    assert (
        ctx.next_reservation_mb
        == post.estimate_keys(
            [resource_history.HistoryKey("evict", "sim_run", (), "")]
        ).reservation_mb
    )
