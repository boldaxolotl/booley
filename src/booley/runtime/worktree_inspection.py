"""Diagnostic owner for the Project's Git worktrees and what they hold.

Takes a typed request and returns a :class:`DiagnosticReport`; the caller (Doctor)
only renders it. The owner knows nothing of Doctor, CLI orchestration or
rendering. It decides whether a linked worktree holds stale Common Booley State,
whether Git may prune worktree registrations, and whether a ``.core`` file under
the Booley Directory can shadow the source at the Project Root.

Permitted effects: runs read-only Git queries with a bound, lists the Booley
Directories and reads the venue through ``runtime_context``. It never repairs a
finding.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME, BooleyPaths
from booley.core.booley_layout import BooleyLayoutError
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.core.host_shell import quote_arg, writable_first
from booley.runtime import platform_paths, runtime_context
from booley.runtime.worktrees import (
    WORKTREE_PRUNE_KEY,
    WORKTREE_PRUNE_VALUE,
    list_worktrees,
    primary_checkout,
    read_worktree_prune_expire,
    untracked_common_paths,
    worktree_policy_repositories,
    worktree_state_dir,
)

__all__ = [
    "CoreShadowRequest",
    "WorktreeStateRequest",
    "inspect_core_shadow",
    "inspect_worktree_state",
]

_COMMON_STATE_PATHS_SHOWN = 5


@dataclass(frozen=True, slots=True)
class WorktreeStateRequest:
    """Inputs of the checks of every linked worktree and its registration."""

    project_root: Path
    # The inspected checkout's Booley Directory; ``None`` when it has none.
    booley_dir: Path | None


@dataclass(frozen=True, slots=True)
class CoreShadowRequest:
    """Inputs of the ``.core`` shadow check, which needs a Booley Directory."""

    project_root: Path
    booley_dir: Path


def inspect_worktree_state(request: WorktreeStateRequest) -> DiagnosticReport:
    """Check the linked worktrees for Common Booley State, then the prune guard."""
    findings = Findings()
    _check_common_state(request.project_root, findings)
    _check_prune_guard(request, findings)
    return findings.report()


def _check_common_state(project_root: Path, findings: Findings) -> None:
    """Warn when a linked worktree's Booley Directory holds untracked Common Booley State.

    Common Booley State lives once per Project, in the Main Booley Directory;
    a copy in a worktree is never read and goes stale. Older Snapshots copied
    it. Paths the Project repository tracks there arrive by checkout and are
    not reported.
    """
    try:
        main_dir = BooleyPaths.from_ambient(project_root).common_dir.resolve()
        # Git lists the primary checkout first; only linked worktrees can hold stale copies.
        linked = list_worktrees(primary_checkout(project_root))[1:]
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip() or f"git exited {exc.returncode}"
        findings.skip(
            f"Common Booley State in worktrees skipped - cannot list worktrees: {detail}"
        )
        return
    except (
        BooleyLayoutError,
        OSError,
        subprocess.TimeoutExpired,
        SourceCheckoutProjectError,
    ) as exc:
        findings.skip(f"Common Booley State in worktrees skipped - cannot list worktrees: {exc}")
        return
    scanned = 0
    warned = False
    for entry in linked:
        booley_dir = entry.path / BOOLEY_DIR_NAME
        if not booley_dir.is_dir() or booley_dir.resolve() == main_dir:
            continue
        try:
            untracked = untracked_common_paths(entry.path, booley_dir)
        except FileNotFoundError:
            continue  # A linked worktree removed while scanning.
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").strip() or f"git exited {exc.returncode}"
            findings.skip(f"Common Booley State in {booley_dir} skipped - {detail}")
            continue
        except (OSError, ValueError) as exc:
            findings.skip(f"Common Booley State in {booley_dir} skipped - {exc}")
            continue
        scanned += 1
        if untracked:
            warned = True
            _warn_common_state(booley_dir, untracked, findings)
    if not warned:
        findings.pass_(f"no Common Booley State in {scanned} worktree Booley Directories")


def _warn_common_state(booley_dir: Path, untracked: list[str], findings: Findings) -> None:
    shown = ", ".join(untracked[:_COMMON_STATE_PATHS_SHOWN])
    hidden = len(untracked) - _COMMON_STATE_PATHS_SHOWN
    if hidden > 0:
        shown += f", and {hidden} more"
    worktree = quote_arg(str(booley_dir.parent))
    findings.warn(
        f"{booley_dir} holds Common Booley State ({shown}); Booley reads it from the Main "
        "Booley Directory, so these copies are stale",
        f"save anything you still need from these paths, then delete them from {booley_dir}; "
        f"to remove this worktree, run {writable_first(worktree)}"
        f"`git worktree remove {worktree}`, not delete its directory",
        check_id="project-data.common-state-in-worktree",
        subject=str(booley_dir),
    )


def _check_prune_guard(request: WorktreeStateRequest, findings: Findings) -> None:
    """Keep automatic pruning disabled for legacy and fallback worktrees."""
    try:
        probe = platform_paths.run_captured_bounded(
            ["git", "-C", str(request.project_root), "rev-parse", "--git-dir"], timeout=10
        )
        if probe.returncode != 0:
            findings.skip("worktree prune guard: Project Root is not a git repo")
            return
        repositories = worktree_policy_repositories(
            request.project_root, booley_dir=request.booley_dir
        )
        values = [(repo, read_worktree_prune_expire(repo)) for repo in repositories]
    except (FileNotFoundError, subprocess.SubprocessError):
        findings.skip("worktree prune guard: git unavailable")
        return

    wrong = [(repo, value) for repo, value in values if value != WORKTREE_PRUNE_VALUE]
    if not wrong:
        findings.pass_(
            f"{WORKTREE_PRUNE_KEY}={WORKTREE_PRUNE_VALUE} "
            f"in {len(repositories)} worktree repository/repositories"
        )
        return
    repository, value = wrong[0]
    detail = f"set to {value!r}" if value else "unset"
    findings.fail(
        f"{WORKTREE_PRUNE_KEY} is {detail} — a host-side `git gc` can prune "
        f"legacy or fallback worktree registrations in {repository}",
        f"git -C {quote_arg(str(repository))} config {WORKTREE_PRUNE_KEY} {WORKTREE_PRUNE_VALUE}",
    )


def inspect_core_shadow(request: CoreShadowRequest) -> DiagnosticReport:
    """Ensure ``.booley/FUSESOC_IGNORE`` keeps worktree cores out of FuseSoC runs started by hand.

    Linked git worktrees under ``.booley/`` (``t3-worktrees/`` and
    ``worktrees/``) are full checkouts carrying COPIES of the project's ``.core`` files (same VLNV). A
    stale copy shadows the source at the Project Root in a FuseSoC run started by hand
    (its recursive ``--cores-root`` scan) — silently building the worktree's RTL, not ``/work``'s.
    Booley's own setup passes its ignored directories to the launcher and does not need the
    marker. ``booley init`` and ``booley worktree prepare`` drop the marker that suppresses
    this; catch a project that predates the fix (or whose marker was removed),
    escalating the message when a live shadowing ``.core`` is already present.
    """
    findings = Findings()
    booley_dir = request.booley_dir
    if booley_dir_parts.FUSESOC_IGNORE.under(booley_dir).is_file():
        findings.pass_(
            "FUSESOC_IGNORE present (worktree .core copies can't shadow source at the "
            "Project Root in FuseSoC runs started by hand)"
        )
        return findings.report()
    # Marker absent — is there a .core under .booley/ to shadow with right now?
    init = runtime_context.booley_init_hint(
        code=True,
        checkout=runtime_context.booley_dir_init_checkout(booley_dir, request.project_root),
    )
    worktrees = booley_dir_parts.WORKTREES.under(
        worktree_state_dir(request.project_root, booley_dir=booley_dir)
    )
    shadow_cores = [
        p for sub in (worktrees, booley_dir) if sub.is_dir() for p in sub.rglob("*.core")
    ]
    if shadow_cores:
        message = (
            f".booley/FUSESOC_IGNORE missing and {len(shadow_cores)} "
            ".core file(s) under .booley/ can shadow the source at the Project Root in "
            f"FuseSoC runs started by hand; Booley's own setup skips them; run {init} to add the marker"
        )
    else:
        message = (
            ".booley/FUSESOC_IGNORE missing; a future worktree's "
            ".core could shadow the source at the Project Root in FuseSoC runs "
            f"started by hand — run {init}"
        )
    findings.warn(message, check_id="fusesoc.worktree-core-shadow")
    return findings.report()
