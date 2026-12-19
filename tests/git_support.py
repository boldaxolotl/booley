"""Plain Git and Stealth fixtures shared by tests that build real repositories.

``no_live_git_processes`` fakes the live Git process scan.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.subprocess_budget import run_bounded_child

CORE = """CAPI=2:
name: ::top:0
filesets:
  rtl: {files: [rtl.v], file_type: verilogSource}
  constraints:
    files: [.booley/config/cores/constraints/top.sdc]
    file_type: SDC
targets:
  top: {filesets: [rtl, constraints], toplevel: top, default_tool: verilator}
""".replace(" targets:", "targets:")


def no_live_git_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report no live Git process, so a stale-lock test never starts PowerShell or reads /proc."""
    monkeypatch.setattr("booley.runtime.git._iter_git_process_cmdlines", list)


def git(cwd: Path, *args: str) -> str:
    """Run git with a fixed identity and return its stripped output.

    Automatic maintenance is off: a detached repack started by one fixture
    commit would otherwise change the object store under a later assertion.
    """
    result = run_bounded_child(
        [
            "git",
            "-c",
            "user.name=Goal Test",
            "-c",
            "user.email=goal@test.invalid",
            "-c",
            "core.autocrlf=false",
            "-c",
            "maintenance.auto=false",
            "-c",
            "gc.auto=0",
            *args,
        ],
        cwd=cwd,
        check=True,
    )
    return result.stdout.strip()


def hostile(foreign: Path) -> dict[str, str]:
    """Git environment variables that point every Git call at *foreign*."""
    return {
        "GIT_DIR": str(foreign / ".git"),
        "GIT_COMMON_DIR": str(foreign / ".git"),
        "GIT_WORK_TREE": str(foreign),
        "GIT_INDEX_FILE": str(foreign / ".git/index"),
        "GIT_OBJECT_DIRECTORY": str(foreign / ".git/objects"),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(foreign / "missing-objects"),
        "GIT_PREFIX": "wrong/",
        "GIT_CEILING_DIRECTORIES": str(foreign.parent),
        "GIT_DISCOVERY_ACROSS_FILESYSTEM": "0",
        "GIT_ATTR_SOURCE": "0" * 40,
    }


def repository(path: Path) -> Path:
    """A new empty Git repository at *path* on ``main``."""
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "core.autocrlf", "false")
    return path


def commit_files(repo: Path, files: dict[str, str | None]) -> str:
    """Write (or, for None, delete) *files*, commit everything and return the SHA."""
    for name, text in files.items():
        target = repo / name
        if text is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")
    return git(repo, "rev-parse", "HEAD")
