"""Pre-Sim Commands tests for the Simulation execution boundary."""

from __future__ import annotations

import math
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from booley.flows import job_resources
from booley.flows.sim import verilator_coverage_execution
from booley.flows.sim.build_session import SimulationBuildSlotError, resolve_target_compile_surface
from booley.flows.sim.execution.contract import PreSimEvidence
from booley.flows.sim.execution.pre_sim import run_pre_sim_commands
from booley.flows.sim.execution.record_executor import compile_surface_guard
from booley.flows.sim.record.codec import SimulationRecordIntegrityError
from booley.targets.domain import TargetHandle
from tests.flows.sim.test_verilator_coverage_execution import (
    _built_coverage,
    _execution_fixture,
    _run_request,
)
from tests.flows.test_terminal_progress import Screen, observer
from tests.subprocess_budget import STALL_DUMP_S
from tests.time_budget import hang_guard_s, scaled


def _handle(root: Path) -> TargetHandle:
    project = root / ".booley"
    (project / "config").mkdir(parents=True, exist_ok=True)
    (project / "config" / "booley.toml").write_text(
        "[flows.sim]\n"
        'pre_run_commands = ["make -C tests prep CASE=$BOOLEY_TEST_NAME"]\n'
        'run_cwd = "util/sim"\n',
        encoding="utf-8",
    )
    return cast(
        TargetHandle,
        SimpleNamespace(project_root=root.resolve(), selector="lite", identity="lite-id"),
    )


class _HookProcess:
    """A spawned hook: the pid is above the kernel limit, so sampling it finds nothing."""

    pid = 4_194_305
    reaped_peak_bytes = None

    def __init__(
        self,
        returncode: int = 0,
        *,
        stdout: str = "",
        stderr: str = "",
        timeout: subprocess.TimeoutExpired | None = None,
    ) -> None:
        self.returncode = returncode
        self.stdout, self.stderr = MagicMock(), MagicMock()
        self._answers: list[Any] = [timeout] if timeout is not None else []
        self._output = (stdout, stderr)
        self.communicate = MagicMock(side_effect=self._communicate)

    def _communicate(self, timeout: float | None = None) -> tuple[str, str]:
        if self._answers:
            raise self._answers.pop()
        return self._output


def _fire(
    handle: TargetHandle,
    process: _HookProcess | None = None,
    *,
    spawn_error: OSError | None = None,
    **overrides: Any,
) -> tuple[Any, MagicMock]:
    """Run the Pre-Sim Commands of *handle* with a mocked ``MeasuredPopen``."""
    return _fire_with(handle, process, spawn_error, overrides)[:2]


def _fire_with(
    handle: TargetHandle,
    process: _HookProcess | None,
    spawn_error: OSError | None,
    overrides: dict[str, Any],
) -> tuple[Any, MagicMock, MagicMock, MagicMock]:
    """:func:`_fire` that also returns the mocked tree kill and the history record call."""
    spawn = MagicMock(return_value=process or _HookProcess(), side_effect=spawn_error)
    options: dict[str, Any] = {
        "test_names": ("smoke",),
        "build_root": handle.project_root / "build" / "lite",
        "eda_tool": "icarus",
        "timeout_s": 5,
        "resource_flags": (),
        "run_cwd": handle.project_root / "util" / "sim",
        **overrides,
    }
    with (
        patch("booley.flows.sim.execution.pre_sim.MeasuredPopen", spawn),
        patch("booley.flows.sim.execution.pre_sim.own_process_group"),  # boundary: no OS process
        patch("booley.flows.sim.execution.pre_sim.kill_process_tree") as kill,
        patch("booley.flows.sim.execution.pre_sim.record_command") as record,
    ):
        return run_pre_sim_commands(handle, **options), spawn, kill, record


