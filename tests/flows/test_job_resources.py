"""Job resource history: every Flow command is measured and recorded (#2470)."""

from __future__ import annotations

import contextlib
import gc
import io
import json
import math
import multiprocessing
import os
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from booley.core.timefmt import rfc3339_from_datetime, utc_now_rfc3339
from booley.flows import job_resources, memory_admission
from booley.flows.base import SubprocessResult
from booley.flows.fpga.flow import FpgaImplFlow
from booley.flows.lint.flow import LintFlow
from booley.flows.memory_admission import fixed_job_threads
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.live_progress import observe_stage
from booley.flows.synth.flow import AsicSynthesizeFlow
from booley.flows.terminal_progress import TerminalProgress
from booley.runtime import resource_history
from booley.runtime.job_slots import MemoryClaim
from booley.runtime.project_gitignore import PROJECT_GITIGNORE
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.supervised_execution import (
    SupervisedExecutionScope,
    supervised_execution_scope,
)
from tests.adapter_call_support import adapter_call
from tests.flows.test_flow_base import EchoFlow, _flow_env
from tests.sandbox_venue_fake import place
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s, scaled

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX signals")

SELF_SIGKILL = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"

RECORD_FIELDS = {
    "key",
    "flow",
    "finished_at",
    "outcome",
    "returncode",
    "oom_kill_delta",
    "solo",
    "sample_interval_s",
    "peak_memory_mb",
    "peak_memory_with_swap_mb",
    "peak_swap_mb",
    "peak_rss_mb",
    "peak_tmp_mb",
    "cpu_user_s",
    "cpu_sys_s",
    "wall_s",
    "container_peak_delta_mb",
    "oom_lower_bound_mb",
}


@pytest.fixture(autouse=True)
def _fresh_label():
    """Stage labels are per invocation; sim tests in this worker must not leak theirs."""
    job_resources.clear_label()


@pytest.fixture
def flow(tmp_path: Path) -> EchoFlow:

    echo = EchoFlow()
    with patch.dict(os.environ, _flow_env()):
        adapter_call(echo).parse_args(["--target", "test", "--work-dir", str(tmp_path)])
    return echo


class CommandFlow(EchoFlow):
    """A Flow that runs the command a test gives it and keeps the measured result."""

    command: list[str]
    result: SubprocessResult | None = None

    def _build_command(self) -> list[str]:
        return self.command

    def _interpret_result(self, result: SubprocessResult):
        self.result = result
        return super()._interpret_result(result)


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``run(command)``: the command through the Flow's public endpoint."""
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.setenv("BOOLEY_SLUG", "test")

    def run_command(command: list[str]) -> SubprocessResult:
        command_flow = CommandFlow()
        command_flow.command = command
        adapter_call(command_flow).execute_cli(["--target", "test", "--work-dir", str(tmp_path)])
        assert command_flow.result is not None
        return command_flow.result

    return run_command


def _execute(flow_object: EchoFlow, command: list[str], **options: Any) -> SubprocessResult:
    # Private seam: through execute_cli the endpoint's admission sets a Job thread
    # count on every record, reads the container OOM counter for its own kill
    # decision and clears the stage label when the invocation starts, so one
    # command's OOM blame, label and thread count are observable only below it.
    return flow_object._execute_local(command, **options)


def _python(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def _history(tmp_path: Path) -> list[dict[str, Any]]:
    return resource_history.load_records(tmp_path)


def _record(key: str, **fields: Any) -> dict[str, Any]:
    measured = {"peak_memory_mb": None, "wall_s": None, "solo": None}
    return {
        "key": {"target": key, "phase": "p", "flags": [], "test_run": ""},
        "container_peak_delta_mb": None,
        "finished_at": utc_now_rfc3339(),
        **measured,
        **fields,
    }


@linux_only
def test_command_records_every_field_and_keeps_its_exit_code(run, tmp_path):
    result = run(
        _python("import time; b = bytearray(16 << 20); time.sleep(0.6); raise SystemExit(3)")
    )

    assert result.returncode == 3
    (record,) = _history(tmp_path)
    # Endpoint admission also records the Job thread count.
    assert set(record) == RECORD_FIELDS | {"threads", "job"}
    assert record["key"] == {"target": "test", "phase": "echo_tool", "flags": [], "test_run": ""}
    assert record["outcome"] == "exit_nonzero" and record["returncode"] == 3
    assert record["peak_rss_mb"] >= 16
    assert record["peak_memory_mb"] >= record["peak_rss_mb"]
    assert record["peak_swap_mb"] is not None
    assert record["peak_memory_with_swap_mb"] >= record["peak_memory_mb"]
    assert record["cpu_user_s"] is not None and record["wall_s"] >= 0.6
    assert record["sample_interval_s"] == 0.25


# A child forked by a non-main thread. The thread stays alive in ``wait()`` for
# the whole sampling window: Linux reparents a dead thread's children to a live
# one, which the main thread's ``children`` file would already list.
_THREAD_CHILD = """
import subprocess, sys, threading, time

CHILD = (
    "import sys; b = bytearray(64 << 20); b[::4096] = bytes(len(b[::4096])); "
    "print('ready', flush=True); sys.stdin.read()"
)
spawned = []
ready = threading.Event()


def spawn():
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    spawned.append(child)
    child.stdout.readline()
    ready.set()
    child.wait()


worker = threading.Thread(target=spawn)
worker.start()
ready.wait()
time.sleep(1.0)
spawned[0].stdin.close()
worker.join()
"""


@linux_only
def test_child_of_a_non_main_thread_counts_toward_peak(run, tmp_path):
    run(_python(_THREAD_CHILD))

    (record,) = _history(tmp_path)
    assert record["peak_rss_mb"] >= 64


@linux_only
@pytest.mark.parametrize("on_tmpfs", [True, False], ids=["tmpfs", "disk"])
def test_tmpdir_counts_as_memory_only_on_tmpfs(run, tmp_path, monkeypatch, on_tmpfs):
    monkeypatch.setattr(job_resources, "tmpdir_in_memory", lambda _path: on_tmpfs)
    code = (
        "import os, time\n"
        "with open(os.path.join(os.environ['TMPDIR'], 'big'), 'wb') as f: f.write(b'x' * (32 << 20))\n"
        "print(os.environ['TMPDIR']); time.sleep(0.6)"
    )
    result = run(_python(code))

    (record,) = _history(tmp_path)
    assert record["peak_tmp_mb"] >= 32
    if on_tmpfs:
        assert record["peak_memory_mb"] >= record["peak_tmp_mb"] + 5
    else:
        assert record["peak_memory_mb"] == record["peak_rss_mb"]
    assert not Path(result.stdout.strip()).exists(), "the Job's TMPDIR is removed afterwards"


@linux_only
def test_tmpfs_detection_uses_the_longest_mount_point(tmp_path, monkeypatch):
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_bytes(
        b"1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
        b"2 1 0:2 / /tmp rw - tmpfs tmpfs rw\n"
        b"3 2 8:2 / /tmp/disk rw - ext4 /dev/sda2 rw\n"
        b"4 1 0:3 / /my\\040tmp rw - tmpfs tmpfs rw\n"
    )
    # Private seam: the kernel's mountinfo path is fixed; the test points it at a fixture.
    monkeypatch.setattr(job_resources, "_MOUNTINFO", mountinfo)

    assert job_resources.tmpdir_in_memory(Path("/tmp/a")) is True
    assert job_resources.tmpdir_in_memory(Path("/tmp/disk/a")) is False
    assert job_resources.tmpdir_in_memory(Path("/tmpx/a")) is False
    assert job_resources.tmpdir_in_memory(Path("/my tmp/a")) is True
    mountinfo.unlink()
    assert job_resources.tmpdir_in_memory(Path("/tmp/a")) is False


@linux_only
def test_synth_stages_record_yosys_and_openroad_phases(flow, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("yosys", "openroad"):
        (bin_dir / tool).symlink_to(os.path.realpath(sys.executable))
    stage = "import time; b = bytearray({mb} << 20); time.sleep(0.6)"
    with (
        patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}),
        job_resources.resource_phase("core", "synth", split=job_resources.SYNTH_PHASES),
    ):
        for tool, mb in (("yosys", 8), ("openroad", 24)):  # one command per tool
            assert _execute(flow, [tool, "-c", stage.format(mb=mb)]).returncode == 0

    records = {record["key"]["phase"]: record for record in _history(tmp_path)}
    assert set(records) == {"synth", "yosys", "openroad"}
    assert 24 <= records["openroad"]["peak_rss_mb"] < records["synth"]["peak_rss_mb"] + 1
    assert 8 <= records["yosys"]["peak_rss_mb"] < records["openroad"]["peak_rss_mb"]
    for phase in ("yosys", "openroad"):
        assert records[phase]["wall_s"] >= 0.25 and records[phase]["cpu_user_s"] is not None


