"""The ignore policy for ``.booley/``: transient Booley state Git must not track.

``booley init`` writes and backfills these patterns; Doctor warns when one is
missing. In a linked worktree Doctor skips a missing pattern that matches only
Common Booley State.
"""

from __future__ import annotations

from fnmatch import fnmatchcase

from booley.core.booley_dir_parts import BooleyDirClass, booley_dir_class

# Inside ``.booley/`` we ignore transient state that should never be
# committed (tmp scratch, runtime logs, lockfiles).  ``job_logs/`` holds
# per-session transcripts written by the MCP server when an outer Claude Code /
# Codex tab calls Booley Flows and Specialists (ADR 0012), and Standalone Job logs.
#
# Only *fixed-name*, Booley-owned local output paths belong here — patterns that are
# correct for every project. ``build/`` needs no pattern: it holds its own
# ``.gitignore`` of ``*`` (ADR 0111). ``flow-reports/``, ``mcp-tool-reports/`` and
# ``tmp/`` stay listed for what older layouts left there. ``/logs/`` holds
# root-level pre-intake diagnostics. ``.runtime/`` (dotted) holds Common runtime
# state and an older layout's scratch/EDA build tree;
# ``runtime/`` (no dot) is the container-lifetime bookkeeping dir — the doctor
# stamp (``runtime/doctor_stamp.json``), the developer probe, and the job-slot
# store all live there (F-6: it is a distinct dir from ``.runtime/``, not a
# typo — do not "dedupe" the two away).  ``worktrees/`` holds per-run git
# worktrees.  Project-configurable output dirs (``[flows.synth].output_dir``
# etc.) are deliberately NOT listed — they vary per project and often live
# outside ``.booley/``.
#
# ``__pycache__/`` + ``*.pyc``: Project-authored Python lifecycle hooks may
# still run in ``.booley/config/hooks/``. ``.managed/`` keeps a Git hook bundle that
# older versions left behind, and its temporary files, out of commits.
PROJECT_GITIGNORE_PATTERNS = (
    "/.directory-relocation.json",
    "tmp/",
    "flow-reports/",
    "mcp-tool-reports/",
    "reviewer-state/",
    "/logs/",
    "job_logs/",
    ".runtime/",
    "runtime/",
    "worktrees/",
    ".managed/",
    "__pycache__/",
    "*.pyc",
    "SETUP-REPORT.md",
    # Durable local evidence is transient to Git, including interrupted rewrites.
    "/reviewer-evidence/",
    "/setup-evidence/",
    "/PARITY-REPORT.md",
    # Measurement Runs (Common Booley State): local results, never committed.
    "/measurements/",
    # Developer Agents' plans and handoffs (Project AGENTS template): working notes.
    "/plans/",
    "/handoffs/",
    # T3 Code's worktrees (Common Booley State): nested checkouts, never committed.
    "/t3-worktrees/",
    # Common Booley State exists once, in the main checkout: Git never tracks it.
    "/result-cache/",
    "/docker/",
    "/reviews/",
    "/SETUP-PLAN.md",
    "/parity/",
    "/human-logs/",
)

PROJECT_GITIGNORE = "# Transient Booley state — do not commit.\n" + "".join(
    f"{pattern}\n" for pattern in PROJECT_GITIGNORE_PATTERNS
)


def _gitignore_line_key(line: str) -> str:
    """Normalize one ignore line so equivalent spellings compare equal.

    A pattern with a slash before its end is anchored to the ``.gitignore``
    directory either way, so ``/sub/dir/`` and ``sub/dir/`` match
    the same paths. A pattern without one (``worktrees/``) is not equivalent
    to its anchored form and keeps its spelling. A ``!`` re-include keeps its
    prefix and normalizes the pattern after it.
    """
    pattern = line.strip()
    negation = "!" if pattern.startswith("!") else ""
    pattern = pattern.removeprefix("!")
    body = pattern.removeprefix("/")
    return negation + (body if "/" in body.rstrip("/") else pattern)


def is_common_state_pattern(pattern: str) -> bool:
    """Whether the managed *pattern* matches only Common Booley State.

    A pattern with no slash before its end matches at every depth, below
    directories that hold Checkout Booley State too, so it does not.

    Raises:
        UnclassifiedBooleyPathError: The Booley Directory table does not
            classify the path an anchored pattern names.
    """
    path = pattern.removeprefix("/").rstrip("/")
    if not pattern.startswith("/") and "/" not in path:
        return False
    return booley_dir_class(path) is BooleyDirClass.COMMON


def missing_gitignore_patterns(content: str) -> list[str]:
    """Return the required ignore patterns that *content* does not already cover."""
    keys = {_gitignore_line_key(line) for line in content.splitlines()}
    return [
        pattern
        for pattern in PROJECT_GITIGNORE_PATTERNS
        if _gitignore_line_key(pattern) not in keys
    ]


def project_transient_pattern(path: str) -> str | None:
    """Return the canonical rule responsible for excluding a file or ancestor.

    This handles the fixed directory/basename patterns and ordered re-includes
    in PROJECT_GITIGNORE_PATTERNS, independently of a Project's stale ignore file.
    The first excluded ancestor wins; its last matching positive rule is
    responsible because Git cannot re-include a child of an excluded directory.
    """
    parts = path.split("/")
    for end in range(1, len(parts) + 1):
        responsible = None
        for pattern in PROJECT_GITIGNORE_PATTERNS:
            body = pattern.lstrip("!").strip("/")
            if pattern.endswith("/") and end == len(parts):
                continue
            expected = body.split("/")
            candidate = (
                parts[:end]
                if "/" in body or pattern.lstrip("!").startswith("/")
                else [parts[end - 1]]
            )
            if len(candidate) == len(expected) and all(
                fnmatchcase(value, glob) for value, glob in zip(candidate, expected, strict=True)
            ):
                responsible = None if pattern.startswith("!") else pattern
        if responsible is not None:
            return responsible
    return None


def is_project_transient_path(path: str) -> bool:
    """Whether Booley's canonical ignore policy excludes a file or ancestor."""
    return project_transient_pattern(path) is not None
