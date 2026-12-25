"""Regression tests for the POSIX FuseSoC launcher fork-server pool."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from booley.fusesoc.launcher import LAUNCHER
from tests import fusesoc_launcher_pool

pytestmark = pytest.mark.skipif(
    not hasattr(os, "fork") or not hasattr(os, "mkfifo"),
    reason="FuseSoC launcher fork-server runs on POSIX only",
)


def test_fusesoc_launcher_pool_serves_calls_and_recovers_after_timeout(tmp_path: Path) -> None:
    assert fusesoc_launcher_pool.is_installed()
    before = fusesoc_launcher_pool.served_count()

    first = subprocess.run(
        [sys.executable, "-P", str(LAUNCHER), "--version"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert first.returncode == 0, first.stderr
    assert first.stdout.strip()
    assert fusesoc_launcher_pool.served_count() > before

    # Opening a FIFO with no writer blocks inside the forked child; caller's
    # timeout must trigger promptly, kill the worker's process group, and never
    # leave a stale reply in the pipe for the following call.
    fifo = tmp_path / "blocked.fifo"
    os.mkfifo(fifo)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run(
            [sys.executable, "-P", str(LAUNCHER), f"--ignored-dirs-file={fifo}", "core", "list"],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 4.0, f"timeout took {elapsed:.2f}s"

    after = subprocess.run(
        [sys.executable, "-P", str(LAUNCHER), "--version"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert after.returncode == 0, after.stderr
    assert after.stdout == first.stdout
