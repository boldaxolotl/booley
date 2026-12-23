"""One call of the worktree owner, for the tests of its rules."""

from __future__ import annotations

from pathlib import Path

from booley.audit.diagnostic_results import DiagnosticReport


def inspect_worktrees(root: Path, booley_dir: Path | None = None) -> DiagnosticReport:
    """The owner's report on *root*'s linked worktrees; its ``.booley`` is the default."""
    from booley.runtime import worktree_inspection as owner

    return owner.inspect_worktree_state(
        owner.WorktreeStateRequest(root, booley_dir or root / ".booley")
    )
