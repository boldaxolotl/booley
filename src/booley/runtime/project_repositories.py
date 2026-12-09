"""Repository discovery, path coordinates and bounded Git inspection for checkouts at their Project Roots."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from booley.runtime import platform_paths
from booley.runtime.git_environment import inherited_git_environment
from booley.runtime.git_facts import run_remembered


@dataclass(frozen=True)
class ProjectRepositoryChange:
    """One uncommitted repository-relative path."""

    path: str
    status: str


def is_git_worktree_root(path: Path) -> bool:
    """Return whether ``path`` is a healthy Git worktree rooted at itself."""
    if not (path / ".git").exists():
        return False
    result = run_git(path, "rev-parse", "--show-toplevel")
    if result.returncode != 0 or not result.stdout.strip():
        return False
    try:
        return Path(result.stdout.strip()).samefile(path)
    except OSError:
        return False


def is_standalone_git_repository(path: Path) -> bool:
    """Return whether ``path`` owns its healthy Git metadata directory."""
    return (path / ".git").is_dir() and is_git_worktree_root(path)


class GitDirectoryInspectionError(RuntimeError):
    """Git could not name the metadata directories of a path."""


@dataclass(frozen=True)
class GitDirectories:
    """A checkout's own Git directory and the repository's shared one, resolved."""

    git_dir: Path
    common_dir: Path


def git_directories(path: Path) -> GitDirectories:
    """Return the Git directory and common directory of the checkout containing *path*.

    Both come from one bounded ``git rev-parse`` with absolute path output, so
    every spelling of one checkout yields the same resolved pair. Raises
    :class:`GitDirectoryInspectionError` when *path* is not inside a checkout.
    """
    result = run_identity_query(
        path, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"
    )
    detail = result.stderr.strip() or result.stdout.strip()
    if result.returncode != 0:
        raise GitDirectoryInspectionError(f"{path} is not a Git checkout: {detail}")
    try:
        git_dir, common_dir = result.stdout.splitlines()
    except ValueError:
        raise GitDirectoryInspectionError(
            f"unexpected rev-parse output for {path}: {detail}"
        ) from None
    return GitDirectories(Path(git_dir).resolve(), Path(common_dir).resolve())


def ref_sha(source: Path, ref: str) -> str:
    result = run_git(source, "rev-parse", "--verify", ref)
    return result.stdout.strip() if result.returncode == 0 else ""


def parse_porcelain_z(stdout: str) -> tuple[ProjectRepositoryChange, ...]:
    """Parse NUL-delimited porcelain output, consuming rename origins."""
    fields = [field for field in stdout.split("\0") if field]
    changes: list[ProjectRepositoryChange] = []
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if len(record) < 4:
            continue
        status, path = record[:2], record[3:]
        if "R" in status or "C" in status:
            index += 1
        if path:
            changes.append(ProjectRepositoryChange(path, status))
    return tuple(changes)


def run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return platform_paths.run_captured_bounded(
            ["git", *args], timeout=30, cwd=cwd, env=inherited_git_environment(), errors="strict"
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(["git", *args], 1, "", str(exc))


def git_ls_files(source: Path, flags: list[str], paths: list[str]) -> list[str] | None:
    """Return what ``git ls-files`` with *flags* lists of *paths*, run in *source*.

    Git answers from the repository holding *source*. A nested repository is
    listed as its directory. ``None`` means Git cannot answer.
    """
    argv = ["git", "--literal-pathspecs", "ls-files", "-z", *flags, "--", *paths]
    try:
        result = platform_paths.run_captured_bounded(
            argv, timeout=30, cwd=source, env=inherited_git_environment(), text=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    # A nested repository is listed as ``dir/``.
    return [os.fsdecode(name).rstrip("/") for name in result.stdout.split(b"\0") if name]


def run_identity_query(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """:func:`run_git` for a checkout identity query a ``repository_facts`` scope remembers."""
    return run_remembered(
        ["git", *args],
        cwd,
        inherited_git_environment(),
        text=True,
        run=lambda: run_git(cwd, *args),
    )
