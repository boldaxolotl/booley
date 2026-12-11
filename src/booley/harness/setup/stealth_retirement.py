"""Read-only report of what Stealth Mode and its Project Git hooks left in a Project."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME, BooleyPaths
from booley.core.sandbox_detection import sandbox_doctor
from booley.harness.setup.project_git_hook_reconcile import inspect_hook_retirement
from booley.runtime import runtime_context
from booley.runtime.git import find_git_common_dir, git_exclude_entries

_HOOKS_CHECK = "stealth.project-git-hooks"


def _check_inner_repository(booley_dir: Path, report: Findings) -> None:
    inner = booley_dir_parts.LEFTOVER_GIT.under(booley_dir)
    if not os.path.lexists(inner):
        return
    report.warn(
        f"{inner} makes the Booley Directory its own Git repository",
        "Booley never deletes it: keep a clone or archive of that repository first, because "
        "runs measured against its commits cannot be read without it; then remove the .git "
        "entry by hand and commit .booley/ in the Project repository",
        check_id="stealth.booley-dir-repository",
        subject=f"{BOOLEY_DIR_NAME}/.git",
    )


def _check_exclusion(project_root: Path, report: Findings) -> None:
    common = find_git_common_dir(project_root)
    if common is None or not git_exclude_entries(project_root, (BOOLEY_DIR_NAME,)):
        return
    report.warn(
        f"{common / 'info' / 'exclude'} hides /{BOOLEY_DIR_NAME} from Git",
        "once .booley/ is no longer its own repository, delete that one line (keep the "
        "others) so .booley/ can be committed",
        check_id="stealth.booley-dir-excluded",
        subject=BOOLEY_DIR_NAME,
    )


def _check_hooks(project_root: Path, report: Findings) -> None:
    try:
        retirement = inspect_hook_retirement(project_root)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        report.warn(
            f"could not inspect the Project Git hooks: {exc}",
            f"repair repository access and rerun {sandbox_doctor()}",
            check_id=_HOOKS_CHECK,
            subject="inspection-incomplete",
        )
        return
    if retirement is None:
        return
    init = runtime_context.booley_init_hint(checkout=project_root)
    for action in retirement.actions:
        report.warn(
            f"{action.path} is left from older Booley versions",
            f"delete [stealth] from booley.toml if declared, then run {init} to {action.detail}",
            check_id=_HOOKS_CHECK,
            subject=action.path.name,
        )
    for item in retirement.manual:
        report.warn(item.message, item.fix, check_id=_HOOKS_CHECK, subject=item.path.name)


def inspect_stealth_leftovers(project_root: Path) -> DiagnosticReport:
    """Every on-disk leftover of Stealth Mode in the checkout at *project_root*."""
    report = Findings()
    try:
        booley_dir = BooleyPaths.from_ambient(project_root).checkout_dir
    except (OSError, RuntimeError, ValueError):
        return report.report()  # the config load already says why no Project resolves
    _check_inner_repository(booley_dir, report)
    _check_exclusion(project_root, report)
    _check_hooks(project_root, report)
    return report.report()
