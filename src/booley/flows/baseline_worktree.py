"""Ephemeral commit export for baseline (delta) synthesis / implementation runs.

Both :mod:`asic_synthesize` and :mod:`fpga_impl` accept ``--baseline <git ref>``:
re-run the Flow at a past commit and compare QoR metrics. This module exports
the baseline commit (and its pinned submodules) into a throwaway directory in
system temp (honouring ``TMPDIR``), with no Git worktree registration and no
``.git``, leaving the caller's working tree and Booley Directory untouched. The
export is removed on context exit, even on failure or cancellation.

For a Paired Checkout, the Versioned Booley Directory is exported at the
recorded creation base's merge-base with HEAD, falling back to upstream only
without a recorded base; a detached paired HEAD uses its checked-out commit and
explicit pins use their exact commit. A standalone Versioned Booley Directory
exports its ``HEAD``. A non-versioned Booley Directory is copied as a Snapshot
(ADR 0082) without overwriting files tracked in the baseline commit.

Links in the baseline's Booley Directory are retargeted so Project content and
authored Booley Directory targets name the baseline's copy, transient Booley
Directory storage names the live Booley Directory, external links stay untouched,
and targets present live but missing at the baseline refuse the run. The
Project's post-setup hook runs in the finished export before dangling links are
checked.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from booley.config.flow_enablement import FlowConfigError, flow_enabled
from booley.core.booley_dir_links import lexical_booley_path
from booley.evidence.acceptance import PairedBaselineMode, PairedProjectBaseline
from booley.flows import job_resources
from booley.flows.terminal_progress import announce_unit
from booley.runtime.booley_dir import (
    in_checkout_booley_dir,
    resolve_checkout_booley_dir,
    resolve_common_booley_dir,
)
from booley.runtime.commit_export import CommitExportError, export_commit, versioned_booley_dir
from booley.runtime.filesystem_utils import safe_rmtree
from booley.runtime.project_gitignore import is_project_transient_path
from booley.runtime.project_prepare import find_post_setup_hook, prepare_project
from booley.runtime.project_repositories import RepositoryCheckoutError, paired_project_repository
from booley.runtime.worktree_setup import copy_root_fusesoc_ignore
from booley.runtime.worktree_snapshot import SnapshotError, copy_snapshot, skipped_line

logger = logging.getLogger(__name__)


class BaselineWorktreeError(RuntimeError):
    """The baseline checkout could not be fully materialized.

    Carries an actionable message (e.g. the ref does not exist, a submodule
    cannot be exported, or a Git filter is configured) that the Flow surfaces
    as an infrastructure error.
    """


def git_short_sha(ref: str, cwd: Path) -> str:
    """Resolve *ref* to its short SHA, falling back to a truncated ref string."""
    result = subprocess.run(
        ["git", "rev-parse", "--short", ref],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else ref[:8]


def git_full_sha(ref: str, cwd: Path) -> str | None:
    """Resolve *ref* to a full commit SHA, returning None on invalid input."""
    result = _git(cwd, "rev-parse", "--verify", f"{ref}^{{commit}}", timeout=30)
    return result.stdout.strip() if result.returncode == 0 else None


@contextmanager
def baseline_worktree(
    project_root: Path, ref: str, *, paired_project: PairedProjectBaseline | None = None
) -> Iterator[Path]:
    """Yield a clean commit export for *ref* in system temp, then remove it."""
    project_root = Path(project_root)
    commit = _resolve_baseline_commit(project_root, ref)
    booley_dir_commit = _resolve_paired_booley_commit(
        project_root, paired_project or PairedProjectBaseline.standalone()
    )
    short = git_short_sha(commit, project_root)
    scratch = Path(tempfile.mkdtemp(prefix="booley-baseline-"))
    checkout = scratch / f"baseline-{short}"
    try:
        try:
            export = export_commit(
                project_root,
                commit,
                checkout,
                booley_dir_commit=booley_dir_commit,
                export_booley_dir_submodules=True,
            )
        except CommitExportError as exc:
            raise BaselineWorktreeError(str(exc)) from exc
        dangling = _prepare_baseline_booley_dir(
            project_root, checkout, scratch, export.paired_commit
        )
        copy_root_fusesoc_ignore(project_root, checkout)
        with job_resources.common_booley_dir_scope(_main_booley_dir(project_root)):
            _run_post_setup(checkout, ref)
            _refuse_dangling_links(dangling, checkout, ref)
            yield checkout
    finally:
        _cleanup_baseline_export(scratch)


def _main_booley_dir(project_root: Path) -> Path | None:
    try:
        return resolve_common_booley_dir(project_root)
    except (OSError, RuntimeError, ValueError):
        return None


def _resolve_baseline_commit(project_root: Path, ref: str) -> str:
    result = _git(
        project_root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}", timeout=30
    )
    if result.returncode != 0 or not result.stdout.strip():
        detail = (result.stderr or result.stdout or "").strip()
        raise BaselineWorktreeError(
            f"cannot resolve baseline ref {ref!r}: {detail or result.returncode}"
        )
    return result.stdout.strip()


def _resolve_paired_booley_commit(project_root: Path, policy: PairedProjectBaseline) -> str | None:
    """Resolve the Paired Checkout commit to export, or ``None`` when none applies."""
    try:
        paired = paired_project_repository(project_root)
    except RepositoryCheckoutError as exc:
        raise BaselineWorktreeError(str(exc)) from exc
    if paired is None:
        if policy.pinned:
            raise BaselineWorktreeError(f"{policy.mode.value} Paired Checkout is unavailable")
        return None
    if policy.mode is PairedBaselineMode.ABSENT:
        raise BaselineWorktreeError("unexpected Paired Checkout: the baseline policy expects none")
    return policy.sha if policy.pinned else _paired_project_base_sha(paired.worktree)


def _cleanup_baseline_export(scratch: Path) -> None:
    try:
        safe_rmtree(scratch, protect_git_root=False)
    except OSError as exc:
        logger.warning("baseline export cleanup failed for %s: %s", scratch, exc)


def _run_post_setup(wt_dir: Path, ref: str) -> None:
    """Run the Project's post-setup hook in the baseline export, as ``booley worktree prepare`` does."""
    hook = find_post_setup_hook(wt_dir)
    if hook is None:
        return
    try:
        result = prepare_project(
            wt_dir, wt_dir, slug=wt_dir.name, sim_flow_enabled=flow_enabled("sim", wt_dir)
        )
    except FlowConfigError as exc:
        raise BaselineWorktreeError(
            f"cannot read the Flow settings of the baseline checkout of {ref!r}: {exc}"
        ) from exc
    if not result.ok:
        raise BaselineWorktreeError(
            f"{result.error} (hook {hook.name}) in the baseline checkout of {ref!r}"
        )


