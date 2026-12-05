"""Native-submodule checks for a linked worktree that a directory migration moves."""

from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath

from booley.runtime import platform_paths

_TIMEOUT_S = 30
_INDEX_TIMEOUT_S = 300
_GIT_CONFIG = ("-c", "protocol.allow=never", "-c", "submodule.recurse=false")


class WorktreeRelocationError(RuntimeError):
    """A linked worktree fails a native-submodule check for the Booley Directory migration."""


def submodule_paths(repository: Path) -> list[Path]:
    """Return validated stage-zero gitlink paths from a repository index."""
    records = [record for record in _git_index(repository).split("\0") if record]
    paths: list[Path] = []
    for record in records:
        if not record.startswith("160000 "):
            continue
        metadata, separator, raw_path = record.partition("\t")
        fields = metadata.split()
        if not separator or len(fields) != 3:
            raise WorktreeRelocationError("Git index contains an invalid entry")
        _mode, _object_id, stage = fields
        if stage != "0":
            raise WorktreeRelocationError(f"Git index has a conflicted gitlink: {raw_path}")
        _validate_relative_path(raw_path)
        paths.append(Path(raw_path))
    if len(paths) != len(set(paths)):
        raise WorktreeRelocationError("Git index contains duplicate submodule paths")
    return paths


def _validate_relative_path(value: str) -> None:
    if (
        not value
        or value != value.strip()
        or not value.isprintable()
        or value.startswith(("-", "/"))
        or "\\" in value
        or PureWindowsPath(value).drive
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        raise WorktreeRelocationError(
            f"unsafe submodule path {value!r}; expected a repository-relative POSIX path"
        )


def _validate_source(source: Path) -> None:
    _validate_submodule_layout(source, source)


def _validate_submodule_layout(repository: Path, worktree_root: Path) -> None:
    paths = submodule_paths(repository)
    for relative in paths:
        submodule = repository / relative
        if not submodule.exists():
            continue
        if submodule.is_symlink() or not submodule.is_dir():
            raise WorktreeRelocationError(f"submodule path is unsafe: {submodule}")
        marker = submodule / ".git"
        if marker.is_file() or marker.is_symlink():
            shown = submodule.relative_to(worktree_root).as_posix()
            raise WorktreeRelocationError(
                f"worktree contains native Git submodule {shown!r}; "
                f"deinitialize native submodules in {repository} with "
                "`git submodule deinit -f --all`, then retry; no worktrees were moved "
                "because native submodule metadata is path-coupled"
            )
        if not marker.is_dir():
            if any(submodule.iterdir()):
                raise WorktreeRelocationError(
                    f"initialized submodule has no standalone repository: {submodule}"
                )
            continue
        top = Path(_git(submodule, "rev-parse", "--show-toplevel")).resolve()
        if top != submodule.resolve():
            raise WorktreeRelocationError(
                f"standalone submodule identity changed: expected {submodule}, got {top}"
            )
        _validate_submodule_layout(submodule, worktree_root)


def _git(repository: Path, *args: str) -> str:
    result = platform_paths.run_captured_bounded(
        ["git", *args], timeout=_TIMEOUT_S, cwd=repository, errors="strict"
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise WorktreeRelocationError(f"git {' '.join(args)} failed in {repository}: {detail}")
    return result.stdout.strip()


def _git_index(repository: Path) -> str:
    result = platform_paths.run_captured_bounded(
        ["git", *_GIT_CONFIG, "-C", str(repository), "ls-files", "--stage", "-z"],
        timeout=_INDEX_TIMEOUT_S,
        env=_offline_env(),
        errors="strict",
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or str(result.returncode)).strip()
        raise WorktreeRelocationError(f"running local Git command failed: {detail}")
    return result.stdout


def _offline_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env