def test_single_test_environment_is_project_scoped_and_reserved_values_win(tmp_path: Path) -> None:
    handle = _handle(tmp_path)
    build_root = tmp_path / "build" / "lite"

    evidence, run = _fire(
        handle,
        eda_tool="verilator",
        simulator_environment={"FLAVOR": "vanilla", "BOOLEY_TARGET": "hijack"},
    )

    assert evidence is not None and evidence.status == "passed"
    environment = run.call_args.kwargs["env"]
    assert environment["FLAVOR"] == "vanilla"
    assert environment["BOOLEY_TARGET"] == "lite"
    assert environment["BOOLEY_TEST_NAME"] == "smoke"
    assert environment["BOOLEY_TEST_NAMES"] == "smoke"
    assert environment["BOOLEY_BUILD_ROOT"] == str(build_root)
    assert environment["BOOLEY_PROJECT_ROOT"] == str(tmp_path)
    assert environment["BOOLEY_RUN_CWD"] == str(tmp_path / "util" / "sim")
    assert environment["BOOLEY_SIM_EDA_TOOL"] == "verilator"
    assert run.call_args.kwargs["cwd"] == tmp_path
    assert run.return_value.communicate.call_args.kwargs["timeout"] == 5


def test_batch_environment_has_selected_set_without_single_test_name(tmp_path: Path) -> None:
    evidence, run = _fire(_handle(tmp_path), test_names=("reset", "count"), timeout_s=7)

    assert evidence is not None and evidence.test_names == ("reset", "count")
    environment = run.call_args.kwargs["env"]
    assert "BOOLEY_TEST_NAME" not in environment
    assert environment["BOOLEY_TEST_NAMES"] == "reset count"


def _write_pre_run_commands(root: Path, value: str) -> None:
    """Replace the fixture's ``pre_run_commands`` with the raw TOML *value*."""
    (root / ".booley" / "config" / "booley.toml").write_text(
        f"[flows.sim]\npre_run_commands = {value}\n", encoding="utf-8"
    )


@pytest.mark.parametrize(
    "value", ['"make -C tests build"', '["make", 3]'], ids=["bare-string", "non-string-entry"]
)
def test_invalid_pre_run_commands_spawn_nothing(tmp_path: Path, value: str) -> None:
    """Only a list of strings is a command list; anything else runs nothing."""
    handle = _handle(tmp_path)
    _write_pre_run_commands(tmp_path, value)
    with (
        patch("booley.flows.sim.execution.pre_sim.MeasuredPopen") as spawn,
        pytest.raises(
            ValueError, match=r"\[flows\.sim\]\.pre_run_commands must be a list of strings"
        ),
    ):
        run_pre_sim_commands(
            handle,
            test_names=("smoke",),
            build_root=tmp_path / "build",
            eda_tool="icarus",
            timeout_s=5,
            resource_flags=(),
            run_cwd=Path("run"),
        )

    spawn.assert_not_called()


@pytest.mark.parametrize("table", ["[flows.sim]\n", "[flows.sim]\npre_run_commands = []\n"])
def test_unset_or_empty_pre_run_commands_run_nothing(tmp_path: Path, table: str) -> None:
    handle = _handle(tmp_path)
    (tmp_path / ".booley" / "config" / "booley.toml").write_text(table, encoding="utf-8")

    evidence, run = _fire(handle)

    assert evidence is None
    run.assert_not_called()


def test_uninitialized_checkout_uses_build_cache_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    handle = cast(
        TargetHandle,
        SimpleNamespace(project_root=tmp_path.resolve(), selector="lite", identity="lite-id"),
    )
    build_root = tmp_path / "build" / "lite"

    evidence, run = _fire(handle, commands=("true",))

    assert evidence is not None and evidence.status == "passed"
    environment = run.call_args.kwargs["env"]
    assert environment["PYTHONPYCACHEPREFIX"] == str(build_root / "python-artifacts" / "bytecode")


def test_immutable_simulation_record_hook_runs_from_project_root_without_build_access(
    tmp_path: Path,
) -> None:
    actual_cwd = tmp_path / "attempt-run"
    actual_cwd.mkdir()

    evidence, run = _fire(
        _handle(tmp_path),
        build_root=tmp_path / "private-build",
        run_cwd=actual_cwd,
        expose_build_root=False,
    )

    assert evidence is not None and evidence.status == "passed"
    assert run.call_args.kwargs["cwd"] == tmp_path
    environment = run.call_args.kwargs["env"]
    assert environment["BOOLEY_RUN_CWD"] == str(actual_cwd)
    assert "BOOLEY_BUILD_ROOT" not in environment


