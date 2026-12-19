"""Remove the Sandbox spec file a version-5 issue wrote into the Project (ADR 0105)."""

from __future__ import annotations

import contextlib
import hashlib
import os
import subprocess
from pathlib import Path

from booley.core.sandbox_layout import devcontainer_path
from booley.runtime import platform_paths
from booley.runtime.git_environment import inherited_git_environment
from booley.runtime.regular_file import (
    open_dir_from_pinned_root,
    open_from_pinned_root,
    pin_trusted_root,
)

_SPEC_FILE = devcontainer_path(Path())
# Far above any generated spec; a writer may grow the file while issuance runs.
_MAX_SPEC_BYTES = 1 << 20
# Each step names an entry relative to a held directory; Windows has no ``dir_fd``.
_DIR_FD_CALLS = frozenset({os.open, os.stat, os.unlink, os.rmdir})


def remove_v5_spec_file(project: Path, digest: str) -> None:
    """Remove the spec file a version-5 issue wrote when it is provably unchanged.

    Another Sandbox may write the Project meanwhile, so the file is checked and
    removed through descriptors held open. Any doubt leaves it in place and
    raises nothing.
    """
    if not os.supports_dir_fd >= _DIR_FD_CALLS:
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        root = pin_trusted_root(project)
        try:
            _remove_under(root, project, digest)
        finally:
            os.close(root)


def _remove_under(root: int, project: Path, digest: str) -> None:
    directory = open_dir_from_pinned_root(root, _SPEC_FILE.parent)
    try:
        spec, hashed = open_from_pinned_root(directory, Path(_SPEC_FILE.name))
        # Held open until the unlink, so no other file can take its inode number.
        with os.fdopen(spec, "rb") as handle:
            if hashed.st_nlink != 1:  # also linked under another name
                return
            if hashlib.sha256(handle.read(_MAX_SPEC_BYTES)).hexdigest() != digest:
                return
            if not _nothing_tracked(project):
                return
            entry = os.stat(_SPEC_FILE.name, dir_fd=directory, follow_symlinks=False)
            if _version(entry) != _version(hashed):  # swapped, or written since it was opened
                return
            os.unlink(_SPEC_FILE.name, dir_fd=directory)
        entry = os.stat(_SPEC_FILE.parent, dir_fd=root, follow_symlinks=False)
        if _identity(entry) == _identity(os.fstat(directory)):
            os.rmdir(_SPEC_FILE.parent, dir_fd=root)  # a remaining sibling raises ENOTEMPTY
    finally:
        os.close(directory)


def _nothing_tracked(project: Path) -> bool:
    """Whether Git answers that it tracks nothing under ``.devcontainer``, gitlinks included."""
    # icase: a case-insensitive file system maps a tracked `.DevContainer` onto this one.
    pathspec = f":(literal,icase){_SPEC_FILE.parent}"
    result = platform_paths.run_captured_bounded(
        ["git", "-c", "core.fsmonitor=false", "ls-files", "-z", "--", pathspec],
        timeout=10,
        cwd=project,
        # Inherited literal mode reads the magic pathspec as a file name and lists nothing.
        env={**inherited_git_environment(), "GIT_LITERAL_PATHSPECS": "0"},
    )
    return result.returncode == 0 and not result.stdout


def _identity(status: os.stat_result) -> tuple[int, int]:
    return status.st_dev, status.st_ino


def _version(status: os.stat_result) -> tuple[int, ...]:
    """Identity plus what any write or truncation changes."""
    return (*_identity(status), status.st_size, status.st_mtime_ns, status.st_ctime_ns)
