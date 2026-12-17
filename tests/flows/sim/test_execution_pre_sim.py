"""Pre-Sim Commands live behind the Project-scoped execution seam."""

import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from booley.flows.sim.execution.pre_sim import run_pre_sim_commands
from booley.runtime import resource_history
from booley.runtime.endpoint_execution import job_attempt
from booley.targets.domain import TargetHandle
from tests.oom_events_support import rising_oom_events
from tests.time_budget import hang_guard_s


def _project(root: Path, marker: str, command: str | None = None) -> TargetHandle:
    project = root / ".booley"
    (project / "config").mkdir(parents=True, exist_ok=True)
    command = command or f"printf {marker} > hook.txt"
    (project / "config" / "booley.toml").write_text(
        f'[flows.sim]\npre_run_commands = ["{command}"]\nrun_cwd = "."\n', encoding="utf-8"
    )
    return cast(
        TargetHandle,
        SimpleNamespace(project_root=root.resolve(), selector="sim", identity="sim-id"),
    )


def test_each_target_handle_resolves_its_own_project_configuration(tmp_path: Path) -> None:
    first_root = tmp_path / "current"
    second_root = tmp_path / "baseline"
    first = _project(first_root, "current")
    second = _project(second_root, "baseline")

    for handle in (first, second):
        outcome = run_pre_sim_commands(
            handle,
            test_names=("smoke",),
            build_root=handle.project_root / "build",
            eda_tool="icarus",
            timeout_s=hang_guard_s(),
            resource_flags=(),
            run_cwd=Path("run"),
        )
        assert outcome is not None
        assert outcome.status == "passed"

    assert (first_root / "hook.txt").read_text(encoding="utf-8") == "current"
    assert (second_root / "hook.txt").read_text(encoding="utf-8") == "baseline"


def test_pre_sim_commands_record_their_peak_per_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each firing appends one ``sim_pre_run`` record keyed by the Target and the Job's flags."""
    handle = _project(tmp_path, "recorded")
    booley_dir = tmp_path / ".booley"
    monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    monkeypatch.delenv("BOOLEY_INTERNAL_DOCTOR_RUN", raising=False)

    for names in (("one",), ("two",)):
        outcome = run_pre_sim_commands(
            handle,
            test_names=names,
            build_root=tmp_path / "build",
            eda_tool="icarus",
            timeout_s=hang_guard_s(),
            resource_flags=("trace",),
            run_cwd=Path("run"),
        )
        assert outcome is not None and outcome.status == "passed"

    records = resource_history.load_records(booley_dir)
    assert len(records) == 2
    for record in records:
        assert record["key"] == {
            "target": "sim",
            "phase": "sim_pre_run",
            "flags": ["trace"],
            "test_run": "",
        }
        assert record["outcome"] == "exit_zero"
        assert record["wall_s"] is not None
        assert "peak_memory_mb" in record


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL is POSIX")
@pytest.mark.parametrize(
    ("limit_reached", "outcome"), [(True, "oom_kill"), (False, "host_oom_kill")]
)
def test_an_oom_killed_pre_sim_command_is_its_work_items_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit_reached: bool, outcome: str
) -> None:
    """A Pre-Sim Command's kill marks its work item's attempt, naming the command at the limit."""
    handle = _project(tmp_path, "", command="kill -9 $$")
    booley_dir = tmp_path / ".booley"
    monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    monkeypatch.delenv("BOOLEY_INTERNAL_DOCTOR_RUN", raising=False)
    rising_oom_events(monkeypatch, limit_reached=limit_reached)

    with job_attempt(work_item=True) as attempt:
        evidence = run_pre_sim_commands(
            handle,
            test_names=("smoke",),
            build_root=tmp_path / "build",
            eda_tool="icarus",
            timeout_s=hang_guard_s(),
            resource_flags=(),
            run_cwd=Path("run"),
        )
        assert evidence is not None and evidence.status == "failed"

    assert attempt.host_oom_killed.is_set() is not limit_reached
    assert attempt.killed_commands == (
        ["Pre-Sim Command (sim_pre_run, Target sim)"] if limit_reached else []
    )
    [record] = resource_history.load_records(booley_dir)
    assert record["outcome"] == outcome


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL is POSIX")
def test_oom_killed_pre_sim_command_records_numeric_limit_and_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.core.timefmt import utc_now_rfc3339
    from booley.flows import job_resources
    from booley.runtime.endpoint_execution import work_item_oom_kill_reason
    from tests.memory_budget_support import pin_budget

    handle = _project(tmp_path, "", command="kill -9 $$")
    booley_dir = tmp_path / ".booley"
    monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    monkeypatch.delenv("BOOLEY_INTERNAL_DOCTOR_RUN", raising=False)
    pin_budget(monkeypatch, 4096, swap_mib=1024)
    rising_oom_events(monkeypatch, limit_reached=True)
    resource_history.append_records(
        booley_dir,
        [
            {
                "key": {
                    "target": handle.selector,
                    "phase": "sim_pre_run",
                    "flags": [],
                    "test_run": "",
                },
                "finished_at": utc_now_rfc3339(),
                "peak_memory_mb": 400.0,
                "wall_s": 1.0,
            }
        ],
    )

    with job_resources.common_booley_dir_scope(booley_dir), job_attempt(work_item=True):
        evidence = run_pre_sim_commands(
            handle,
            test_names=("smoke",),
            build_root=tmp_path / "build",
            eda_tool="icarus",
            timeout_s=hang_guard_s(),
            resource_flags=(),
            run_cwd=Path("run"),
        )
        reason = work_item_oom_kill_reason()

    assert evidence is not None and evidence.status == "failed"
    assert reason == (
        "OOM-killed at the Sandbox's 4 GiB + 1 GiB swap limit ([sandbox].memory); "
        "the next run reserves 440 MiB. Raise [sandbox].memory, or run with less in parallel."
    )


@pytest.mark.skipif(os.name == "nt", reason="measurement git-refusal shim is a POSIX shell script")
@pytest.mark.parametrize(
    ("commands", "expected_status", "expected"),
    [
        pytest.param(("git rev-parse HEAD",), "failed", "git rev-parse HEAD", id="git-refused"),
        pytest.param(
            ("git rev-parse HEAD || true", "exit 1"), "failed", None, id="git-tolerated-then-fail"
        ),
        pytest.param(("exit 1",), "failed", None, id="non-git-failure"),
        pytest.param(("git rev-parse HEAD || true",), "passed", None, id="git-tolerated-pass"),
        pytest.param(("set -C", "true"), "passed", None, id="noclobber-pass"),
    ],
)
def test_pre_sim_records_measurement_git_refusal_only_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: tuple[str, ...],
    expected_status: str,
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
    handle = _project(tmp_path / "proj", "")

    outcome = run_pre_sim_commands(
        handle,
        test_names=("smoke",),
        build_root=tmp_path / "build",
        eda_tool="icarus",
        timeout_s=hang_guard_s(),
        resource_flags=(),
        commands=commands,
        run_cwd=Path(),
    )

    assert outcome is not None and outcome.status == expected_status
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
            run_cwd=Path(),
        )
        assert read_measurement_git_refusal(runtime) == f"{recorded} (+1 more)"