def _synth_tool_fakes(tmp_path: Path, monkeypatch, argv_log: Path) -> SimpleNamespace:
    """Shell stand-ins that leave each tool's outputs; returns a physical plan for them."""
    outputs = {
        "sv2v": "sv2v_converted.v",
        "yosys": "stat_core.txt premap_check_core.txt check_core.txt synth_core.v yosys.log",
        "openroad": "reports/timing/overall.rpt reports/timing/overall.csv.rpt openroad_core.v",
    }
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool, names in outputs.items():
        script = f'#!/bin/sh\necho "{tool} $@" >> {argv_log}\n'
        script += "".join(f"echo x > {name}\n" for name in names.split())
        (bin_dir / tool).write_bytes(script.encode())
        (bin_dir / tool).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    pdk = tmp_path / "lib" / "nangate45"
    pdk.mkdir(parents=True)
    for name in ("cells.lib", "Nangate45_tech.lef", "Nangate45_stdcell.lef", "Nangate45.rc"):
        (pdk / name).write_text("library(cells) {}\n")
    monkeypatch.setenv("PRJ_LIB_DIR", str(tmp_path / "lib"))
    (tmp_path / "build" / "reports" / "timing").mkdir(parents=True)
    spec = SimpleNamespace(
        timing=SimpleNamespace(mode="physical"),
        frontend="sv2v",
        design_name="core",
        liberty=pdk / "cells.lib",
        sources=(),
        inc_dirs=(),
        defines=(),
    )
    return SimpleNamespace(build_dir=tmp_path / "build", spec=spec)


@linux_only
def test_synth_history_threads_equal_the_openroad_thread_count(tmp_path, monkeypatch):
    from booley.flows.memory_admission import fixed_job_threads

    synth = AsicSynthesizeFlow()
    with patch.dict(os.environ, _flow_env()):
        adapter_call(synth).parse_args(["--target", "core", "--work-dir", str(tmp_path)])
    synth.begin_invocation()
    synth._execution_role = "baseline"  # no reuse slot
    argv_log = tmp_path / "tools.argv"
    plan = _synth_tool_fakes(tmp_path, monkeypatch, argv_log)
    job_resources.label_commands("core", "synth")

    with fixed_job_threads(3), job_resources.judged_commands() as commands:
        # Private seam: the synth stages run only after Yosys configuration.
        synth._run_synth_stages("core", plan, None, commands)

    ran = argv_log.read_text(encoding="utf-8").splitlines()
    assert ran[-1] == "openroad -threads 3 -no_init -exit run_openroad.tcl"
    records = _history(tmp_path)
    assert records
    assert {record["threads"] for record in records} == {3}


@linux_only
def test_synth_kill_line_in_a_stage_log_is_an_own_kill(tmp_path, monkeypatch):
    synth = AsicSynthesizeFlow()
    with patch.dict(os.environ, _flow_env()):
        adapter_call(synth).parse_args(["--target", "core", "--work-dir", str(tmp_path)])
    synth.begin_invocation()
    synth._execution_role = "baseline"  # no reuse slot
    plan = _synth_tool_fakes(tmp_path, monkeypatch, tmp_path / "tools.argv")
    # Yosys outlives a helper the OOM killer took, and says so only in its log.
    (tmp_path / "bin" / "yosys").write_bytes(b"#!/bin/sh\n/bin/sleep 0.05\necho Killed\nexit 1\n")
    _oom_counter(monkeypatch, iter([0, 0, 0, 1]), iter([0, 0, 0, 0]))

    with job_resources.judged_commands() as commands:
        # Private seam: the synth stages run only after Yosys configuration.
        run = synth._run_synth_stages("core", plan, None, commands)

    assert run.result.oom_killed


def test_unmeasurable_values_are_absent_not_zero(run, tmp_path, monkeypatch):
    monkeypatch.setattr(job_resources, "process_tree", lambda pid, **_: None)
    # Private seam: host readings; the test fixes what the kernel would report.
    monkeypatch.setattr(job_resources, "_children_rusage", lambda: None)
    monkeypatch.setattr(
        job_resources, "cgroup_memory_events", lambda: job_resources.MemoryEvents(None, None)
    )
    monkeypatch.setattr(job_resources, "_container_memory_bytes", lambda: None)

    assert run(_python("pass")).returncode == 0

    (record,) = _history(tmp_path)
    for field in ("peak_rss_mb", "peak_memory_mb", "cpu_user_s", "oom_kill_delta"):
        assert record[field] is None, field
    assert record["container_peak_delta_mb"] is None
    assert record["peak_tmp_mb"] == 0


def _short_child_mib() -> int:
    """A size that beats this process's own peak: a reaped child's peak counts its parent's."""
    import resource  # POSIX only; the callers are Linux-only

    return (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss >> 10) + 64


def _short_child(mib: int) -> list[str]:
    """A wrapper whose grandchild allocates and touches *mib* MiB and exits before it does."""
    allocate = f'b = b"x" * ({mib} << 20)'
    return _python(
        f"import subprocess, sys; subprocess.run([sys.executable, '-c', {allocate!r}], check=True)"
    )


@linux_only
@pytest.mark.parametrize(
    ("sampled_extra_mib", "observed"),
    [(None, False), (None, True), (256, False)],
    ids=["short-child", "short-child-observed", "sampled-higher"],
)
def test_peak_folds_in_a_child_that_exited_between_samples(
    flow, tmp_path, monkeypatch, sampled_extra_mib, observed
):
    child_mib = _short_child_mib()
    sampled_mib = None if sampled_extra_mib is None else child_mib + sampled_extra_mib

    def tree(pid, **_):
        if sampled_mib is None:  # what a 0.25 s sampler sees of a child that exits between samples
            return {}
        return {pid: job_resources._Proc("python", sampled_mib << 20, 0, 0)}

    # Private seam: the host /proc sample.
    monkeypatch.setattr(job_resources, "process_tree", tree)
    monkeypatch.setattr(job_resources, "tmpdir_in_memory", lambda _path: False)
    monkeypatch.setattr(os, "sysconf", lambda _name: 100, raising=False)
    progress = TerminalProgress("echo", "test", tmp_path, stream=io.StringIO())
    with contextlib.ExitStack() as stack:
        if observed:  # an installed progress sink makes the command reap through poll()
            stack.enter_context(progress.installed())
        stack.enter_context(job_resources.resource_phase("test", "short"))
        assert _execute(flow, _short_child(child_mib)).returncode == 0

    (record,) = _history(tmp_path)
    for field in ("peak_rss_mb", "peak_memory_mb"):
        if sampled_mib is None:
            assert record[field] is not None and record[field] >= child_mib, field
        else:
            assert record[field] == float(sampled_mib), field


@linux_only
def test_concurrent_commands_keep_their_own_kernel_peaks(flow, tmp_path, monkeypatch):
    monkeypatch.setattr(job_resources, "process_tree", lambda pid, **_: {})
    monkeypatch.setattr(job_resources, "tmpdir_in_memory", lambda _path: False)
    child_mib = _short_child_mib()
    ready, release = tmp_path / "ready", tmp_path / "release"
    waiter = _python(
        "import pathlib, time\n"
        f"pathlib.Path({str(ready)!r}).write_text('go')\n"
        f"end = time.monotonic() + {hang_guard_s()}\n"
        f"while not pathlib.Path({str(release)!r}).exists() and time.monotonic() < end:\n"
        "    time.sleep(0.02)\n"
    )

    def run_b() -> None:
        with job_resources.resource_phase("test", "b"):
            _execute(flow, waiter)

    other = threading.Thread(target=run_b)
    other.start()
    try:
        deadline = time.monotonic() + hang_guard_s()
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists(), "the concurrent command never started"
        with job_resources.resource_phase("test", "a"):
            assert _execute(flow, _short_child(child_mib)).returncode == 0
    finally:
        release.write_text("go")
        other.join(timeout=hang_guard_s())
    assert not other.is_alive()

    by_phase = {r["key"]["phase"]: r for r in _history(tmp_path)}
    assert by_phase["a"]["peak_rss_mb"] >= child_mib
    # B is reaped after A's child; a process-wide fold would hand B A's peak.
    assert by_phase["b"]["peak_rss_mb"] is None


@posix_only
def test_a_child_reaped_by_someone_else_reports_no_kernel_peak():
    child = job_resources.MeasuredPopen(_python("pass"))
    os.waitpid(child.pid, 0)  # the reaper that wins the race

    assert child.wait(timeout=hang_guard_s()) == 0
    assert child.reaped_peak_bytes is None


@linux_only
def test_kernel_peak_is_reported_in_bytes_and_absent_when_zero():
    assert job_resources._kernel_peak_bytes(0) is None
    assert job_resources._kernel_peak_bytes(2048) == 2048 * 1024