def test_immutable_step_coverage_guard_changes_only_coverage_firings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A firing that edits the raw database passes the plain guard, not coverage's."""
    from booley.flows.sim.execution.pre_sim import run_immutable_pre_sim

    execution, target, raw_path, _ = _execution_fixture(tmp_path, monkeypatch)
    handle = execution._handle
    surface = resolve_target_compile_surface(handle)
    plain_guard = partial(compile_surface_guard, surface)
    raw_path.parent.mkdir(parents=True)
    published: list[PreSimEvidence] = []

    def step(edited: Path, guard) -> None:
        fire = partial(
            run_pre_sim_commands,
            handle,
            test_names=("wrap",),
            build_root=tmp_path / "evidence",
            eda_tool="verilator",
            timeout_s=hang_guard_s(),
            commands=(f"echo changed >> {shlex.quote(edited.as_posix())}",),
            resource_flags=(),
            run_cwd=Path("run"),
        )
        run_immutable_pre_sim(fire, publish=published.append, guard=guard)

    with _built_coverage(execution, target):
        coverage_guard = partial(
            verilator_coverage_execution._coverage_pre_sim_guard,
            handle,
            execution._prepared,
            _run_request(target, raw_path),
            execution._artifact_paths,
        )
        step(raw_path, plain_guard)
        with pytest.raises(SimulationBuildSlotError, match="native coverage database changed"):
            step(raw_path, coverage_guard)
        with pytest.raises(SimulationRecordIntegrityError, match="changed during immutable"):
            step(tmp_path / "rtl" / "counter.sv", plain_guard)

    assert [evidence.status for evidence in published] == ["passed"] * 3


@pytest.mark.parametrize(
    ("answer", "status", "detail", "exact"),
    [
        pytest.param(
            {"process": _HookProcess(3, stderr="firmware build failed")},
            "failed",
            "firmware build failed",
            True,
            id="nonzero-is-a-design-stage-failure",
        ),
        pytest.param(
            {
                "process": _HookProcess(
                    127, stderr="/bin/bash: line 2: riscv64-unknown-elf-gcc: command not found"
                )
            },
            "spawn_error",
            "riscv64-unknown-elf-gcc",
            False,
            id="missing-executable",
        ),
        pytest.param(
            {"spawn_error": OSError("resource temporarily unavailable")},
            "failed",
            "resource temporarily unavailable",
            False,
            id="process-spawn-error",
        ),
        pytest.param(
            {"process": lambda: _HookProcess(-9, timeout=subprocess.TimeoutExpired("bash", 5))},
            "timed_out",
            "",
            False,
            id="timeout",
        ),
    ],
)
def test_pre_sim_process_outcomes_become_evidence(
    tmp_path: Path, answer: dict[str, Any], status: str, detail: str, exact: bool
) -> None:
    # A one-shot timeout lives on the process, so build it per run: a repeated run
    # (flake-stress) must not reuse the instance the first run already consumed.
    process = answer.get("process")
    if callable(process):
        answer = {**answer, "process": process()}
    evidence, _run = _fire(_handle(tmp_path), **answer)

    assert evidence is not None
    assert evidence.status == status
    assert (evidence.detail == detail) if exact else (detail in evidence.detail)


def _booley_dir_seen_by_pre_sim(root: Path, tmp_path: Path) -> dict[str, str]:
    """Run one Pre-Sim Command for *root* with a mocked subprocess; return its environment."""
    handle = cast(
        TargetHandle,
        SimpleNamespace(project_root=root.resolve(), selector="lite", identity="lite-id"),
    )
    evidence, run = _fire(
        handle, build_root=tmp_path / "build", eda_tool="verilator", commands=("true",)
    )
    assert evidence is not None and evidence.status == "passed"
    return run.call_args.kwargs["env"]


def test_linked_worktree_pre_sim_commands_see_its_own_booley_directory(
    tmp_path: Path, monkeypatch
) -> None:
    from tests.booley_checkouts_support import linked_worktree

    _main, worktree = linked_worktree(tmp_path, monkeypatch, layout="snapshot", runtime="sandbox")

    environment = _booley_dir_seen_by_pre_sim(worktree, tmp_path)

    own = worktree / ".booley"
    assert environment["BOOLEY_DIR"] == str(own)
    assert environment["PYTHONPYCACHEPREFIX"].startswith(str(own / "build" / "python-artifacts"))


