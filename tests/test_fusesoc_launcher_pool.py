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
    cmd = [sys.executable, "-P", str(LAUNCHER)]
    first = subprocess.run(
        [*cmd, "--version"], capture_output=True, text=True, timeout=15, check=False
    )
    assert first.returncode == 0 and first.stdout.strip()
    assert fusesoc_launcher_pool.served_count() > before

    fifo = tmp_path / "blocked.fifo"
    os.mkfifo(fifo)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run(
            [*cmd, f"--ignored-dirs-file={fifo}", "core", "list"],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
    assert time.monotonic() - started < 4.0

    after = subprocess.run(
        [*cmd, "--version"], capture_output=True, text=True, timeout=15, check=False
    )
    assert after.returncode == 0 and after.stdout == first.stdout
