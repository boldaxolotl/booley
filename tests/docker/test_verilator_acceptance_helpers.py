"""Regression for the acceptance gate's abnormal termination cleanup."""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys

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
