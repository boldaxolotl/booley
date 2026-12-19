"""Concurrency safety of ``PathToolFake`` call logging."""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tests.path_tool_fake import PathToolFake


def test_child_ignores_incomplete_trailing_log_line(tmp_path: Path) -> None:
    """A child process ignores an in-progress append (no trailing newline) in the call log."""
    fake = PathToolFake(tmp_path, "tool")
    fake.answer("ping", stdout="first\n")
    fake.answer("ping", stdout="second\n")

    complete = json.dumps({"args": ["ping"], "words": ["ping"], "input": None, "env": []})
    partial = '{"args": ["ping"], "words": ["pi'
    fake.log_file.write_bytes(f"{complete}\n{partial}".encode())

    result = subprocess.run(
        [str(fake.executable), "ping"], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "second\n"


def test_concurrent_child_invocations_all_succeed_and_log(tmp_path: Path) -> None:
    """Concurrent invocations crossing 4 KiB page boundaries all succeed and log cleanly."""
    fake = PathToolFake(tmp_path, "tool")
    fake.answer("run", stdout="ok\n")
    count = 8

    def invoke(index: int) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(fake.executable), "run", f"--id={index}"],
            capture_output=True,
            text=True,
            check=False,
        )

    with ThreadPoolExecutor(count) as pool:
        results = list(pool.map(invoke, range(count)))

    assert all(res.returncode == 0 and res.stdout == "ok\n" for res in results), [
        (res.returncode, res.stderr) for res in results
    ]
    assert len(fake.calls()) == count