def test_main_checkout_pre_sim_commands_see_the_main_booley_dir(
    tmp_path: Path, monkeypatch
) -> None:
    from tests.booley_checkouts_support import linked_worktree

    main, _worktree = linked_worktree(tmp_path, monkeypatch, layout="snapshot", runtime="sandbox")

    environment = _booley_dir_seen_by_pre_sim(main, tmp_path)

    assert environment["BOOLEY_DIR"] == str((main / ".booley").resolve())


def test_python_and_pytest_caches_stay_under_project_runtime(tmp_path: Path, monkeypatch) -> None:

    handle = _handle(tmp_path)
    helper = tmp_path / "project_helper.py"
    helper.write_text("VALUE = 42\n", encoding="utf-8")
    nested = tmp_path / "test_nested.py"
    nested.write_text("def test_cache_feature():\n    assert True\n", encoding="utf-8")
    for name in (
        "PYTHONPYCACHEPREFIX",
        "PYTHONDONTWRITEBYTECODE",
        "PYTEST_ADDOPTS",
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_TESTRUNUID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))

    evidence = run_pre_sim_commands(
        handle,
        test_names=("smoke",),
        build_root=tmp_path / "build",
        eda_tool="icarus",
        timeout_s=hang_guard_s(),
        resource_flags=(),
        commands=(
            f'"{sys.executable}" -c "import project_helper; assert project_helper.VALUE == 42"',
            f'"{sys.executable}" -m pytest -o faulthandler_timeout={STALL_DUMP_S:g} --lf -q "{nested}"',
        ),
        run_cwd=Path("run"),
    )

    assert evidence is not None and evidence.status == "passed", evidence
    runtime = tmp_path / ".booley" / "build" / "python-artifacts"
    assert any((runtime / "bytecode").rglob("*.pyc"))
    assert any((runtime / "pytest").rglob("*"))
    assert not (tmp_path / "__pycache__").exists()
    assert not list(tmp_path.glob("*.pyc"))
    assert not (tmp_path / ".pytest_cache").exists()


@pytest.mark.parametrize("returncode", [0, 7, -9, 127])
def test_hook_preserves_actual_rc_and_independent_utf8_tails(
    tmp_path: Path, returncode: int
) -> None:
    process = _HookProcess(returncode, stdout="\u03b1" * 10000, stderr="β" * 10000)
    evidence, _run = _fire(_handle(tmp_path), process)
    assert evidence is not None
    assert evidence.returncode == returncode
    assert evidence.stdout_tail == "\u03b1" * 4096
    assert evidence.stderr_tail == "β" * 4096
    assert len(evidence.detail.encode("utf-8")) <= 8192


def test_timeout_partial_byte_streams_preserve_unknown_exit_code(tmp_path: Path) -> None:
    timeout = subprocess.TimeoutExpired("bash", 5, output=b"hook-out\n", stderr=b"hook-err\n")
    evidence, _run = _fire(_handle(tmp_path), _HookProcess(-9, timeout=timeout))
    assert evidence is not None and evidence.status == "timed_out"
    assert evidence.returncode is None
    assert evidence.stdout_tail == "hook-out\n"
    assert evidence.stderr_tail == "hook-err\n"


def test_pre_cancelled_scope_does_not_spawn_or_fabricate_a_firing(tmp_path: Path) -> None:
    from booley.flows.sim.execution.contract import PreSimScopeStoppedError
    from booley.runtime.supervised_execution import (
        SupervisedExecutionScope,
        supervised_execution_scope,
    )

    handle = _handle(tmp_path)
    scope = SupervisedExecutionScope(None, tmp_path / ".booley", lambda: True)
    with (
        supervised_execution_scope(scope),
        patch("booley.flows.sim.execution.pre_sim.MeasuredPopen") as spawn,
        pytest.raises(PreSimScopeStoppedError),
    ):
        run_pre_sim_commands(
            handle,
            test_names=("smoke",),
            build_root=tmp_path / "build",
            eda_tool="icarus",
            timeout_s=5,
            resource_flags=(),
            run_cwd=Path("run"),
        )
    spawn.assert_not_called()


