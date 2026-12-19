"""Per-worktree Reviewed Commit status for the Dashboard, gated by ``reviewed-commits``."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from booley.config.feature_flags import feature_enabled, readable_features
from booley.core.booley_dir import BooleyPaths
from booley.harness.dashboard.measurement import SHORT, first_parent_history
from booley.review.review_run import deciding_run, load_review_runs
from booley.runtime.pinned_history import FileCommitError, raw_git

FLAG = "reviewed-commits"


@dataclass(frozen=True)
class ReviewStatus:
    """One worktree's Reviewed Commit status for the Dashboard header."""

    text: str
    report: Path | None = None


def read_review_status(
    worktree: Path, *, main_booley_dir: Path | None = None
) -> ReviewStatus | None:
    """Newest Reviewed Commit in first-parent history when ``reviewed-commits`` is enabled."""
    if not feature_enabled(FLAG, readable_features(worktree)):
        return None
    try:
        head = (
            raw_git(worktree, "rev-parse", "--verify", "HEAD^{commit}")
            .decode("utf-8", "replace")
            .strip()
        )
        history = first_parent_history(worktree, head)
        store = main_booley_dir or BooleyPaths.for_checkout(worktree).common_dir
    except (FileCommitError, OSError, ValueError, RuntimeError):
        return None
    for commit, _tree in history:
        try:
            decided = deciding_run(load_review_runs(store, commit))
            if decided is None or not decided[2]:
                continue
            path, run, _ = decided
            text = f"Reviewed {commit[:SHORT]} ({run['kind']} Review Run {run['run_id']})"
        except (ValueError, KeyError, TypeError):
            continue  # A damaged run counts as not Reviewed.
        report = path.with_suffix(".md")
        return ReviewStatus(text, report.resolve() if report.is_file() else None)
    return None
