"""Regression for the acceptance gate's abnormal termination cleanup."""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from tests.docker import verilator_acceptance
from tests.docker.verilator_acceptance import terminate_and_reap
from tests.time_budget import hang_guard_s, scaled


@pytest.mark.skipif(os.name == "nt", reason="the image acceptance gate uses POSIX signals")
def test_ignored_sigterm_is_killed_and_timeout_remains_a_failure() -> None:
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('ready', flush=True); time.sleep(30)",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert select.select([child.stdout], [], [], hang_guard_s())[0], (
            "child did not become ready"
        )
        assert child.stdout.readline().strip() == "ready"
        with pytest.raises(subprocess.TimeoutExpired):
            terminate_and_reap(child, timeout=scaled(0.05))
        assert child.poll() == -signal.SIGKILL
    finally:
        if child.poll() is None:
            child.kill()
            # Unbounded child: the test drives this Popen itself
            child.wait(timeout=hang_guard_s())
        if child.stdout is not None:
            child.stdout.close()


def test_expected_cocotb_version_reads_base_requirements() -> None:
    real = verilator_acceptance.BASE_REQUIREMENTS.read_text(encoding="utf-8")
    assert f"cocotb=={verilator_acceptance.expected_cocotb_version()}\n" in real


@pytest.mark.parametrize(
    ("outcome", "timeout_ms"),
    [
        ("timeout", 2_000),
        ("pass", 30_000),
        ("fail", 30_000),
        ("compile", 30_000),
        ("signal", 30_000),
    ],
)
def test_only_the_timeout_case_runs_with_the_short_wall_limit(
    monkeypatch: pytest.MonkeyPatch, outcome: str, timeout_ms: int
) -> None:
    # One 2 s limit for every case timed out cocotb pass/fail runs on a loaded runner.
    # Imported here so a missing helper fails this test, not the module's collection.
    from tests.fixtures.verilator_acceptance.flow_fixture import simulation_options

    monkeypatch.setenv("BOOLEY_TEST_TIME_SCALE", "1")
    assert simulation_options(outcome).timeout_ms == timeout_ms


@pytest.mark.skipif(os.name == "nt", reason="the image acceptance gate runs on Linux")
def test_a_hung_command_still_leaves_the_case_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A command that overran invoke's bound raised past the log and the verdicts.json write.
    # Importing the script prepends to sys.path; restore it after the test.
    monkeypatch.setattr(sys, "path", list(sys.path))
    from tests.docker import verilator_flow_acceptance

    # fusesoc is installed next to the test interpreter.
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent), prepend=os.pathsep)
    # A bound no process start can meet, so the first simulator command overruns it.
    monkeypatch.setattr(verilator_flow_acceptance, "hang_guard_s", lambda: 0.001)

    with pytest.raises(subprocess.TimeoutExpired):
        verilator_flow_acceptance.check_case(tmp_path / "generated-pass", "generated", "pass")

    evidence = json.loads((tmp_path / "generated-pass" / "verdicts.json").read_bytes())
    assert [command["returncode"] for command in evidence["ordinary_commands"]] == [None]