def test_pre_sim_spawn_failure_records_no_command_start(tmp_path: Path) -> None:
    from tests.flows.test_terminal_progress import observer

    handle = _handle(tmp_path)
    sink = observer(tmp_path, flow="sim")
    with (
        sink.installed(),
        patch(
            "booley.flows.sim.execution.pre_sim.MeasuredPopen",
            side_effect=OSError("resource temporarily unavailable"),
        ),
    ):
        evidence = run_pre_sim_commands(
            handle,
            test_names=("smoke",),
            build_root=tmp_path / "build",
            eda_tool="icarus",
            timeout_s=5,
            resource_flags=(),
            run_cwd=Path("run"),
        )
    assert evidence is not None and evidence.status == "failed"
    assert "command started" not in sink.stream.getvalue(), (
        "unstarted command must not record a start"
    )
    assert sink.worker is None


def test_actual_hook_normalizes_invalid_utf8_output(tmp_path: Path) -> None:
    handle = _handle(tmp_path)
    evidence = run_pre_sim_commands(
        handle,
        test_names=("smoke",),
        build_root=tmp_path / "build",
        eda_tool="icarus",
        timeout_s=hang_guard_s(),
        resource_flags=(),
        commands=("printf '\\377hook-out\\n'; printf '\\376hook-err\\n' >&2",),
        run_cwd=Path("run"),
    )
    assert evidence is not None and evidence.returncode == 0
    assert evidence.stdout_tail == "�hook-out\n"
    assert evidence.stderr_tail == "�hook-err\n"


def test_pre_sim_commands_still_run_after_the_jobs_oom_kill(tmp_path: Path) -> None:
    """A kill of an earlier command stops nothing: the Job's result is its only one."""
    from booley.runtime.endpoint_execution import job_attempt, note_job_oom_kill

    handle = _handle(tmp_path)
    marker = tmp_path / "hook-ran"
    # Portable "touch": the interpreter running the tests creates the marker file.
    touch = f"\"{sys.executable}\" -c \"open(r'{marker}', 'w').close()\""

    def run_hook():
        return run_pre_sim_commands(
            handle,
            test_names=("smoke",),
            build_root=tmp_path / "build",
            eda_tool="icarus",
            timeout_s=hang_guard_s(),
            resource_flags=(),
            commands=(touch,),
            run_cwd=Path("run"),
        )

    with job_attempt():
        note_job_oom_kill("make (sim_build, Target demo)")
        ran = run_hook()
    assert ran is not None and ran.status == "passed", ran
    assert marker.exists()


def test_a_timed_out_firing_is_recorded_as_a_lower_bound(tmp_path: Path) -> None:
    hook = _HookProcess(-9, timeout=subprocess.TimeoutExpired("bash", 5))

    evidence, _spawn, _kill, record = _fire_with(_handle(tmp_path), hook, None, {})

    assert evidence is not None and evidence.status == "timed_out"
    (_flow, label, flags, _measurement, result), _ = record.call_args
    assert (label.phase, flags, result.timed_out) == ("sim_pre_run", (), True)


def test_a_firing_that_never_spawned_records_nothing(tmp_path: Path) -> None:
    evidence, _spawn, _kill, record = _fire_with(
        _handle(tmp_path), None, OSError("resource temporarily unavailable"), {}
    )

    assert evidence is not None and evidence.status == "failed"
    record.assert_not_called()


def test_each_firing_gets_a_private_tmpdir_removed_afterwards(tmp_path: Path) -> None:
    _evidence, spawn, _kill, _record = _fire_with(_handle(tmp_path), None, None, {})

    private = Path(spawn.call_args.kwargs["env"]["TMPDIR"])
    assert private.name and not private.exists()


def test_an_escaped_descendant_holding_the_pipes_cannot_hang_the_timeout(tmp_path: Path) -> None:
    """The drain after the tree kill is bounded; the pipes are dropped and the firing recorded."""
    hook = _HookProcess(-9, timeout=subprocess.TimeoutExpired("bash", 5))
    hook._answers.insert(0, subprocess.TimeoutExpired("bash", 5))  # the drain times out too

    evidence, _spawn, kill, record = _fire_with(_handle(tmp_path), hook, None, {})

    assert evidence is not None and evidence.status == "timed_out"
    kill.assert_called_once()
    hook.stdout.close.assert_called_once()
    hook.stderr.close.assert_called_once()
    record.assert_called_once()