def test_swapped_job_records_peak_swap_and_its_next_estimate_includes_it(
    run, tmp_path, monkeypatch
):
    from booley.flows.job_estimates import ResourceEstimator
    from booley.runtime.resource_history import HistoryKey

    mib = 1 << 20
    samples = iter([(400 * mib, 0)])  # then every sample: 200 resident, 300 swapped out

    def tree(pid, **_):
        resident, swapped = next(samples, (200 * mib, 300 * mib))
        return {pid: job_resources._Proc("echo", resident, 0, 0, swapped)}

    # Private seam: the host /proc sample; the test fixes what the kernel would report.
    monkeypatch.setattr(job_resources, "process_tree", tree)
    monkeypatch.setattr(job_resources, "tmpdir_in_memory", lambda _path: False)
    # Windows has no os.sysconf; the sampled CPU ticks need the clock rate.
    monkeypatch.setattr(os, "sysconf", lambda _name: 100, raising=False)

    assert run(_python("pass")).returncode == 0

    (record,) = _history(tmp_path)
    assert record["peak_rss_mb"] == 400.0
    assert record["peak_swap_mb"] == 300.0
    # Per sample (200 + 300), not the sum of the two peaks (400 + 300).
    assert record["peak_memory_with_swap_mb"] == 500.0
    estimate = ResourceEstimator(_history(tmp_path), memory_margin=1.25).estimate_keys(
        [HistoryKey("test", "echo_tool", (), "")]
    )
    assert estimate.phases[0].memory_mb.value == 625.0


def test_read_swap_bytes_parses_vmswap(tmp_path):
    (tmp_path / "42").mkdir()
    status = tmp_path / "42" / "status"
    status.write_bytes(b"Name:\tx\nVmRSS:\t  10 kB\nVmSwap:\t    2048 kB\n")

    assert job_resources._read_swap_bytes(42, proc_root=tmp_path) == 2 * 1024 * 1024

    status.write_bytes(b"Name:\tx\nVmRSS:\t  10 kB\n")  # a kernel thread has no VmSwap
    assert job_resources._read_swap_bytes(42, proc_root=tmp_path) is None
    assert job_resources._read_swap_bytes(43, proc_root=tmp_path) is None


def test_a_failed_monitor_start_does_not_leave_later_windows_counted_as_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    monitor = job_resources.JobResourceMonitor()
    try:

        def no_thread() -> None:
            raise RuntimeError("can't start new thread")

        # The sampler thread's start is the call that fails; nothing public starts it alone.
        monkeypatch.setattr(monitor._thread, "start", no_thread)
        with pytest.raises(RuntimeError, match="new thread"):
            monitor.start(os.getpid())

        # The process-wide busy counter has no public reader.
        assert job_resources._IN_PROCESS.enter() is not None  # nothing else is active
        job_resources._IN_PROCESS.leave(None)  # the busy counter has no public reader
    finally:
        shutil.rmtree(monitor.tmp_dir, ignore_errors=True)


def _oom_counter(monkeypatch, counts, limit=None) -> None:
    """The container reads *counts* of OOM kills in turn, and *limit* of Sandbox-limit events.

    Without *limit* the Sandbox reached its limit as often as it saw a kill.
    """

    def events() -> job_resources.MemoryEvents:
        kills = next(counts)
        return job_resources.MemoryEvents(kills, kills if limit is None else next(limit))

    monkeypatch.setattr(job_resources, "cgroup_memory_events", events)


_MAKE_KILLED = (
    "import sys; sys.stderr.write('make: *** [Makefile:3: all] Killed\\n'); raise SystemExit(2)"
)
_COMPILER_KILLED = (
    "print('g++: fatal error: Killed signal terminated program cc1plus')\n"
    "print('make: *** [obj.o] Error 1')\n"
    "raise SystemExit(2)"
)


@pytest.mark.parametrize(
    ("code", "returncode", "oom_killed", "oom_blamed", "outcome"),
    [
        ("raise SystemExit(0)", 0, False, None, "exit_zero"),
        # Another Job's OOM kill is not blamed on the command's own failure.
        ("raise SystemExit(1)", 1, False, False, "exit_nonzero"),
        pytest.param(SELF_SIGKILL, None, True, True, "oom_kill", marks=posix_only),
        (_MAKE_KILLED, 2, True, None, "oom_kill"),
        (_COMPILER_KILLED, 2, True, None, "oom_kill"),
    ],
    ids=["exit-zero", "own-failure", "sigkill", "make-killed", "compiler-killed"],
)
def test_oom_blame_follows_the_commands_own_evidence(
    flow, tmp_path, monkeypatch, code, returncode, oom_killed, oom_blamed, outcome
):
    _oom_counter(monkeypatch, iter([0, 1]))

    result = _execute(flow, _python(code))

    if returncode is not None:
        assert result.returncode == returncode
    assert result.oom_killed is oom_killed
    if oom_blamed is not None:
        assert result.oom_blamed is oom_blamed
    (record,) = _history(tmp_path)
    assert (record["outcome"], record["oom_kill_delta"]) == (outcome, 1)


@pytest.mark.parametrize(
    ("judged", "result", "outcome", "lower_bound"),
    [
        (None, {"returncode": 3}, "exit_nonzero", None),
        (True, {"returncode": 3, "timed_out": True}, "timeout", None),
        # ADR 0087: 1.5 x the peak with swap (3000 MiB), above the held 2048 MiB.
        (True, {"returncode": 3, "oom_killed": True}, "oom_kill", 4500.0),
        (True, {"returncode": 3}, "exit_zero", None),
        (False, {"returncode": 0}, "exit_nonzero", None),
    ],
    ids=["unjudged", "timeout", "oom-kill", "judged-success", "judged-failure"],
)
def test_judged_commands_follow_the_judgment_except_for_stops(
    tmp_path, judged, result, outcome, lower_bound
):
    label = job_resources.ResourceLabel("test", "echo_tool")
    process = SimpleNamespace(
        **{
            "timed_out": False,
            "oom_killed": False,
            "host_oom_kill": False,
            "duration_s": 1.0,
            **result,
        }
    )
    mib = 1 << 20
    usage = job_resources.Usage(
        peak_rss=1024 * mib, peak_memory=1024 * mib, peak_with_swap=3000 * mib
    )
    measurement = job_resources.JobMeasurement(
        0.25, usage, {}, None, None, None, held_reservation_mb=2048.0
    )

    with job_resources.judged_commands() as commands:
        job_resources.record_command("flow", label, (), measurement, process)
        assert _history(tmp_path) == []  # held until the block ends
        if judged is not None:
            commands.judge(judged)
            commands.judge(not judged, command=5)  # no such command: ignored

    (record,) = _history(tmp_path)
    assert (record["outcome"], record["returncode"]) == (outcome, result["returncode"])
    assert record["oom_lower_bound_mb"] == lower_bound


@posix_only
def test_own_kill_without_a_sandbox_limit_oom_is_a_host_kill(flow, tmp_path, monkeypatch):
    # The kill counter rose but the Sandbox never reached its own limit.
    _oom_counter(monkeypatch, iter([0, 1]), iter([0, 0]))

    with memory_admission.held_claim(_held_token(4096.0)):
        result = _execute(flow, _python(SELF_SIGKILL))

    assert result.oom_killed and result.host_oom_kill and result.oom_blamed
    (record,) = _history(tmp_path)
    assert record["outcome"] == "host_oom_kill"
    assert record["oom_lower_bound_mb"] is None


def _held_token(reservation_mb: float | None) -> Any:
    """A stand-in for the slot token of a Job holding *reservation_mb* (``None``: no claim)."""
    if reservation_mb is None:
        return None
    return SimpleNamespace(memory=MemoryClaim(budget_mb=8192.0, reservation_mb=reservation_mb))


@posix_only
@pytest.mark.parametrize("held", [None, 4096.0], ids=["alone", "held"])
def test_own_kill_with_a_sandbox_limit_oom_is_not_a_host_kill(flow, tmp_path, monkeypatch, held):
    _oom_counter(monkeypatch, iter([0, 1]), iter([0, 1]))

    with memory_admission.held_claim(_held_token(held)):
        result = _execute(flow, _python(SELF_SIGKILL))

    assert result.oom_killed and not result.host_oom_kill
    (record,) = _history(tmp_path)
    assert record["outcome"] == "oom_kill"
    # The bound sits apart: the measured peaks stay what was measured, below it.
    peak = record["peak_memory_with_swap_mb"]
    assert peak is not None and record["peak_memory_mb"] is not None
    assert record["peak_memory_mb"] <= peak
    # ADR 0087: 1.5 x the larger of the peak and the held reservation. A
    # self-kill can exit before a sample sees its memory, so the peak may be 0.
    assert record["oom_lower_bound_mb"] == round(1.5 * max(peak, held or 0.0), 1)
    if held is not None:
        # 1.5 x the held 4096 MiB, above the self-killed peak.
        assert record["oom_lower_bound_mb"] == 6144.0 > peak


