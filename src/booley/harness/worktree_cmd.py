"""``booley worktree prepare [PATH]``: prepare a linked worktree made by Git or T3 Code.

The worktree gets a Booley Directory, Git settings, and the post-setup hook, and the
run undoes what it created when a step fails. A Versioned Booley Directory gets a Paired
Checkout on ``booley-worktree/<folder>`` at its last commit (uncommitted files are named in
a warning and left out); a non-versioned Booley Directory gets a Snapshot. After the
post-setup hook, prepare writes the Stealth core projections a Flow run writes (a failure
there only warns) and links the root AGENTS.md and CLAUDE.md to the worktree's own
guidance file.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from booley.core.booley_layout import BooleyLayoutError
from booley.flows.execution import FlowConfigError, flow_enabled
from booley.runtime.booley_dir import own_booley_dir
from booley.runtime.project_prepare import find_post_setup_hook, prepare_project
from booley.runtime.project_worktree_pairing import (
    ProjectPairingError,
    project_pairing_source,
    prune_missing_checkouts,
)
from booley.runtime.worktree_paths import worktree_booley_dir
from booley.runtime.worktree_prepare import (
    PrepareTarget,
    WorktreeBooleyDir,
    WorktreePrepareError,
    check_booley_dir,
    give_booley_dir,
    prepare_target,
    remove_booley_dir,
)
from booley.runtime.worktree_setup import (
    WorktreeSetupError,
    configure_worktree_git,
    copy_root_fusesoc_ignore,
    mark_fusesoc_ignore,
)
from booley.runtime.worktree_snapshot import SnapshotError, skipped_line

# Left-out Project files named in the warning before it falls back to a count.
_LEFT_OUT_LISTED = 10


def add_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``booley worktree`` with its ``prepare`` command."""
    parser = subparsers.add_parser(
        "worktree",
        help="Prepare a linked worktree made with Git or T3 Code",
        description="Prepare a linked Git worktree for this Project.",
    )
    commands = parser.add_subparsers(dest="worktree_command", metavar="{prepare}", required=True)
    _add_prepare_parser(commands)


def _add_prepare_parser(commands: argparse._SubParsersAction) -> None:
    prepare = commands.add_parser(
        "prepare",
        help="Give a worktree made with Git or T3 Code its own Booley Directory",
        description=(
            "Prepare the linked worktree at PATH (default: the current directory), made "
            "by Git or T3 Code. It gets a Paired Checkout on booley-worktree/<folder> from the Booley Directory repository's "
            "last commit (uncommitted files are named in a warning and left out), or a "
            "Snapshot, or nothing when Git tracks the Booley Directory. It also prunes "
            "the Booley Directory repository's registrations whose folders are gone and "
            "deletes the booley-worktree/* branches no checkout has when all their commits "
            "are on its branch, applies the worktree Git settings, runs the post-setup hook, "
            "writes the Stealth core projections a Flow run writes, "
            "and links the root AGENTS.md and CLAUDE.md to the worktree's own guidance file. "
            "It does nothing outside a Booley Project and refuses the main checkout and "
            "a Booley Directory outside the checkout. If a step fails, the run deletes what it "
            "created; a core projection or guidance link failure only warns. A second run "
            "keeps what exists, refreshes the projections, repairs the links, and runs the "
            "hook again. Submodules are not filled."
        ),
    )
    prepare.add_argument(
        "path",
        nargs="?",
        type=Path,
        metavar="PATH",
        help="a folder in the linked worktree (default: the current directory)",
    )


class WorktreePostSetupError(Exception):
    """The post-setup step failed."""


class WorktreeMountRepairError(Exception):
    """A worktree registration naming a former mount point cannot be repaired."""


def _repair_mount_registrations(project_root: Path) -> None:
    """Repair registrations naming a former mount before a prune can delete them."""
    from booley.runtime.mount_history import MountHistoryError
    from booley.runtime.worktree_mount_repair import repair_mount_registrations

    try:
        result = repair_mount_registrations(project_root)
    except MountHistoryError as exc:
        raise WorktreeMountRepairError(
            f"cannot check worktree registrations after a Sandbox mount point change: {exc}"
        ) from exc
    if result.problems:
        raise WorktreeMountRepairError(
            "worktree registrations name a former Sandbox mount point and cannot be repaired; "
            "nothing was created:\n" + "\n".join(p.message() for p in result.problems)
        )


def run(args: argparse.Namespace, project_root: Path) -> int:
    """Dispatch ``prepare``."""
    return _prepare(args.path or project_root)


def _left_out_warning(paths: tuple[str, ...], source: Path) -> str:
    """One warning naming the first uncommitted Project files the Paired Checkout lacks."""
    listed = ", ".join(paths[:_LEFT_OUT_LISTED])
    if len(paths) > _LEFT_OUT_LISTED:
        listed += f", and {len(paths) - _LEFT_OUT_LISTED} more"
    return (
        f"WARNING: the Paired Checkout was made from the last commit of {source.name}; "
        f"{len(paths)} uncommitted or untracked file(s) there were left out: {listed}. "
        f"Commit them in {source.name} to include them in later worktrees."
    )