def test_a_monitor_that_cannot_start_does_not_leave_the_hook_running(tmp_path: Path) -> None:
    hook = _HookProcess()
    with (
        patch("booley.flows.sim.execution.pre_sim.MeasuredPopen", return_value=hook),
        patch("booley.flows.sim.execution.pre_sim.own_process_group"),  # boundary: no OS process
        patch("booley.flows.sim.execution.pre_sim.kill_process_tree") as kill,
        patch("booley.flows.sim.execution.pre_sim.record_command") as record,
        patch(
            "booley.flows.sim.execution.pre_sim.JobResourceMonitor.start",
            side_effect=RuntimeError("can't start new thread"),
        ),
        pytest.raises(RuntimeError, match="can't start new thread"),
    ):
        run_pre_sim_commands(
            _handle(tmp_path),
            test_names=("smoke",),
            build_root=tmp_path / "build",
            eda_tool="icarus",
            timeout_s=5,
            resource_flags=(),
            run_cwd=Path("run"),
        )

    kill.assert_called_once_with(hook)
    record.assert_not_called()


def test_a_firing_records_the_peak_of_a_child_that_exited_between_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Private seam: the host /proc sample; an empty tree is what a 0.25 s sampler
    # sees of a child that exits between samples.
    monkeypatch.setattr(job_resources, "process_tree", lambda pid, **_: {})

    # Bigger than this process's own peak: a reaped child's peak counts its parent's.
    status = Path("/proc/self/status").read_text(encoding="utf-8").splitlines()
    peak_kib = next(int(line.split()[1]) for line in status if line.startswith("VmHWM:"))
    mib = (peak_kib >> 10) + 64
    allocate = f'b = b"x" * ({mib} << 20)'
    child = f"{shlex.quote(sys.executable)} -c {shlex.quote(allocate)}"

    with patch("booley.flows.sim.execution.pre_sim.record_command") as record:
        evidence = run_pre_sim_commands(
            cast(
                TargetHandle,
                SimpleNamespace(
                    project_root=tmp_path.resolve(), selector="lite", identity="lite-id"
                ),
            ),
            test_names=("smoke",),
            build_root=tmp_path / "build",
            eda_tool="icarus",
            timeout_s=hang_guard_s(),
            resource_flags=(),
            commands=(child,),
            run_cwd=Path("run"),
        )

    assert evidence is not None and evidence.status == "passed"
    measurement = record.call_args.args[3]
    assert measurement.peak_rss_mb is not None and measurement.peak_rss_mb >= mib


_WAITING = "Pre-Sim Commands: {test} waiting for another firing of {selector}"
# Holds `busy` until `release` exists, then fails unless `release` made it end.
_HOLD = (
    "mkdir busy; n=0; until [ -e release ] || [ $n -ge {limit} ]; do sleep 0.1; n=$((n+1)); done; "
    "rmdir busy; [ -e release ]"
)
_HOLDER_SCRIPT = """
import sys
from pathlib import Path
from types import SimpleNamespace
from booley.flows.sim.execution.pre_sim import run_pre_sim_commands
root = Path(sys.argv[1])
handle = SimpleNamespace(project_root=root, selector="lite", identity="lite-id")
evidence = run_pre_sim_commands(
    handle, test_names=(sys.argv[2],), build_root=root / "build", eda_tool="icarus",
    timeout_s=int(sys.argv[4]), resource_flags=(), commands=(sys.argv[3],), run_cwd=Path("run"),
)
sys.exit(0 if evidence is not None and evidence.status == "passed" else 1)
"""


def _turn_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str) -> Path:
    """A Project with ``pre_sim_concurrency = setting``."""

    root = tmp_path / "project"
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOOLEY_DIR", str(root / ".booley"))
    _write_turn_setting(root, setting)
    return root


def _write_turn_setting(root: Path, setting: str) -> None:
    text = f'[flows.sim]\npre_sim_concurrency = "{setting}"\n'
    (root / ".booley" / "config" / "booley.toml").write_bytes(text.encode())


def _turn_handle(root: Path, selector: str = "lite") -> TargetHandle:
    return cast(
        TargetHandle,
        SimpleNamespace(project_root=root, selector=selector, identity=f"{selector}-id"),
    )


