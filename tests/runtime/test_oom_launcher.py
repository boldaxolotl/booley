"""Tests for the static Linux exec-only OOM launcher."""

from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from tests.host_platform_fake import use_sys_platform
from tests.time_budget import hang_guard_s, scaled

from booley.flows.job_resources import MeasuredPopen, ResourceLabel
from booley.flows.tool_runs import run_tool
from booley.runtime.platform_paths import popen_new_group_kwargs
from booley.runtime.process_group import own_process_group, release_process_group
from booley.runtime.supervised_execution import SupervisedProcessSet

_LINUX_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="oom_score_adj is a Linux /proc file"
)
_PROC_SELF_OOM = Path("/proc/self/oom_score_adj")
CHILD_AND_GRANDCHILD_SCRIPT = (
    "import pathlib, subprocess, sys\n"
    "p = pathlib.Path('/proc/self/oom_score_adj')\n"
    "child = p.read_text(encoding='utf-8').strip()\n"
    "grand = subprocess.check_output(\n"
    "    [sys.executable, '-c', \"import pathlib; print(pathlib.Path('/proc/self/oom_score_adj').read_text(encoding='utf-8').strip())\"],\n"
    "    text=True,\n"
    ").strip()\n"
    "print(f'{child},{grand}', flush=True)\n"
)


def select_target_oom_score_adj(monkeypatch: pytest.MonkeyPatch) -> tuple[int, int]:
    """Return ``(parent_before, target_adj)`` achievable by an unprivileged Linux process."""
    parent_before = int(_PROC_SELF_OOM.read_text(encoding="utf-8").strip())
    if parent_before < 500:
        return parent_before, 500
    if parent_before >= 1000:
        pytest.skip(f"parent oom_score_adj is already {parent_before} (cannot raise further)")
    from booley.runtime import oom_launcher

    assert oom_launcher.EDA_OOM_SCORE_ADJ == 500
    target_adj = min(1000, parent_before + 100)
    monkeypatch.setattr(
        oom_launcher, "EDA_OOM_SCORE_ADJ", target_adj
    )  # boundary: unprivileged Linux cannot lower /proc/self/oom_score_adj below parent
    return parent_before, target_adj


def _wait_pid_gone(pid: int, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.02)
    return False


@_LINUX_ONLY
def test_concurrent_multithreaded_eda_launches_inherit_static_oom_score_adj_without_preexec_fn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin_project_root: object
) -> None:
    _ = pin_project_root
    from booley.runtime import oom_launcher

    parent_before, target_adj = select_target_oom_score_adj(monkeypatch)
    wrapped = oom_launcher.oom_launch_command([sys.executable, "-c", "pass"])
    assert wrapped[0] == "/bin/sh"
    assert ">|" in wrapped[2]

    workers = 6
    barrier = threading.Barrier(workers)
    env = {**os.environ, "SHELLOPTS": "noclobber"}

    def launch(_idx: int) -> tuple[int, str]:
        barrier.wait(timeout=hang_guard_s())
        result = run_tool(
            [sys.executable, "-c", CHILD_AND_GRANDCHILD_SCRIPT],
            flow="sim",
            label=ResourceLabel("default", "sim_run"),
            cwd=tmp_path,
            env=env,
            timeout=hang_guard_s(),
        )
        return result.returncode, result.stdout.strip()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(launch, range(workers)))

    assert results == [(0, f"{target_adj},{target_adj}")] * workers
    assert int(_PROC_SELF_OOM.read_text(encoding="utf-8").strip()) == parent_before