@posix_only
def test_oom_lower_bound_uses_the_reservation_held_at_reap(flow, tmp_path, monkeypatch):
    _oom_counter(monkeypatch, iter([0, 1]), iter([0, 1]))
    token = _held_token(4096.0)

    with memory_admission.held_claim(token), job_resources.judged_commands() as commands:
        _execute(flow, _python(SELF_SIGKILL))
        # A phase end after the reap shrinks the claim before the record is written.
        token.memory = MemoryClaim(budget_mb=8192.0, reservation_mb=1024.0)
        commands.judge(False)

    (record,) = _history(tmp_path)
    assert record["oom_lower_bound_mb"] == 6144.0


def test_unreadable_limit_count_is_not_a_host_kill():
    assert job_resources.host_oom_kill(_measurement(limit=0))
    assert not job_resources.host_oom_kill(_measurement(limit=2))
    assert not job_resources.host_oom_kill(_measurement(limit=None))


def test_nonzero_exit_without_a_kill_sign_is_no_kill_of_either_kind(flow, tmp_path, monkeypatch):
    # The counter rose (another Job's kill), but this command only failed.
    _oom_counter(monkeypatch, iter([0, 1]), iter([0, 0]))

    result = _execute(flow, _python("raise SystemExit(1)"))

    assert not result.oom_killed and not result.host_oom_kill
    (record,) = _history(tmp_path)
    assert record["outcome"] == "exit_nonzero"


def test_shell_child_kill_report_is_a_kill_sign():
    cases = [
        ("/work/build.sh: line 12: 4242 Killed                  g++ -c a.cc\n", True),
        ("/work/my scripts/build.sh: line 3: 99 Killed  sh x.sh\n", True),
        ("bash: line 1: 2741064 Killed                     sh self.sh\n", True),
        ("Killed\n", True),
        # Only a whole line is a report; a mention mid-line proves nothing.
        ("echo Killed the process\n", False),
        ("note: Killed is a word\n", False),
    ]
    for stderr, expected in cases:
        result = SubprocessResult(returncode=1, stderr=stderr)

        killed = job_resources.own_oom_kill(_measurement(), result, cancelled=False)

        assert killed is expected, stderr


def test_fresh_kill_log_of_the_command_is_a_kill_sign(tmp_path):
    log = tmp_path / "runme.log"
    log.write_text('rdiArgs.sh: line 57: 77 Killed "$RDI_PROG"\n', encoding="utf-8", newline="\n")
    result = SubprocessResult(returncode=1, stderr="make: *** Error 1")
    now = time.time()

    def killed(**options: Any) -> bool:
        return job_resources.own_oom_kill(_measurement(), result, cancelled=False, **options)

    assert killed(kill_logs=[log], since=now - 60)
    # A previous run's log, a missing log and no log at all show no kill.
    assert not killed(kill_logs=[log], since=now + 60)
    assert not killed(kill_logs=[tmp_path / "absent.log"], since=0)
    assert not killed()


def test_a_run_log_the_command_wrote_makes_its_failure_an_own_kill(flow, tmp_path, monkeypatch):
    # Vivado writes bash's kill report to runme.log, not to the command's streams.
    _oom_counter(monkeypatch, iter([0, 1]), iter([0, 0]))
    log = tmp_path / "runme.log"
    writes_log = (
        f"open({str(log)!r}, 'w').write('rdiArgs.sh: line 57: 77 Killed \"$RDI_PROG\"\\n');"
        "raise SystemExit(1)"
    )

    with job_resources.resource_phase("test", "fpga_impl", kill_logs=(log,)):
        result = _execute(flow, _python(writes_log))

    assert result.oom_killed and result.host_oom_kill
    (record,) = _history(tmp_path)
    assert record["outcome"] == "host_oom_kill"


def test_a_stale_run_log_does_not_blame_the_next_command(flow, tmp_path, monkeypatch):
    _oom_counter(monkeypatch, iter([0, 1]), iter([0, 0]))
    log = tmp_path / "runme.log"
    log.write_text('rdiArgs.sh: line 57: 77 Killed "$RDI_PROG"\n', encoding="utf-8", newline="\n")
    long_ago = time.time() - 3600
    os.utime(log, (long_ago, long_ago))

    with job_resources.resource_phase("test", "fpga_impl", kill_logs=(log,)):
        result = _execute(flow, _python("raise SystemExit(1)"))

    assert not result.oom_killed


@posix_only
def test_unreadable_counter_or_timeout_is_never_oom_killed(flow, tmp_path, monkeypatch):
    # An unreadable counter proves nothing, even for a command that killed itself.
    _oom_counter(monkeypatch, iter([None, None]))
    assert not _execute(flow, _python(SELF_SIGKILL)).oom_killed

    # Booley's own timeout kill is not the OOM killer's.
    _oom_counter(monkeypatch, iter([0, 1]))
    timed_out = _execute(
        flow, _python("import time; time.sleep(30)"), timeout=math.ceil(scaled(1))
    )
    assert timed_out.timed_out and not timed_out.oom_killed
    assert [record["oom_lower_bound_mb"] for record in _history(tmp_path)] == [None, None]


def _measurement(
    delta: int | None = 1, kills: int = 0, limit: int | None = None
) -> job_resources.JobMeasurement:
    return job_resources.JobMeasurement(
        interval_s=1.0,
        overall=job_resources.Usage(),
        phases={},
        cpu_s=None,
        oom_kill_delta=delta,
        solo=None,
        descendant_kills=kills,
        limit_oom_delta=limit,
    )


@pytest.mark.parametrize(
    ("result", "kills", "expected"),
    [
        (SubprocessResult(returncode=137), 0, True),
        (
            SubprocessResult(
                returncode=1, stderr="x\n%Error: Verilator threw signal 9.  Suggest\n"
            ),
            0,
            True,
        ),
        (SubprocessResult(returncode=1), 1, True),
        # A command that exited 0 is never blamed, whatever it reported or printed.
        (SubprocessResult(returncode=0), 1, False),
        (SubprocessResult(returncode=0, stderr="make: *** [x] Killed\n"), 0, False),
        # A kill Booley's timeout sent is not the OOM killer's.
        (SubprocessResult(returncode=-9, timed_out=True), 1, False),
        (
            SubprocessResult(returncode=1, timed_out=True, stdout="make: *** [x] Killed\n"),
            0,
            False,
        ),
        # The launcher's line starts its own line; a mention mid-line proves nothing.
        (SubprocessResult(returncode=2, stdout="echo make: *** [x] Killed\n"), 0, False),
    ],
)
def test_own_oom_kill_evidence_rules(result, kills, expected):
    assert (
        job_resources.own_oom_kill(_measurement(kills=kills), result, cancelled=False) is expected
    )


@posix_only
def test_command_killed_by_a_cancelled_scope_is_not_oom_killed(flow, tmp_path, monkeypatch):
    _oom_counter(monkeypatch, iter([0, 1]))
    started, cancelled = tmp_path / "started", threading.Event()
    scope = SupervisedExecutionScope(None, tmp_path / ".booley", cancelled.is_set)

    def cancel_once_running() -> None:
        deadline = time.monotonic() + hang_guard_s()
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        cancelled.set()

    canceller = threading.Thread(target=cancel_once_running)
    canceller.start()
    try:
        with supervised_execution_scope(scope), memory_admission.held_claim(_held_token(4096.0)):
            result = _execute(
                flow,
                # Ignores SIGTERM, so the cancellation ends in SIGKILL, sent by Booley.
                _python(
                    "import pathlib, signal, time\n"
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                    f"pathlib.Path({str(started)!r}).touch()\n"
                    "time.sleep(30)"
                ),
            )
    finally:
        canceller.join()

    assert result.returncode != 0 and not result.oom_killed
    (record,) = _history(tmp_path)
    assert record["oom_lower_bound_mb"] is None


@linux_only
def test_oom_killed_simulator_counts_as_its_commands_oom_kill(flow, tmp_path, monkeypatch):
    _oom_counter(monkeypatch, iter([0, 1]))
    booley_dir = tmp_path / ".booley"
    (booley_dir / "config").mkdir(parents=True, exist_ok=True)
    (booley_dir / "config" / "booley.toml").write_text("", encoding="utf-8")
    monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    monkeypatch.setenv("PYTHONPATH", str(Path(job_resources.__file__).parents[2]))
    # What a simulator adapter does: supervise the simulator, then exit by verdict.
    adapter = f"""
import os, sys
from pathlib import Path
from booley.flows.sim.backends.supervision import SimulatorLaunch, run_supervised

run_cwd = Path({str(tmp_path / "run")!r})
run_cwd.mkdir()
launch = SimulatorLaunch(
    label="fake",
    command=[sys.executable, "-c", {SELF_SIGKILL!r}],
    run_cwd=run_cwd,
    env=dict(os.environ),
    timeout_s={hang_guard_s()},
)
run_supervised(launch)
raise SystemExit(1)
"""

    result = _execute(flow, _python(adapter))

    assert result.returncode == 1 and result.oom_killed


