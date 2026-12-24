"""Raw-bytes Git for an explicit repository: the runner, commit-OID validation and literal tree rows."""

from __future__ import annotations

import re
import signal
import subprocess
from pathlib import Path

from booley.core.booley_layout import BOOLEY_DIR_NAME
from booley.runtime import platform_paths
from booley.runtime.git_environment import inherited_git_environment
from booley.runtime.git_facts import is_rememberable, run_remembered


class FileCommitError(RuntimeError):
    """Git could not run or answer, or a commit OID is unusable."""


class _GitExitError(FileCommitError):
    """A Git child that exited nonzero; its message is its stderr, or how it ended."""

    def __init__(self, args: tuple[str, ...], returncode: int, stderr: str) -> None:
        self.returncode = returncode
        self.stderr = stderr
        command = "git " + " ".join(args)
        if stderr:
            message = stderr
        elif returncode < 0:
            try:
                name = signal.Signals(-returncode).name
            except ValueError:  # a real-time signal has no name
                name = f"signal {-returncode}"
            message = f"{command} was killed by {name}"
        else:
            message = f"{command} failed with exit status {returncode} and no error output"
        super().__init__(message)


def raw_git(
    repository: Path,
    *args: str,
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
) -> bytes:
    """Run explicit-repository Git with raw bytes and caller-owned environment overrides."""
    environment = {
        **inherited_git_environment(),
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_LAZY_FETCH": "1",
    }
    environment.update(env or {})

    def run() -> subprocess.CompletedProcess[bytes]:
        return platform_paths.run_captured_bounded(
            ["git", *args],
            cwd=repository,
            env=environment,
            input=input_bytes,
            timeout=60,
            text=False,
        )

    try:
        if input_bytes is None and is_rememberable(args):
            result = run_remembered(["git", *args], repository, environment, text=False, run=run)
        else:
            result = run()
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FileCommitError(f"Git publication command failed: {exc}") from exc
    if result.returncode:
        stderr = result.stderr.decode("utf-8", "replace").strip()
        raise _GitExitError(args, result.returncode, stderr)
    return result.stdout


def validate_pin(repository: Path, pin: str) -> None:
    """A full canonical existing raw commit OID, before any write."""
    algorithm = raw_git(repository, "rev-parse", "--show-object-format").strip()
    length = 64 if algorithm == b"sha256" else 40
    if re.fullmatch(rf"[0-9a-f]{{{length}}}", pin) is None:
        raise FileCommitError("publication pin must be a full canonical commit OID")
    if raw_git(repository, "cat-file", "-t", pin).strip() != b"commit":
        raise FileCommitError("publication pin must name an existing commit")


def resolve_commit(repository: Path, revision: str) -> str:
    """The full id of the commit *revision* names; an option-like or unknown one raises."""
    if revision.startswith("-"):
        raise FileCommitError(f"{revision!r} is not a revision")
    raw = raw_git(repository, "rev-parse", "--verify", f"{revision}^{{commit}}")
    return raw.decode("utf-8", "replace").strip()


def tree_rows(repository: Path, commit: str) -> dict[bytes, bytes]:
    """Literal recursive tree rows, preserving every path byte."""
    result: dict[bytes, bytes] = {}
    for row in raw_git(repository, "ls-tree", "-r", "-z", commit).split(b"\0"):
        if row:
            metadata, name = row.split(b"\t", 1)
            result[name] = metadata
    return result


def commit_file(repository: Path, commit: str, path: str) -> bytes | None:
    """The blob at *path* in *commit*, or None when absent. Raises if not a regular file."""
    try:
        kind = raw_git(repository, "cat-file", "-t", f"{commit}:{path}").strip()
    except FileCommitError:
        return None
    if kind != b"blob":
        raise FileCommitError(f"{path} is a {kind.decode('utf-8', 'replace')}, not a file")
    return raw_git(repository, "cat-file", "blob", f"{commit}:{path}")


# Where a commit may keep its Booley Config, in lookup order (ADR 0111). The markers are
# bare file names, not the live layout's paths, so a pre-move commit resolves as it always did.
_COMMIT_CONFIG_DIRS = (BOOLEY_DIR_NAME, f"{BOOLEY_DIR_NAME}/config")
_CONFIG_MARKERS = ("booley.toml", "pipeline.toml")


def _in_tree(repository: Path, commit: str, path: str) -> bool:
    try:
        raw_git(repository, "cat-file", "-e", f"{commit}:{path}")
    except FileCommitError:
        return False
    return True


def commit_config_dir(repository: Path, commit: str) -> str | None:
    """Where *commit* keeps its Booley Config, repository-relative, or None without one.

    ``.booley`` when the commit's tree holds ``.booley/booley.toml`` or
    ``.booley/pipeline.toml``, else ``.booley/config`` when it holds either there
    (ADR 0111). A commit with both reads ``.booley`` for key resolution (as
    earlier releases did), while commit export refuses colliding layouts.
    """
    for directory in _COMMIT_CONFIG_DIRS:
        if any(_in_tree(repository, commit, f"{directory}/{name}") for name in _CONFIG_MARKERS):
            return directory
    return None