@_LINUX_ONLY
def test_launcher_ignores_missing_or_unwritable_proc_oom_score_adj(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime import oom_launcher

    missing_path = tmp_path / "no-proc" / "oom_score_adj"
    dir_path = tmp_path / "oom_dir"
    dir_path.mkdir()
    cases: list[Path] = [missing_path, dir_path]

    ro_path: Path | None = None
    if os.geteuid() != 0:
        ro_path = tmp_path / "ro_oom_score_adj"
        ro_path.write_text("0\n", encoding="utf-8")
        ro_path.chmod(0o444)
        cases.append(ro_path)

    for target in cases:
        monkeypatch.setattr(
            oom_launcher, "_OOM_SCORE_ADJ_PATH", str(target)
        )  # boundary: Linux /proc/self/oom_score_adj kernel file
        proc = MeasuredPopen(
            [sys.executable, "-c", "print('ok')"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        stdout, stderr = proc.communicate(timeout=hang_guard_s())
        assert (proc.returncode, stdout.strip(), stderr) == (0, "ok", "")

    assert not missing_path.exists()
    if ro_path is not None:
        assert ro_path.read_text(encoding="utf-8") == "0\n"


@_LINUX_ONLY
def test_launcher_preserves_process_group_cancellation_and_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_before, target_adj = select_target_oom_score_adj(monkeypatch)
    exit_cases = [
        ([sys.executable, "-c", "pass"], 0),
        ([sys.executable, "-c", "import sys; sys.exit(42)"], 42),
        (
            [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"],
            -signal.SIGKILL,
        ),
    ]
    for cmd, expected in exit_cases:
        proc = MeasuredPopen(
            cmd, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        proc.communicate(timeout=hang_guard_s())
        assert proc.args == cmd
        assert proc.returncode == expected

    script = (
        "import os, pathlib, subprocess, sys, time\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "p = pathlib.Path('/proc/self/oom_score_adj').read_text(encoding='utf-8').strip()\n"
        "gp = pathlib.Path(f'/proc/{g.pid}/oom_score_adj').read_text(encoding='utf-8').strip()\n"
        "print(f'{os.getpgid(0)},{g.pid},{p},{gp}', flush=True)\n"
        "time.sleep(60)\n"
    )
    processes = SupervisedProcessSet(None, tmp_path, lambda: False)
    with MeasuredPopen(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        **popen_new_group_kwargs(),
    ) as proc:
        own_process_group(proc)
        processes.register(proc)
        try:
            assert proc.stdout is not None
            line = proc.stdout.readline().strip()
            pgid_s, grand_pid_s, child_adj, grand_adj = line.split(",")
            assert int(pgid_s) == proc.pid
            assert (child_adj, grand_adj) == (str(target_adj), str(target_adj))
            processes.terminate_all()
            proc.wait(timeout=scaled(10))
            assert _wait_pid_gone(int(grand_pid_s), scaled(10))
        finally:
            processes.terminate_all()
            release_process_group(proc)
    assert int(_PROC_SELF_OOM.read_text(encoding="utf-8").strip()) == parent_before


@_LINUX_ONLY
def test_launcher_preserves_spawn_errors_without_running_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime import oom_launcher

    parent_before, target_adj = select_target_oom_score_adj(monkeypatch)

    for cmd, kwargs in [
        (["echo"], {"shell": True}),
        (["echo"], {"executable": "/bin/sh"}),
        (b"echo", {}),
        ([], {}),
        ([b"echo"], {}),
        (["echo"], {"cwd": b"/tmp"}),
    ]:
        assert oom_launcher.oom_launch_command(cmd, **kwargs) == cmd

    subdir = tmp_path / "a_dir"
    subdir.mkdir()
    non_exec = tmp_path / "plain_file"
    non_exec.write_text("#!/bin/sh\necho nope\n", encoding="utf-8")
    non_exec.chmod(0o644)
    error_cases: list[tuple[list[str], dict[str, object], type[OSError]]] = [
        (["booley-nonexistent-command-6819"], {"cwd": tmp_path}, FileNotFoundError),
        (["sh"], {"cwd": tmp_path, "env": {"PATH": ""}}, FileNotFoundError),
        ([str(tmp_path / "missing-bin")], {"cwd": tmp_path}, FileNotFoundError),
        ([sys.executable, "-c", "pass"], {"cwd": tmp_path / "no-such-cwd"}, FileNotFoundError),
        ([str(subdir)], {"cwd": tmp_path}, PermissionError),
        ([str(non_exec / "child")], {"cwd": tmp_path}, NotADirectoryError),
        ([f"{sys.executable}/"], {"cwd": tmp_path}, NotADirectoryError),
    ]
    if os.geteuid() != 0:
        error_cases.extend(
            [
                ([str(non_exec)], {"cwd": tmp_path}, PermissionError),
                (
                    ["plain_file"],
                    {"cwd": tmp_path, "env": {"PATH": str(tmp_path)}},
                    PermissionError,
                ),
            ]
        )
    for cmd, kwargs, exc_type in error_cases:
        with pytest.raises(exc_type):
            MeasuredPopen(cmd, **kwargs)

    loop_dir = tmp_path / "loop"
    loop_dir.symlink_to(loop_dir)
    script = tmp_path / "-echo-oom.sh"
    script.write_bytes(b"#!/bin/sh\n/bin/cat /proc/self/oom_score_adj\n")
    script.chmod(0o755)
    valid_cases: list[tuple[object, dict[str, object]]] = [
        (["./-echo-oom.sh"], {"cwd": tmp_path}),
        (
            ["-echo-oom.sh"],
            {"cwd": tmp_path, "env": {"PATH": f"{loop_dir}{os.pathsep}{tmp_path}"}},
        ),
        (script, {"cwd": tmp_path}),
        (["sh", "-c", "/bin/cat /proc/self/oom_score_adj"], {"cwd": tmp_path, "env": {}}),
    ]
    for cmd, kwargs in valid_cases:
        with MeasuredPopen(
            cmd, -1, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kwargs
        ) as proc:
            stdout, stderr = proc.communicate(timeout=hang_guard_s())
            assert (proc.returncode, stdout.strip(), stderr) == (0, str(target_adj), "")

    monkeypatch.delenv("PATH", raising=False)
    resolved_sh = oom_launcher.oom_launch_command(["sh", "-c", "true"], cwd=tmp_path)
    assert Path(resolved_sh[4]).is_absolute()
    assert int(_PROC_SELF_OOM.read_text(encoding="utf-8").strip()) == parent_before


@pytest.mark.parametrize("platform_name", ["win32", "darwin"])
def test_non_linux_omits_launcher_and_runs_command_directly(
    platform_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime import oom_launcher

    parent_before = (
        int(_PROC_SELF_OOM.read_text(encoding="utf-8").strip())
        if _PROC_SELF_OOM.exists()
        else None
    )
    cmd = [
        sys.executable,
        "-c",
        (
            "import pathlib; p = pathlib.Path('/proc/self/oom_score_adj'); "
            "print('direct:' + (p.read_text(encoding='utf-8').strip() if p.exists() else 'none'))"
        ),
    ]
    use_sys_platform(monkeypatch, platform=platform_name)

    assert oom_launcher.oom_launch_command(cmd) == cmd
    proc = MeasuredPopen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    stdout, stderr = proc.communicate(timeout=hang_guard_s())
    expected = f"direct:{parent_before}" if parent_before is not None else "direct:none"
    assert (proc.returncode, stdout.strip(), stderr) == (0, expected, "")


def test_oom_priority_and_ranking_hooks_are_removed() -> None:
    from booley.flows import endpoint_admission
    from booley.flows.mutation import memory_claims
    from booley.flows.sim.record import scheduler

    assert importlib.util.find_spec("booley.runtime.oom_priority") is None
    for module in (endpoint_admission, memory_claims, scheduler):
        for symbol in ("oom_priority", "JobOomRanking", "work_item_processes"):
            assert not hasattr(module, symbol)
    assert not hasattr(SupervisedProcessSet, "pids")