def _turn_fire(root: Path, test: str, hook: str, *, selector: str = "lite", timeout_s: int):
    return run_pre_sim_commands(
        _turn_handle(root, selector),
        test_names=(test,),
        build_root=root / "build",
        eda_tool="icarus",
        timeout_s=timeout_s,
        resource_flags=(),
        commands=(hook,),
        run_cwd=Path("run"),
    )


class _Firing(threading.Thread):
    """A firing in its own thread under its own progress observer; ``result()`` joins it."""

    def __init__(
        self, root: Path, test: str, hook: str, *, timeout_s: int, **options: Any
    ) -> None:
        super().__init__(daemon=True)
        self.stream = Screen()
        self.stopped = threading.Event()
        self._root, self._arguments = root, (test, hook, timeout_s, options)
        self._outcome: Any = None
        self.start()

    def run(self) -> None:
        from booley.runtime.supervised_execution import (
            SupervisedExecutionScope,
            supervised_execution_scope,
        )

        test, hook, timeout_s, options = self._arguments
        scope = SupervisedExecutionScope(None, self._root / ".booley", self.stopped.is_set)
        try:
            with (
                observer(self._root, stream=self.stream).installed(),
                supervised_execution_scope(scope),
            ):
                self._outcome = _turn_fire(self._root, test, hook, timeout_s=timeout_s, **options)
        except BaseException as exc:  # noqa: BLE001 - reported to the test thread by result()
            self._outcome = exc

    def waiting(self, test: str, selector: str = "lite") -> bool:
        return _WAITING.format(test=test, selector=selector) in self.stream.getvalue()

    def result(self) -> Any:
        self.join(hang_guard_s())
        assert not self.is_alive()
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


def _wait_for(condition, what: str) -> None:
    deadline = time.monotonic() + hang_guard_s()
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


def _hold_turn(root: Path, test: str, via: str) -> Any:
    """Start a firing that holds `busy` until `release` exists; return it once `busy` exists."""
    hook = _HOLD.format(limit=hang_guard_s() * 10)
    limit = hang_guard_s() * 2
    if via == "thread":
        holder: Any = _Firing(root, test, hook, timeout_s=limit)
    else:
        source = Path(sys.modules["booley"].__file__).resolve().parents[1]
        env = {**os.environ, "PYTHONPATH": str(source), "BOOLEY_DIR": str(root / ".booley")}
        holder = subprocess.Popen(
            [sys.executable, "-c", _HOLDER_SCRIPT, str(root), test, hook, str(limit)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    _wait_for((root / "busy").exists, "the holder's hook to start")
    return holder


def _release(root: Path, holder: Any) -> None:
    """Let the holder end; its firing (or child process) must have passed."""
    (root / "release").write_bytes(b"")
    if isinstance(holder, subprocess.Popen):
        holder.wait(hang_guard_s())
    else:
        assert holder.result().status == "passed"


_TURN_CASES = [  # (holder via, holder's setting, second Test, setting when the second fires)
    pytest.param("thread", "per-target", "t2", "per-target", id="thread-per-target"),
    pytest.param("process", "per-target", "t2", "per-target", id="process-per-target"),
    pytest.param("thread", "per-test", "t1", "per-test", id="thread-per-test-same-test"),
    pytest.param("thread", "per-target", "t1", "per-test", id="mode-change"),
    pytest.param("process", "per-target", "t2", "per-target", id="process-killed"),
]


@pytest.mark.parametrize(("via", "first", "second", "then"), _TURN_CASES)
def test_a_second_firing_waits_for_the_turn_then_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    via: str,
    first: str,
    second: str,
    then: str,
) -> None:
    root = _turn_project(tmp_path, monkeypatch, first)
    holder = _hold_turn(root, "t1", via)
    killed = request.node.callspec.id == "process-killed"
    if killed:
        os.kill(holder.pid, signal.SIGKILL)  # the hook keeps running and keeps the turn
        holder.wait(hang_guard_s())
    _write_turn_setting(root, then)
    limit = math.ceil(scaled(3))

    waiter = _Firing(root, second, "mkdir busy && rmdir busy", timeout_s=limit)
    _wait_for(lambda: waiter.waiting(second), "the waiting line")
    time.sleep(limit + 0.5)  # longer than the hook's own time limit
    assert (root / "busy").exists()
    _release(root, holder)

    assert waiter.result().status == "passed"
    if via == "process":
        assert holder.returncode == (-signal.SIGKILL if killed else 0)
    assert not (root / "busy").exists()


@pytest.mark.parametrize(
    ("setting", "second_target", "second_test"),
    [
        pytest.param("per-target", "other", "t1", id="other-target"),
        pytest.param("per-test", "lite", "t2", id="other-test"),
    ],
)
def test_firings_that_need_no_turn_overlap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
    second_target: str,
    second_test: str,
) -> None:
    root = _turn_project(tmp_path, monkeypatch, setting)
    holder = _hold_turn(root, "t1", "thread")
    # The control shares the holder's key, so it proves the turn exists where the others skip it.
    control = _Firing(root, "t1", "true", timeout_s=hang_guard_s())
    _wait_for(lambda: control.waiting("t1"), "the control's waiting line")

    other = _Firing(
        root, second_test, "touch release", selector=second_target, timeout_s=hang_guard_s()
    )

    assert other.result().status == "passed"  # the holder is still holding when this hook runs
    assert not other.waiting(second_test, second_target)
    assert holder.result().status == "passed"
    assert control.result().status == "passed"