@linux_only
def test_concurrent_commands_fall_back_to_sampled_cpu(run, tmp_path):
    # Private seam: another command of this Job running in this process cannot be
    # started from the test without a second Flow thread.
    in_process = job_resources._IN_PROCESS
    ticket = in_process.enter()
    try:
        run(
            # Burn CPU time, not wall time, so a loaded host cannot starve the check.
            _python("import time\nwhile time.process_time() < 0.8: pass")
        )
    finally:
        in_process.leave(ticket)

    (record,) = _history(tmp_path)
    assert record["solo"] is not True
    # Sampling misses the last interval and a loaded host stretches it: only
    # the fallback itself (a measured, nonzero value) is deterministic.
    assert record["cpu_user_s"] > 0


def test_history_failure_never_changes_the_result(run, monkeypatch):
    def broken(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(job_resources, "append_records", broken)
    assert run(_python("raise SystemExit(4)")).returncode == 4


@pytest.mark.parametrize("others", [False, True, None])
def test_solo_runs_record_container_delta(run, tmp_path, monkeypatch, others):
    # Private seam: host readings; the test fixes what the kernel would report.
    monkeypatch.setattr(job_resources, "_other_jobs_hold_slots", lambda: others)
    readings = iter([100 << 20, *([140 << 20] * 50)])
    monkeypatch.setattr(job_resources, "_container_memory_bytes", lambda: next(readings))

    run(_python("pass"))

    (record,) = _history(tmp_path)
    assert record["solo"] is (None if others is None else not others)
    assert record["container_peak_delta_mb"] == (40.0 if others is False else None)


def _proc_argv() -> list[str]:
    return Path("/proc/self/cmdline").read_text().split("\0")[:-1]


@linux_only
def test_other_jobs_are_holders_from_another_process(tmp_path, monkeypatch):
    from booley.runtime import job_slots

    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "slots"))
    store = job_slots.SlotStore(tmp_path / "slots")
    # Private seam: the solo flag of a record is this check's only public effect, and a
    # record cannot show the "own slot" and "inherited slot" cases the test separates.
    holders = job_resources._other_jobs_hold_slots
    assert holders() is False
    token = store.acquire(
        job_slots.CLASS_MEMORY,
        pid=os.getpid(),
        argv=_proc_argv(),
        memory=job_slots.MemoryClaim(budget_mb=1024, run_alone=True),
    )
    assert token.is_holder
    assert holders() is False, "this process's own slot"
    monkeypatch.setattr(job_resources.os, "getpid", lambda: token.pid + 1)
    assert holders() is True
    monkeypatch.setattr(job_resources.os, "getppid", lambda: token.pid)
    assert holders() is False, "a baseline child's inherited slot"
    monkeypatch.undo()
    store.release(token)

    # Corrupt admission.db returns None (unknown) rather than falsely reporting solo=True.
    from booley.runtime import admission_db

    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "corrupt-slots"))
    bad_db = admission_db.slots_db_path(tmp_path / "corrupt-slots")
    bad_db.parent.mkdir(parents=True, exist_ok=True)
    bad_db.write_bytes(b"not-a-sqlite-database")
    assert holders() is None


def _label_seen(flow_object, method: str, *args: Any) -> job_resources.ResourceLabel | None:
    # Private seam: a built-in Flow labels its command only inside its run step,
    # which needs its EDA tool; the step is called directly with the launcher replaced.
    seen: list[job_resources.ResourceLabel | None] = []

    def execute(*_args, **_kwargs):
        seen.append(job_resources.current_label())
        return SubprocessResult(returncode=0)

    with (
        patch.object(flow_object, "_execute_boundary", side_effect=execute),
        patch.object(flow_object, "_get_timeout", return_value=60),
        # Only synth builds its commands from a configured plan.
        patch.object(
            flow_object,
            "_stage_commands",
            return_value=(SimpleNamespace(tool="sv2v", argv=(sys.executable,)),),
            create=True,
        ),
    ):
        getattr(flow_object, method)(*args)
    return seen[0]


def _recorded_keys(
    label: job_resources.ResourceLabel | None, phases: dict[str, job_resources.Usage] | None = None
) -> list[Any]:
    """History keys of the records one successful command with *label* writes."""
    from booley.runtime.resource_history import history_key

    assert label is not None
    result = SimpleNamespace(returncode=0, timed_out=False, duration_s=1.0, oom_killed=False)
    measurement = job_resources.JobMeasurement(
        0.25, job_resources.Usage(), phases or {}, None, None, None
    )
    return [
        history_key(record)
        for record in job_resources.history_records("flow", label, (), measurement, result)
    ]


@pytest.mark.parametrize(
    ("flow_class", "method", "phase", "flow_name", "split"),
    [
        # Private seam: each method is the Flow's run step; see _label_seen.
        pytest.param(LintFlow, "_run_linter", "lint", "lint", None, id="lint"),
        pytest.param(FpgaImplFlow, "_run_vivado", "fpga_impl", "fpga", None, id="fpga"),
        pytest.param(
            AsicSynthesizeFlow,
            "_run_synth_stages",
            "synth",
            "synth",
            job_resources.SYNTH_PHASES,
            id="synth",
        ),
    ],
)
def test_flows_label_their_commands_and_requests_map_to_their_keys(
    tmp_path, flow_class, method, phase, flow_name, split
):
    from booley.flows.job_estimates import JobRequest, phase_keys

    flow = flow_class()
    args: tuple[Any, ...] = ("core", ["make"], 4096)  # these Flows take the command itself
    if flow_class is AsicSynthesizeFlow:  # synth takes a configured plan and the judged commands
        flow.begin_invocation()
        spec = SimpleNamespace(
            timing=SimpleNamespace(mode="logical"), frontend="sv2v", design_name="core"
        )
        plan = SimpleNamespace(build_dir=tmp_path, spec=spec)
        args = ("core", plan, 4096, job_resources.JudgedCommands())
    label = _label_seen(flow, method, *args)
    logs = tuple(tmp_path / f"{tool}.log" for tool in ("sv2v", "yosys", "openroad"))
    assert label == job_resources.ResourceLabel(
        "core", phase, split=split, source_bytes=4096, kill_logs=logs if split else ()
    )
    assert job_resources.current_label() is None

    # Synthesis also records a split tool row; a request plans the whole command or the tools.
    recorded = _recorded_keys(label, {"yosys": job_resources.Usage()} if split else None)
    assert list(phase_keys(JobRequest(flow_name, "core"))) == recorded[:1]
    assert [key.phase for key in recorded[1:]] == (["yosys"] if split else [])
    if split:
        assert (
            list(phase_keys(JobRequest(flow_name, "core", split_phases=("yosys",))))
            == (recorded[1:])
        )


@linux_only
def test_custom_flow_request_maps_to_its_flow_name_key(run, tmp_path):
    from booley.flows.job_estimates import JobRequest, phase_keys

    assert run(_python("pass")).returncode == 0

    (record,) = _history(tmp_path)
    assert list(phase_keys(JobRequest("echo_tool", "test"))) == [
        resource_history.history_key(record)
    ]


def test_simulation_stages_label_build_and_run_commands():
    observe_stage("tb", "building")
    assert job_resources.current_label() == job_resources.ResourceLabel("tb", "sim_build")
    observe_stage("tb", "executing", tests=("smoke", "irq"))
    assert job_resources.current_label() == job_resources.ResourceLabel(
        "tb", "sim_run", ("smoke", "irq")
    )
    job_resources.clear_label()


@pytest.mark.parametrize(
    ("coverage", "trace", "flags"), [(False, False, ()), (True, True, ("coverage", "trace"))]
)
def test_simulation_flags_key_the_history(coverage, trace, flags):
    sim = SimulateFlow()
    sim._args = type("Request", (), {"coverage": coverage, "trace": trace})()
    # Private seam: the flags key a record only when the Simulation Flow runs a simulator.
    assert sim._resource_flags() == flags


def _append_many(booley_dir: str, writer: int) -> None:
    for index in range(10):
        resource_history.append_records(Path(booley_dir), [_record(f"w{writer}-{index}")])