def _paired_project_base_sha(project_worktree: Path) -> str:
    """Resolve and announce the standalone Paired Checkout baseline, refusing probe failures."""
    try:
        branch = _git(project_worktree, "symbolic-ref", "--quiet", "HEAD", timeout=30)
        ref = branch.stdout.strip()
        if branch.returncode == 1 and not ref and not branch.stderr.strip():
            rule = "detached HEAD"
            sha = _paired_project_commit(
                project_worktree, "HEAD", "cannot resolve Paired Checkout HEAD"
            )
        elif branch.returncode == 0 and ref.startswith("refs/heads/"):
            rule, source = _paired_project_branch_base(
                project_worktree, ref.removeprefix("refs/heads/")
            )
            merge_base = _git(project_worktree, "merge-base", source, "HEAD", timeout=30)
            if merge_base.returncode != 0 or not merge_base.stdout.strip():
                raise BaselineWorktreeError(
                    "could not resolve Paired Checkout baseline fork point"
                )
            sha = merge_base.stdout.strip()
        else:
            raise BaselineWorktreeError(
                "could not inspect Paired Checkout branch: "
                f"{branch.stderr.strip() or 'HEAD is not a branch or detached commit'}"
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BaselineWorktreeError(f"could not resolve Paired Checkout baseline: {exc}") from exc
    logger.info("Paired Checkout baseline: %s -> %s", rule, sha)
    announce_unit(f"baseline: Paired Checkout {rule} -> {sha}")
    return sha


def _paired_project_branch_base(project_worktree: Path, branch: str) -> tuple[str, str]:
    base = _git(project_worktree, "config", "--get", f"branch.{branch}.booleyBase", timeout=30)
    ref = base.stdout.strip()
    if base.returncode == 1 and not ref and not base.stderr.strip():
        message = "Paired Checkout branch has no baseline upstream or recorded pairing base"
        return "upstream", _paired_project_commit(project_worktree, "@{upstream}", message)
    if base.returncode != 0:
        raise BaselineWorktreeError(
            f"could not read Paired Checkout recorded base: {base.stderr.strip() or base.returncode}"
        )
    message = (
        "Paired Checkout branch has an invalid recorded pairing base; expected a full commit ID"
    )
    if re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", ref) is None:
        raise BaselineWorktreeError(message)
    return "recorded base", _paired_project_commit(project_worktree, ref, message)


def _paired_project_commit(project_worktree: Path, ref: str, message: str) -> str:
    result = _git(
        project_worktree,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{ref}^{{commit}}",
        timeout=30,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise BaselineWorktreeError(message)
    return result.stdout.strip()


def _live_checkout_booley_dir(project_root: Path) -> Path | None:
    try:
        return resolve_checkout_booley_dir(project_root)
    except FileNotFoundError:
        return None


def _require_in_export_booley_dir(checkout: Path, dst: Path) -> None:
    """Refuse a committed symlink that redirects *dst* outside *checkout*."""
    current = checkout
    for part in dst.relative_to(checkout).parts:
        current = current / part
        if current.is_symlink():
            raise BaselineWorktreeError(
                f"committed symlink {current.relative_to(checkout).as_posix()} redirects "
                "the Booley Directory placement out of the baseline export"
            )
    if dst.exists() and not dst.resolve().is_relative_to(checkout.resolve()):
        raise BaselineWorktreeError(
            f"Booley Directory placement {dst} escapes the baseline export"
        )


def _prepare_baseline_booley_dir(
    project_root: Path, checkout: Path, scratch: Path, paired_commit: str | None
) -> list[Path]:
    """Populate a non-versioned Snapshot if needed and retarget links in the baseline Booley Dir."""
    dst = in_checkout_booley_dir(checkout)
    _require_in_export_booley_dir(checkout, dst)
    if paired_commit is not None:
        src = versioned_booley_dir(project_root)
        assert src is not None
    else:
        src = _live_checkout_booley_dir(project_root)
        if src is None or not src.is_dir():
            return []
        _populate_snapshot_booley_dir(src, dst, scratch)
    try:
        missing = _retarget_links(project_root, checkout, src, dst)
    except OSError as exc:
        raise BaselineWorktreeError(
            f"retargeting Booley Directory links from {src} into baseline export failed: {exc}"
        ) from exc
    return [dst / relative for relative in missing]


def _populate_snapshot_booley_dir(src: Path, dst: Path, scratch: Path) -> None:
    """Copy a Snapshot of *src* into *dst*, preserving any files exported from the baseline."""
    try:
        if not dst.exists():
            skipped = copy_snapshot(src, dst)
        else:
            staging = scratch / ".snapshot-staging"
            skipped = copy_snapshot(src, staging)
            _merge_missing_entries(staging, dst)
            safe_rmtree(staging, protect_git_root=False)
    except (SnapshotError, OSError) as exc:
        raise BaselineWorktreeError(
            f"copying Booley Directory Snapshot from {src} into baseline export failed: {exc}"
        ) from exc
    for path in skipped:
        logger.info("%s", skipped_line(path))


def _merge_missing_entries(source: Path, destination: Path) -> None:
    """Merge entries from *source* into *destination* without overwriting existing paths."""
    for entry in sorted(source.iterdir()):
        target = destination / entry.name
        if entry.is_symlink():
            if not os.path.lexists(target):
                target.symlink_to(entry.readlink(), target_is_directory=entry.is_dir())
        elif entry.is_dir():
            if not os.path.lexists(target):
                shutil.copytree(entry, target, symlinks=True)
            elif not target.is_symlink() and target.is_dir():
                _merge_missing_entries(entry, target)
        elif not os.path.lexists(target):
            shutil.copy2(entry, target, follow_symlinks=False)


def _refuse_dangling_links(links: list[Path], wt_dir: Path, ref: str) -> None:
    """Refuse the baseline when a resolution link's target is still missing after the hook."""
    missing = [str(link.relative_to(wt_dir)) for link in links if not link.exists()]
    if missing:
        raise BaselineWorktreeError(
            f"baseline ref {ref!r} has no source for stealth-core resolution "
            f"link(s) {', '.join(missing)}: the target exists in the working tree "
            "but not in the checkout, so the baseline cannot be built from that "
            "ref. Commit the target paths, build them in the post-setup hook, or "
            "pick a ref that contains them."
        )


def _symlinks_under(root: Path) -> list[Path]:
    """Every symlink in *root*'s tree, links to directories included."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            entry = Path(dirpath) / name
            if entry.is_symlink():
                found.append(entry)
    return found


def _source_link_target(state_dir: Path, rel: Path, link_text: Path) -> Path:
    """Resolve *link_text* lexically as it would resolve from *state_dir* / *rel*."""
    if state_dir.is_symlink():
        physical_parent = state_dir.resolve() / rel.parent
        return _lexical_path(
            lexical_booley_path(state_dir, _lexical_path(physical_parent / link_text))
        )
    return _lexical_path((state_dir / rel).parent / link_text)


def _is_transient_booley_target(relative: Path) -> bool:
    """True when *relative* names transient Booley Directory storage rather than authored content."""
    if relative == Path():
        return False
    posix = relative.as_posix()
    if posix == ".managed" or posix.startswith(".managed/"):
        return False
    return is_project_transient_path(posix) or is_project_transient_path(f"{posix}/_")


def _lexical_path(path: Path) -> Path:
    """Normalize an absolute path without following its symlink target."""
    value = os.path.abspath(os.path.normpath(path))  # noqa: PTH100 - lexical; do not follow links
    if os.name == "nt" and value.startswith("\\\\?\\"):
        value = value[4:]
    return Path(value)


def _retarget_links(project_root: Path, checkout: Path, src: Path, dst: Path) -> list[str]:
    """Retarget links in *dst* so Project/authored targets name *checkout* and transient live."""
    project_lex = _lexical_path(project_root)
    checkout_lex = _lexical_path(checkout)
    src_lex = _lexical_path(src)
    dst_lex = _lexical_path(dst)
    missing: list[str] = []
    for link in _symlinks_under(dst_lex):
        rel = link.relative_to(dst_lex)
        target = _source_link_target(src, rel, link.readlink())
        if _is_within(target, src_lex):
            rel_in_src = target.relative_to(src_lex)
            mirrored = dst_lex / rel_in_src
            if os.path.lexists(mirrored):
                _repoint(link, mirrored)
            elif _is_transient_booley_target(rel_in_src):
                _repoint(link, target, external=True)
            else:
                _repoint(link, mirrored, as_directory=target.is_dir())
                if not mirrored.exists() and target.exists():
                    missing.append(str(rel))
            continue
        if not _is_within(target, project_lex):
            continue
        in_checkout = checkout_lex / target.relative_to(project_lex)
        _repoint(link, in_checkout, as_directory=target.is_dir())
        if not in_checkout.exists() and target.exists():
            missing.append(str(rel))
    return sorted(missing)


def _is_within(path: Path, root: Path) -> bool:
    """True when *path* is *root* or sits under it (lexical, no resolution)."""
    return path == root or root in path.parents


def _repoint(
    link: Path, target: Path, *, as_directory: bool | None = None, external: bool = False
) -> None:
    """Replace *link* with a relative symlink to *target*."""
    link.unlink()
    if external:
        resolved_target = target.resolve()
        try:
            link_value = os.path.relpath(resolved_target, link.parent.resolve())
        except ValueError:
            link_value = str(resolved_target)
    else:
        link_value = os.path.relpath(target, link.parent)
    link.symlink_to(
        link_value, target_is_directory=target.is_dir() if as_directory is None else as_directory
    )


def _git(cwd: Path, *args: str, timeout: int) -> subprocess.CompletedProcess[str]:
    """Run a git subcommand under *cwd*, never raising on non-zero exit."""
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
    )