def run_post_setup(booley_dir: Path, worktree: Path, name: str) -> None:
    """Run the Project's post-setup hook in *worktree*, logging its output under *booley_dir*."""
    hook = find_post_setup_hook(worktree)
    if hook is None:
        return
    log = booley_dir / "worktrees" / ".logs" / f"{name}.log"
    shown = os.path.relpath(hook, worktree)
    print(f"Running post-setup hook {shown} (log: {log})...", file=sys.stderr)
    try:
        sim_enabled = flow_enabled("sim", worktree)
    except FlowConfigError as exc:
        raise WorktreePostSetupError(f"cannot read the worktree's Flow settings: {exc}") from exc
    result = prepare_project(worktree, worktree, slug=name, sim_flow_enabled=sim_enabled, log=log)
    if not result.ok:
        raise WorktreePostSetupError(f"{result.error}: {shown}; log: {log}")


# Failures reported as one ERROR line; anything else is a defect and propagates.
_PREPARE_FAILURES = (
    WorktreePostSetupError,
    WorktreeMountRepairError,
    ProjectPairingError,
    WorktreeSetupError,
    OSError,
    WorktreePrepareError,
    SnapshotError,
    BooleyLayoutError,
    ValueError,
)


def _prepare(path: Path) -> int:
    """``booley worktree prepare``: set up the linked worktree at *path*; 0 also outside a Project."""
    from booley.core.layout_lock import layout_gate

    try:
        target = prepare_target(path)
        if target is None:
            print("not in a Booley Project; nothing to prepare", file=sys.stderr)
            return 0
        worktree_booley_dir(target.main)
        with layout_gate(target.main):
            made, source = _prepare_locked(target)
    except _PREPARE_FAILURES as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    for skipped in made.skipped:
        print(skipped_line(skipped), file=sys.stderr)
    if made.left_out and source is not None:
        print(_left_out_warning(made.left_out, source), file=sys.stderr)
    try:
        run_post_setup(own_booley_dir(target.main), target.worktree, target.name)
    except BaseException as exc:
        _undo_prepare(target, made, source, exc)
        if not isinstance(exc, _PREPARE_FAILURES):
            raise
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    _reconcile_core_library(target.worktree)
    _link_root_guidance(target.main, target.worktree, made.path)
    kept = "" if made.created else " (kept)"
    print(f"Prepared worktree {target.name!r}: {made.kind}{kept}", file=sys.stderr)
    return 0


def _reconcile_core_library(worktree: Path) -> None:
    """Delete the root core copies older versions wrote, as a Flow run does; a failure only warns."""
    from booley.fusesoc import core_projection

    try:
        core_projection.reconcile_core_library(worktree)
    # ValueError: a config that is not UTF-8.
    except (core_projection.CoreProjectionError, OSError, ValueError) as exc:
        print(
            f"WARNING: stealth core copies not refreshed: {exc}; the next Flow run reports it",
            file=sys.stderr,
        )


def _link_root_guidance(main: Path, worktree: Path, booley_dir: Path) -> None:
    """Create or repair the root guidance links, as init does; a failure only warns."""
    from booley.core.layout_lock import layout_gate
    from booley.harness.setup.guidance_links import CANON_NAME, ensure_guidance_links
    from booley.runtime.init_plan import InitPreconditionError

    if not (booley_dir / CANON_NAME).is_file():
        return
    try:
        with layout_gate(main):  # concurrent prepares share info/exclude
            ensure_guidance_links(worktree, booley_dir)
    except (OSError, InitPreconditionError, BooleyLayoutError) as exc:
        print(f"WARNING: root guidance links not created: {exc}", file=sys.stderr)


def _prepare_locked(target: PrepareTarget) -> tuple[WorktreeBooleyDir, Path | None]:
    """Run the prepare steps that need the layout gate; return the Booley Directory and its source."""
    main_dir = own_booley_dir(target.main)
    _repair_mount_registrations(target.main)
    source = project_pairing_source(target.main)
    check_booley_dir(target, source)  # refuse before anything is written
    if source is not None:
        prune_missing_checkouts(source)
    mark_fusesoc_ignore(main_dir, paired=source is not None)
    configure_worktree_git(target.main, target.worktree, booley_dir=main_dir)
    copy_root_fusesoc_ignore(target.main, target.worktree)
    return give_booley_dir(target, source), source


def _undo_prepare(
    target: PrepareTarget, made: WorktreeBooleyDir, source: Path | None, failure: BaseException
) -> None:
    """Remove what the run created after the hook failed; the post-setup hook runs outside the gate."""
    from booley.core.layout_lock import layout_gate

    try:
        with layout_gate(target.main):
            remove_booley_dir(target, made, source)
    except _PREPARE_FAILURES as cleanup:
        failure.add_note(f"rollback failed: {cleanup}")
        print(f"ERROR: rollback failed: {cleanup}", file=sys.stderr)