def test_a_waiting_firing_stops_with_its_scope_without_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.execution.contract import PreSimScopeStoppedError

    root = _turn_project(tmp_path, monkeypatch, "per-target")
    holder = _hold_turn(root, "t1", "thread")
    waiter = _Firing(root, "t2", "touch ran", timeout_s=hang_guard_s())
    _wait_for(lambda: waiter.waiting("t2"), "the waiting line")

    waiter.stopped.set()
    with pytest.raises(PreSimScopeStoppedError):
        waiter.result()

    assert not (root / "ran").exists()
    _release(root, holder)


def test_a_large_batch_holds_a_bounded_number_of_turn_locks(tmp_path: Path) -> None:
    from booley.flows.sim.execution.pre_sim_turn import _lock_keys

    handle = _turn_handle(tmp_path)
    names = tuple(f"test_{index}" for index in range(500))

    keys = _lock_keys(handle, names, "per-target")

    assert len(keys) <= 65
    # One Test maps to the same lock whatever else is in its batch.
    assert set(_lock_keys(handle, ("test_7",), "per-test")) <= set(keys)


@pytest.mark.skipif(
    sys.platform == "win32", reason="measurement git-refusal shim is a POSIX shell script"
)
@pytest.mark.parametrize(
    ("commands", "expected"),
    [
        pytest.param(("git rev-parse HEAD",), "git rev-parse HEAD", id="git-refused"),
        pytest.param(("git rev-parse HEAD || true", "exit 1"), None, id="git-tolerated-then-fail"),
        pytest.param(("exit 1",), None, id="non-git-failure"),
        pytest.param(("git rev-parse HEAD || true",), None, id="git-tolerated-pass"),
    ],
)
def test_pre_sim_records_measurement_git_refusal_only_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: tuple[str, ...],
    expected: str | None,
) -> None:
    from booley.runtime.commit_export import (
        measurement_git_refusal_marker,
        read_measurement_git_refusal,
    )

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    assert measurement_git_refusal_marker({"BOOLEY_RUNTIME_DIR": str(runtime)}) is None
    (runtime / "commit-export").write_bytes(b"")
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(runtime))
    handle = _handle(tmp_path / "proj")
    (handle.project_root / "util" / "sim").mkdir(parents=True, exist_ok=True)

    run_pre_sim_commands(
        handle,
        test_names=("smoke",),
        build_root=tmp_path / "build",
        eda_tool="icarus",
        timeout_s=hang_guard_s(),
        resource_flags=(),
        commands=commands,
        run_cwd=Path("util/sim"),
    )

    recorded = read_measurement_git_refusal(runtime)
    if expected is None:
        assert recorded is None
    else:
        assert recorded is not None and expected in recorded
        # A second distinct refusal summarizes with (+1 more).
        run_pre_sim_commands(
            handle,
            test_names=("smoke",),
            build_root=tmp_path / "build",
            eda_tool="icarus",
            timeout_s=hang_guard_s(),
            resource_flags=(),
            commands=("git status",),
            run_cwd=Path("util/sim"),
        )
        assert read_measurement_git_refusal(runtime) == f"{recorded} (+1 more)"
