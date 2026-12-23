"""Which repositories create worktrees, and the Git setting that keeps their registrations."""

from __future__ import annotations

import subprocess
from pathlib import Path

from booley.core.booley_dir import BooleyPaths, is_leftover_booley_dir_repository
from booley.runtime import platform_paths
from booley.runtime.git_environment import inherited_git_environment

WORKTREE_PRUNE_KEY = "gc.worktreePruneExpire"
WORKTREE_PRUNE_VALUE = "never"


def worktree_policy_repositories(
    project_root: Path, *, booley_dir: Path | None = None
) -> tuple[Path, ...]:
    """Return durable repositories that create worktrees.

    An external Booley Directory with its own repository is one; a ``.git`` left
    inside the Project's own Booley Directory is not (ADR 0108).
    """
    repositories = [project_root]
    if booley_dir is None:
        try:
            booley_dir = BooleyPaths.for_checkout(project_root).checkout_dir
        except FileNotFoundError:
            return tuple(repositories)
    if (
        booley_dir != project_root
        and not is_leftover_booley_dir_repository(project_root, booley_dir)
        and _standalone_repository(booley_dir)
    ):
        repositories.append(booley_dir)
    return tuple(repositories)


def _standalone_repository(repository: Path) -> bool:
    if not (repository / ".git").is_dir():
        return False
    try:
        result = platform_paths.run_captured_bounded(
            ["git", "-C", str(repository), "rev-parse", "--show-toplevel"],
            timeout=10,
            env=inherited_git_environment(),
            errors="strict",
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0 or not result.stdout.strip():
        return False
    try:
        return Path(result.stdout.strip()).resolve() == repository.resolve()
    except OSError:
        return False


def read_worktree_prune_expire(project_root: Path) -> str | None:
    """Return the repo's ``gc.worktreePruneExpire`` value, or None if unset.

    Also returns None when *project_root* is not a git repo; callers distinguish
    that case themselves if they care.

    Raises:
        OSError: Git cannot be started.
        subprocess.TimeoutExpired: Git did not answer.
    """
    result = platform_paths.run_captured_bounded(
        ["git", "-C", str(project_root), "config", "--get", WORKTREE_PRUNE_KEY],
        timeout=10,
        errors="strict",
    )
    return (result.stdout.strip() or None) if result.returncode == 0 else None