def test_parallel_writers_never_lose_or_corrupt_records(tmp_path):
    context = multiprocessing.get_context("spawn")
    writers = [context.Process(target=_append_many, args=(str(tmp_path), n)) for n in range(6)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(timeout=hang_guard_s())
        assert writer.exitcode == 0

    keys = {record["key"]["target"] for record in _history(tmp_path)}
    assert keys == {f"w{n}-{index}" for n in range(6) for index in range(10)}


def test_repeated_commands_record_only_failures(flow, tmp_path):
    with job_resources.repeated_commands():
        _execute(flow, _python("pass"))
        _execute(flow, _python("raise SystemExit(3)"))

    (record,) = _history(tmp_path)
    assert record["returncode"] == 3


@pytest.mark.parametrize(
    ("judged", "records"),
    [(None, 0), (True, 0), (False, 1)],
    ids=["unjudged", "judged-success", "judged-failure"],
)
def test_a_judged_repeat_is_recorded_only_when_the_flow_fails_it(tmp_path, judged, records):
    label = job_resources.ResourceLabel("test", "echo_tool")
    process = SimpleNamespace(
        returncode=0, timed_out=False, oom_killed=False, host_oom_kill=False, duration_s=1.0
    )
    measurement = job_resources.JobMeasurement(0.25, job_resources.Usage(), {}, None, None, None)

    with job_resources.repeated_commands(), job_resources.judged_commands() as commands:
        job_resources.record_command("flow", label, (), measurement, process)
        if judged is not None:
            commands.judge(judged)

    assert [record["outcome"] for record in _history(tmp_path)] == ["exit_nonzero"] * records


def test_a_joinable_block_has_the_last_word_on_a_nested_judgment(tmp_path):
    label = job_resources.ResourceLabel("test", "echo_tool")
    process = SimpleNamespace(
        returncode=0, timed_out=False, oom_killed=False, host_oom_kill=False, duration_s=1.0
    )
    measurement = job_resources.JobMeasurement(0.25, job_resources.Usage(), {}, None, None, None)

    with (
        pytest.raises(RuntimeError),
        job_resources.judged_commands_failing_on_error(joinable=True),
    ):
        with job_resources.judged_commands_failing_on_error() as inner:
            job_resources.record_command("flow", label, (), measurement, process)
            inner.judge(True)
        assert _history(tmp_path) == []  # the outer block still holds it
        raise RuntimeError("refused after the nested block")

    (record,) = _history(tmp_path)
    assert (record["outcome"], record["returncode"]) == ("exit_nonzero", 0)


def test_a_run_the_bundle_check_refuses_after_exit_records_a_failure(tmp_path, monkeypatch):
    """The simulator exited zero and passed, but its bundle changed: the Flow refuses the run (#4964)."""
    from booley.flows.sim.execution import record_executor
    from booley.flows.sim.record import store_records

    label = job_resources.ResourceLabel("test", "sim_run")
    process = SimpleNamespace(
        returncode=0, timed_out=False, oom_killed=False, host_oom_kill=False, duration_s=1.0
    )
    measurement = job_resources.JobMeasurement(0.25, job_resources.Usage(), {}, None, None, None)

    class _Group:
        def launch_bundle(self, *_paths: Path) -> None:
            with job_resources.judged_commands_failing_on_error() as commands:
                job_resources.record_command("flow", label, (), measurement, process)
                commands.judge(True)

    checks: list[str] = []

    def verify(*_args: object) -> str:
        checks.append("verified")
        if len(checks) > 1:
            raise RuntimeError("bundle artifact changed")
        return "digest"

    monkeypatch.setattr(store_records, "verify_bundle_in_place", verify)
    request = SimpleNamespace(attempt_directory=tmp_path / "attempt")

    with pytest.raises(RuntimeError, match="bundle artifact changed"):
        record_executor.launch_bundle_attempt(
            request,  # type: ignore[arg-type]
            tmp_path,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            _Group(),  # type: ignore[arg-type]
            tmp_path,
            (),
            0.0,
        )

    (record,) = _history(tmp_path)
    assert (record["outcome"], record["returncode"]) == ("exit_nonzero", 0)


def test_history_keeps_twenty_per_key_and_every_key(tmp_path):
    keys, per_key = 120, 21
    resource_history.append_records(
        tmp_path, [_record(f"k{k}", seq=n) for n in range(per_key) for k in range(keys)]
    )
    resource_history.append_records(tmp_path, [_record("k0", seq=per_key)])

    records = _history(tmp_path)
    assert len(records) > 2000
    for k in range(keys):
        seqs = [r["seq"] for r in records if r["key"]["target"] == f"k{k}"]
        newest = per_key if k == 0 else per_key - 1
        assert seqs == list(range(newest - 19, newest + 1))


def test_history_counts_and_keeps_jobs_not_records(tmp_path):
    def job(n: int, count: int) -> list[dict[str, Any]]:
        # Job ids sort by start, as execute_endpoint's do.
        return [_record("k", job=f"{n:03d}", seq=i) for i in range(count)]

    resource_history.append_records(tmp_path, job(0, 1))
    for n in range(1, 20):
        resource_history.append_records(tmp_path, job(n, 2))
    resource_history.append_records(tmp_path, [*job(20, 2), _record("old")])
    # Job 0 is already evicted: a late record of it neither returns nor evicts Job 1.
    resource_history.append_records(tmp_path, job(0, 1))

    records = _history(tmp_path)
    kept = [r for r in records if r["key"]["target"] == "k"]
    assert {r["job"] for r in kept} == {f"{n:03d}" for n in range(1, 21)}
    assert len(kept) == 40
    assert {s["key"]["target"]: s["runs"] for s in resource_history.summarize(records)} == {
        "k": 20,
        "old": 1,
    }

    # One synthesis run writes a whole-command record and one per tool, and counts once
    # for each planned key (#4535).
    from booley.flows.job_estimates import JobRequest, phase_keys

    tools = ("sv2v", "yosys", "openroad")
    label = job_resources.ResourceLabel("core", "synth", split=job_resources.SYNTH_PHASES)
    result = SimpleNamespace(returncode=0, timed_out=False, duration_s=1.0, oom_killed=False)
    measurement = job_resources.JobMeasurement(
        0.25,
        job_resources.Usage(),
        {tool: job_resources.Usage() for tool in tools},
        None,
        None,
        None,
    )
    synth_records = job_resources.history_records("flow", label, (), measurement, result)
    resource_history.append_records(
        tmp_path, [{**record, "job": "900"} for record in synth_records]
    )
    planned = phase_keys(JobRequest("synth", "core", split_phases=tools))
    counted = {
        resource_history.history_key(entry): entry["runs"]
        for entry in resource_history.summarize(_history(tmp_path))
        if entry["key"]["target"] == "core"
    }
    assert [counted[key] for key in planned] == [1, 1, 1]
    assert counted[resource_history.HistoryKey("core", "synth", (), "")] == 1


_ADMISSION_DB_REL = Path("common/runtime/jobs/slots/admission.db")


def _admission_db_file(booley_dir: Path) -> Path:
    return booley_dir / _ADMISSION_DB_REL


def _create_sqlite_db(path: Path, sql: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    code = (
        "import sqlite3, sys; "
        "conn = sqlite3.connect(sys.argv[1]); "
        "conn.executescript(sys.argv[2]); "
        "conn.commit(); conn.close()"
    )
    run_bounded_child([sys.executable, "-c", code, str(path), sql], check=True)


def _create_foreign_sqlite_db(path: Path) -> None:
    _create_sqlite_db(path, "CREATE TABLE other (id INTEGER PRIMARY KEY);")


@pytest.mark.parametrize(
    "unreadable",
    [
        pytest.param("not json", id="malformed"),
        pytest.param(
            '{"$schema": "booley.job-resource-history/v0", "records": []}', id="foreign-schema"
        ),
    ],
)
def test_unreadable_history_is_kept_aside(tmp_path, caplog, unreadable):
    path = resource_history.history_path(tmp_path)
    db_path = _admission_db_file(tmp_path)
    path.parent.mkdir(parents=True)
    first = path.with_name("history.json.unreadable-20261118T000000Z")
    second = path.with_name("history.json.unreadable-20261118T000000Z-2")

    with patch("booley.core.timefmt.compact_utc_now", return_value="20261118T000000Z"):
        path.write_bytes(unreadable.encode())
        with pytest.raises(ValueError):
            resource_history.load_records(tmp_path)
        assert not db_path.exists()
        assert path.is_file() and not first.exists()

        resource_history.append_records(tmp_path, [_record("a")])
        assert db_path.is_file()
        assert first.is_file()
        assert first.read_text(encoding="utf-8") == unreadable
        assert str(first) in caplog.text

        resource_history.append_records(tmp_path, [_record("b")])
        assert not second.exists()
        assert [r["key"]["target"] for r in _history(tmp_path)] == ["a", "b"]

        # Once imported, recreating corrupt legacy JSON does not disturb the SQLite store.
        path.write_bytes((unreadable + "\n").encode())
        assert [r["key"]["target"] for r in _history(tmp_path)] == ["a", "b"]
        resource_history.append_records(tmp_path, [_record("c")])

    assert first.read_text(encoding="utf-8") == unreadable
    assert not second.exists()
    assert [r["key"]["target"] for r in _history(tmp_path)] == ["a", "b", "c"]


def test_legacy_history_imports_idempotently_with_retention_and_expiry(tmp_path):
    legacy = resource_history.history_path(tmp_path)
    db_path = _admission_db_file(tmp_path)
    legacy.parent.mkdir(parents=True)
    stale_at = rfc3339_from_datetime(datetime.now(UTC) - timedelta(days=91))
    legacy_records = [
        _record("k", seq=-1),  # missing Job ID sorts older than explicit Job IDs
        *(_record("k", job=f"{n:03d}", seq=n) for n in range(21)),
        _record("nullable", peak_memory_mb=None, peak_swap_mb=None, wall_s=None, solo=None),
        _record("stale", finished_at=stale_at),
    ]
    legacy.write_bytes(
        json.dumps({"$schema": resource_history.SCHEMA, "records": legacy_records}).encode("utf-8")
    )

    assert len(resource_history.load_records(tmp_path)) == len(legacy_records)
    assert not db_path.exists()
    assert resource_history.history_revision(tmp_path) == 0
    assert not db_path.exists()

    resource_history.append_records(tmp_path, [_record("new", job="001")])
    assert db_path.is_file()
    assert legacy.is_file()
    assert resource_history.history_revision(tmp_path) == 1
    first_records = resource_history.load_records(tmp_path)
    assert [r["job"] for r in first_records if r["key"]["target"] == "k"] == [
        f"{n:03d}" for n in range(1, 21)
    ]
    (nullable,) = [r for r in first_records if r["key"]["target"] == "nullable"]
    assert nullable["peak_memory_mb"] is None and "job" not in nullable
    assert not any(r["key"]["target"] == "stale" for r in first_records)

    resource_history.append_records(tmp_path, [_record("new", job="002")])
    assert resource_history.history_revision(tmp_path) == 2
    second_records = resource_history.load_records(tmp_path)
    assert sum(1 for r in second_records if r["key"]["target"] == "nullable") == 1
    assert [r["job"] for r in second_records if r["key"]["target"] == "new"] == ["001", "002"]


@pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.filterwarnings("error::ResourceWarning")
def test_admission_db_closes_connections_deterministically(tmp_path):
    resource_history.append_records(tmp_path, [_record("a")])
    db_path = _admission_db_file(tmp_path)
    assert db_path.is_file()

    from booley.runtime import admission_db

    with admission_db.open_read(db_path) as read_conn:
        mode = read_conn.execute("PRAGMA journal_mode").fetchone()
        assert mode is not None and str(mode[0]).lower() == "wal"
    with pytest.raises(Exception, match="closed database"):
        read_conn.execute("SELECT 1")

    with (
        pytest.raises(RuntimeError, match="read boom"),
        admission_db.open_read(db_path) as failed_read,
    ):
        raise RuntimeError("read boom")
    with pytest.raises(Exception, match="closed database"):
        failed_read.execute("SELECT 1")

    with admission_db.open_write(db_path) as write_conn:
        assert admission_db.read_store_meta(write_conn, db_path) is not None
    with pytest.raises(Exception, match="closed database"):
        write_conn.execute("SELECT 1")

    with (
        pytest.raises(RuntimeError, match="write boom"),
        admission_db.open_write(db_path) as failed_write,
    ):
        failed_write.execute("UPDATE store_meta SET value = '999' WHERE key = 'history_revision'")
        raise RuntimeError("write boom")
    with pytest.raises(Exception, match="closed database"):
        failed_write.execute("SELECT 1")
    assert resource_history.history_revision(tmp_path) == 1

    # Pre-yield setup failure (foreign DB during WAL switch) also closes cleanly.
    foreign_db = tmp_path / "foreign.db"
    _create_foreign_sqlite_db(foreign_db)
    with pytest.raises(ValueError), admission_db.open_write(foreign_db):
        pass

    del read_conn, failed_read, write_conn, failed_write
    gc.collect()


@pytest.mark.parametrize("bad_peak", [True, float("nan")], ids=["bool-peak", "nan-peak"])
def test_invalid_typed_legacy_and_new_records_are_rejected(tmp_path, bad_peak):
    db_path = _admission_db_file(tmp_path)
    with pytest.raises(ValueError):
        resource_history.append_records(tmp_path, [{**_record("bad"), "peak_memory_mb": bad_peak}])
    assert not db_path.exists()

    legacy = resource_history.history_path(tmp_path)
    legacy.parent.mkdir(parents=True)
    bad_record = {**_record("bad"), "peak_memory_mb": bad_peak}
    legacy.write_bytes(
        json.dumps({"$schema": resource_history.SCHEMA, "records": [bad_record]}).encode("utf-8")
    )
    resource_history.append_records(tmp_path, [_record("good")])
    assert len(list(legacy.parent.glob("history.json.unreadable-*"))) == 1
    assert [r["key"]["target"] for r in resource_history.load_records(tmp_path)] == ["good"]


def test_admission_db_uninitialized_and_version_mismatch_reads(tmp_path):
    legacy = resource_history.history_path(tmp_path)
    db_path = _admission_db_file(tmp_path)
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(
        json.dumps({"$schema": resource_history.SCHEMA, "records": [_record("legacy")]}).encode(
            "utf-8"
        )
    )

    # Empty 0-table DB (e.g. aborted first write) falls back read-only to legacy JSON.
    _create_sqlite_db(db_path)
    before_empty = db_path.read_bytes()
    assert resource_history.history_revision(tmp_path) == 0
    assert [r["key"]["target"] for r in resource_history.load_records(tmp_path)] == ["legacy"]
    assert db_path.read_bytes() == before_empty

    # store_meta initialized before resource_history also falls back read-only.
    db_path.unlink()
    _create_sqlite_db(
        db_path,
        "CREATE TABLE store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO store_meta (key, value) VALUES ('schema_version', '1');",
    )
    assert resource_history.history_revision(tmp_path) == 0
    assert [r["key"]["target"] for r in resource_history.load_records(tmp_path)] == ["legacy"]

    # Unsupported schema_version raises ValueError on read and write without mutating disk.
    db_path.unlink()
    _create_sqlite_db(
        db_path,
        "CREATE TABLE store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO store_meta (key, value) VALUES ('schema_version', '99');",
    )
    before_bad = db_path.read_bytes()
    with pytest.raises(ValueError):
        resource_history.history_revision(tmp_path)
    with pytest.raises(ValueError):
        resource_history.load_records(tmp_path)
    with pytest.raises(ValueError):
        resource_history.append_records(tmp_path, [_record("x")])
    assert db_path.read_bytes() == before_bad


def test_key_expires_ninety_days_after_its_newest_record(tmp_path):
    def aged(key: str, days: int) -> dict[str, Any]:
        then = datetime.now(UTC) - timedelta(days=days)
        return _record(key, finished_at=rfc3339_from_datetime(then))

    resource_history.append_records(
        tmp_path,
        [
            aged("old", 91),
            aged("recent", 89),
            aged("stale-but-touched", 91),
            aged("stale-but-touched", 0),
        ],
    )
    resource_history.append_records(tmp_path, [_record("fresh")])

    kept = [r["key"]["target"] for r in _history(tmp_path)]
    assert "old" not in kept
    assert kept.count("recent") == 1
    assert kept.count("stale-but-touched") == 2
    assert "fresh" in kept


def test_history_is_ignored_by_git(tmp_path):
    run_bounded_child(["git", "init", "-q", str(tmp_path)], check=True)
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    (booley_dir / ".gitignore").write_text(PROJECT_GITIGNORE)
    resource_history.append_records(booley_dir, [_record("x")])
    path = _admission_db_file(booley_dir)
    assert path.is_file()
    run_bounded_child(["git", "-C", str(tmp_path), "check-ignore", "-q", str(path)], check=True)


def test_report_shows_spread_ratio_and_solo_calibration(tmp_path, capsys):
    from booley.harness import resources_cli

    samples = [(100.0, 10.0, False, None), (200.0, 20.0, True, 250.0), (400.0, 30.0, True, 380.0)]
    records = [
        _record("core", peak_memory_mb=m, wall_s=w, solo=s, container_peak_delta_mb=c)
        for m, w, s, c in samples
    ]
    # An OOM-killed run's lower bound is the estimator's, never the report's.
    records[2].update(outcome="oom_kill", oom_lower_bound_mb=9999.0)
    resource_history.append_records(tmp_path, records)
    (summary,) = resource_history.summarize(_history(tmp_path))
    assert summary["runs"] == 3 and summary["solo_runs"] == 2
    assert summary["peak_memory_mb"] == {"min": 100.0, "median": 200.0, "max": 400.0, "ratio": 2.0}
    assert summary["wall_s"]["ratio"] == 1.5
    # Paired per run (1.25 and 0.95); a max-vs-max comparison would hide the 25% shortfall.
    assert summary["solo_container_over_rss"]["min"] == pytest.approx(0.95)
    assert summary["solo_container_over_rss"]["max"] == 1.25

    assert resources_cli.run(type("Args", (), {"json": False})(), tmp_path) == 0
    text = capsys.readouterr().out
    assert "core p: 3 runs; peak memory 100 MiB / 200 MiB / 400 MiB (max/median 2.00)" in text
    assert "wall 10s / 20s / 30s (max/median 1.50)" in text
    assert "solo runs 2: container peak / peak memory 0.95 / 1.10 / 1.25" in text
    assert "outside TMPDIR" in text
    assert "9999" not in text
    assert resources_cli.run(type("Args", (), {"json": True})(), tmp_path) == 0
    report = capsys.readouterr().out
    assert json.loads(report) == [summary] and "9999" not in report


def test_report_shows_peak_swap_only_when_nonzero(tmp_path, capsys):
    from booley.harness import resources_cli

    resource_history.append_records(
        tmp_path,
        [
            _record("a", peak_memory_mb=100.0, wall_s=1.0, peak_swap_mb=0.0),
            _record("b", peak_memory_mb=100.0, wall_s=1.0, peak_swap_mb=256.0),
            _record("c", peak_memory_mb=100.0, wall_s=1.0),  # recorded before swap was measured
        ],
    )

    assert resources_cli.run(type("Args", (), {"json": False})(), tmp_path) == 0
    lines = {line.split(" p:")[0]: line for line in capsys.readouterr().out.splitlines()}
    assert "peak swap 256 MiB / 256 MiB / 256 MiB (max/median 1.00)" in lines["b"]
    assert "swap" not in lines["a"] and "swap" not in lines["c"]
    assert resources_cli.run(type("Args", (), {"json": True})(), tmp_path) == 0
    by_key = {s["key"]["target"]: s["peak_swap_mb"] for s in json.loads(capsys.readouterr().out)}
    assert by_key["b"]["max"] == 256.0 and by_key["c"] is None


def test_memory_events_reads_both_counters_from_one_snapshot(tmp_path, monkeypatch):
    events = tmp_path / "memory.events"
    # Private seam: host readings; the test fixes what the kernel would report.
    monkeypatch.setattr(job_resources, "_CGROUP_MEMORY_EVENTS", events)
    events.write_bytes(b"low 0\nhigh 0\noom 3\noom_kill 2\n")
    assert job_resources.cgroup_memory_events() == job_resources.MemoryEvents(2, 3)
    # A counter that is absent or garbled is unknown, the other stays known.
    events.write_bytes(b"oom_kill x\noom 1\n")
    assert job_resources.cgroup_memory_events() == job_resources.MemoryEvents(None, 1)
    events.write_bytes(b"low 0\n")
    assert job_resources.cgroup_memory_events() == job_resources.MemoryEvents(None, None)
    events.unlink()
    assert job_resources.cgroup_memory_events() == job_resources.MemoryEvents(None, None)


def test_report_handles_empty_unreadable_and_unmeasured_history(tmp_path, capsys):
    from booley.harness import resources_cli

    args = type("Args", (), {"json": False})()
    db_path = _admission_db_file(tmp_path)
    assert resources_cli.run(args, tmp_path) == 0
    assert "No Job resource history yet" in capsys.readouterr().out
    assert not db_path.exists()

    resource_history.append_records(tmp_path, [_record("core")])
    assert resources_cli.run(args, tmp_path) == 0
    assert "peak memory unmeasured; wall unmeasured" in capsys.readouterr().out

    # Corrupt bytes translate to ValueError (never sqlite3.Error) and exit 2.
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for sidecar in (Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        sidecar.unlink(missing_ok=True)
    db_path.write_bytes(b"not a sqlite database")
    with pytest.raises(ValueError):
        resource_history.load_records(tmp_path)
    assert resources_cli.run(args, tmp_path) == 2
    assert "cannot read the Job resource history" in capsys.readouterr().err

    # Foreign SQLite DB fails without mutating its tables or journal mode.
    db_path.unlink()
    _create_foreign_sqlite_db(db_path)
    before = db_path.read_bytes()
    with pytest.raises(ValueError):
        resource_history.load_records(tmp_path)
    with pytest.raises(ValueError):
        resource_history.append_records(tmp_path, [_record("core")])
    assert db_path.read_bytes() == before
    assert resources_cli.run(args, tmp_path) == 2
    assert "cannot read the Job resource history" in capsys.readouterr().err

    # Unopenable path (directory) translates to OSError and exit 2.
    db_path.unlink()
    db_path.mkdir()
    with pytest.raises(OSError):
        resource_history.load_records(tmp_path)
    assert resources_cli.run(args, tmp_path) == 2
    assert "cannot read the Job resource history" in capsys.readouterr().err


def test_resolved_source_bytes_sums_distinct_files_or_is_unknown(tmp_path):
    (tmp_path / "a.sv").write_bytes(b"abc")
    (tmp_path / "b.sv").write_bytes(b"12345")

    def target(*names: str) -> SimpleNamespace:
        files = tuple(SimpleNamespace(absolute=lambda root, n=n: Path(root) / n) for n in names)
        return SimpleNamespace(files=files, build_root=tmp_path)

    assert job_resources.resolved_source_bytes(target("a.sv", "b.sv", "a.sv")) == 8
    assert job_resources.resolved_source_bytes(target("a.sv", "missing.sv")) is None
    assert job_resources.resolved_source_bytes(target()) is None


def test_doctor_started_runs_write_no_records(run, tmp_path, monkeypatch):
    monkeypatch.setenv("BOOLEY_INTERNAL_DOCTOR_RUN", "1")
    assert run(_python("pass")).returncode == 0
    assert _history(tmp_path) == []

    monkeypatch.delenv("BOOLEY_INTERNAL_DOCTOR_RUN")
    assert run(_python("pass")).returncode == 0
    assert len(_history(tmp_path)) == 1


@pytest.mark.parametrize(
    ("field", "value", "context"),
    [("source_bytes", 1234, contextlib.nullcontext), ("threads", 4, lambda: fixed_job_threads(4))],
)
def test_records_carry_a_label_field_only_when_known(flow, tmp_path, field, value, context):
    job_resources.label_commands("core", "sim_build", source_bytes=1234)
    with context():
        assert _execute(flow, _python("pass")).returncode == 0
    job_resources.label_commands("core", "sim_build")
    assert _execute(flow, _python("pass")).returncode == 0

    known, unknown = _history(tmp_path)
    assert known[field] == value
    # Unknown is absent, never zero.
    assert field not in unknown
    assert set(unknown) == RECORD_FIELDS


def test_legacy_history_drops_specialist_records_and_keeps_target_records(tmp_path: Path) -> None:
    """Released v0.5.1 history.json Specialist rows are dropped on load and import; Target rows stay (AC4)."""
    from booley.runtime import admission_db

    target_rec = _record("sim_core", peak_memory_mb=128.0)
    legacy_with_key = _record("", peak_memory_mb=346.0)
    legacy_with_key["key"] = {
        "target": "",
        "phase": "specialist:reviewer",
        "flags": [],
        "test_run": "",
        "specialist": "reviewer",
    }
    legacy_phase_only = _record("", peak_memory_mb=362.0)
    legacy_phase_only["key"] = {
        "target": "",
        "phase": "specialist:coverage_analyst",
        "flags": [],
        "test_run": "",
    }
    legacy_path = resource_history.history_path(tmp_path)
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        json.dumps(
            {
                "$schema": resource_history.SCHEMA,
                "records": [target_rec, legacy_with_key, legacy_phase_only],
            }
        ),
        encoding="utf-8",
        newline="\n",
    )

    loaded = resource_history.load_records(tmp_path)
    assert [r["key"]["target"] for r in loaded] == ["sim_core"]

    # Importing legacy history into SQLite preserves only Target rows and has no specialist column.
    resource_history.append_records(tmp_path, [_record("synth_core", peak_memory_mb=256.0)])
    imported = resource_history.load_records(tmp_path)
    assert [r["key"]["target"] for r in imported] == ["sim_core", "synth_core"]
    report = resource_history.render_report(resource_history.summarize(imported))
    assert "Specialist" not in report
    assert "sim_core" in report and "synth_core" in report

    db_path = admission_db.admission_db_path(tmp_path)
    with admission_db.open_read(db_path) as conn:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(resource_history)").fetchall()}
    assert "specialist" not in cols
    assert not hasattr(resource_history, "specialist_name")
    assert not hasattr(job_resources, "record_specialist")
    assert not hasattr(job_resources, "AgentCallUsage")


@pytest.mark.parametrize(
    ("label", "named"),
    [
        (
            job_resources.ResourceLabel("sim_soc", "sim_build"),
            "verilator (sim_build, Target sim_soc)",
        ),
        (job_resources.ResourceLabel("", "lint"), "verilator (lint)"),
    ],
    ids=["with-target", "without-target"],
)
def test_a_killed_command_is_named_by_executable_and_resource_label(
    label: job_resources.ResourceLabel, named: str
) -> None:
    assert label.name_command("verilator") == named
