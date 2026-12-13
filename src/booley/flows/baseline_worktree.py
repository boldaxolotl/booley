"""Ephemeral commit export for baseline (delta) synthesis / implementation runs.

Both :mod:`asic_synthesize` and :mod:`fpga_impl` accept ``--baseline <git ref>``:
re-run the Flow at a past commit and compare QoR metrics. This module exports
the baseline commit (and its pinned submodules) into a throwaway directory in
system temp (honouring ``TMPDIR``), with no Git worktree registration and no
``.git``, leaving the caller's working tree and Booley Directory untouched. The
export is removed on context exit, even on failure or cancellation.

The live Booley Directory is copied as a Snapshot (ADR 0082) without overwriting
files tracked in the baseline commit. A checkout whose ``.booley`` has its own
``.git`` is refused, as in every commit export.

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
import shutil
import subprocess
import tempfile
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from booley.config.coverage_waiver_inputs import parse_coverage_waiver_config
from booley.config.flow_enablement import FlowConfigError, flow_enabled
from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME, BooleyPaths
from booley.core.booley_layout import BooleyLayoutError
from booley.core.config_paths import resolve_toml
from booley.core.directories import safe_rmtree
from booley.flows import job_resources
from booley.runtime.commit_export import CommitExportError, export_commit, require_real_placement
from booley.runtime.project_prepare import find_post_setup_hook, prepare_project
from booley.runtime.worktrees import (
    WorktreeError,
    copy_root_fusesoc_ignore,
    copy_snapshot,
    skipped_line,
)

logger = logging.getLogger(__name__)

_ATOMIC_SNAPSHOT_DIRS = (
    booley_dir_parts.HOOKS,
    booley_dir_parts.GENERATORS,
    booley_dir_parts.MCP_TOOLS,
    booley_dir_parts.SELFTEST,
)


class BaselineWorktreeError(RuntimeError):
    """The baseline commit export could not be fully materialized.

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
def baseline_worktree(project_root: Path, ref: str) -> Iterator[Path]:
    """Yield a clean commit export for *ref* in system temp, then remove it."""
    project_root = Path(project_root)
    commit = resolve_baseline_commit(project_root, ref)
    short = git_short_sha(commit, project_root)
    scratch = Path(tempfile.mkdtemp(prefix="booley-baseline-"))
    checkout = scratch / f"baseline-{short}"
    try:
        try:
            export_commit(project_root, commit, checkout)
        except CommitExportError as exc:
            raise BaselineWorktreeError(str(exc)) from exc
        dangling = _prepare_baseline_booley_dir(project_root, checkout, scratch)
        try:
            marker = BooleyPaths.for_checkout(checkout).build_path(
                booley_dir_parts.COMMIT_EXPORT_MARKER
            )
        except BooleyLayoutError as exc:
            raise BaselineWorktreeError(str(exc)) from exc
        marker.touch(exist_ok=True)
        copy_root_fusesoc_ignore(project_root, checkout)
        with job_resources.common_booley_dir_scope(_main_booley_dir(project_root)):
            _run_post_setup(checkout, ref)
            _refuse_dangling_links(dangling, checkout, ref)
            yield checkout
    finally:
        _cleanup_baseline_export(scratch)


def _main_booley_dir(project_root: Path) -> Path | None:
    try:
        return BooleyPaths.for_checkout(project_root).common_dir
    except (OSError, RuntimeError, ValueError):
        return None


def resolve_baseline_commit(project_root: Path, ref: str) -> str:
    result = _git(
        project_root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}", timeout=30
    )
    if result.returncode != 0 or not result.stdout.strip():
        detail = (result.stderr or result.stdout or "").strip()
        raise BaselineWorktreeError(
            f"cannot resolve baseline ref {ref!r}: {detail or result.returncode}"
        )
    return result.stdout.strip()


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


def _live_checkout_booley_dir(project_root: Path) -> Path | None:
    try:
        return BooleyPaths.for_checkout(project_root).checkout_dir
    except FileNotFoundError:
        return None


def _prepare_baseline_booley_dir(project_root: Path, checkout: Path, scratch: Path) -> list[Path]:
    """Copy the live Booley Directory Snapshot and retarget links in the baseline's copy."""
    dst = checkout / BOOLEY_DIR_NAME
    try:
        require_real_placement(checkout, dst)
    except CommitExportError as exc:
        raise BaselineWorktreeError(str(exc)) from exc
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
            _drop_shadowed_snapshot_entries(staging, dst)
            _merge_missing_entries(staging, dst)
            safe_rmtree(staging, protect_git_root=False)
    except (WorktreeError, OSError) as exc:
        raise BaselineWorktreeError(
            f"copying Booley Directory Snapshot from {src} into baseline export failed: {exc}"
        ) from exc
    for path in skipped:
        logger.info("%s", skipped_line(path))


def _committed_waiver_dir(dst: Path) -> Path | None:
    """Return the committed ``project_data_repository`` waiver dir relative to *dst*, if any."""
    toml_path = resolve_toml(dst)
    if not toml_path.is_file():
        return None
    try:
        with toml_path.open("rb") as handle:
            waiver = parse_coverage_waiver_config(tomllib.load(handle))
    except (OSError, UnicodeDecodeError, ValueError, tomllib.TOMLDecodeError):
        return None
    if waiver is None or waiver.anchor != "project_data_repository":
        return None
    return booley_dir_parts.CONFIG_FOLDER.under(Path()) / waiver.directory


def _remove_staging_entry(path: Path) -> None:
    if not os.path.lexists(path):
        return
    if not path.is_symlink() and path.is_dir():
        safe_rmtree(path, protect_git_root=False)
    else:
        path.unlink()


def _drop_shadowed_snapshot_entries(staging: Path, dst: Path) -> None:
    """Drop Snapshot config entries that would shadow or dilute committed config in *dst*."""
    config_tomls = (booley_dir_parts.BOOLEY_TOML, booley_dir_parts.PIPELINE_TOML)
    has_committed_toml = any(os.path.lexists(row.under(dst)) for row in config_tomls)
    if has_committed_toml:
        for row in config_tomls:
            _remove_staging_entry(row.under(staging))
    waiver = _committed_waiver_dir(dst if has_committed_toml else staging)
    atomic_dirs = (
        *(row.under(Path()) for row in _ATOMIC_SNAPSHOT_DIRS),
        *([waiver] if waiver is not None else ()),
    )
    for rel in atomic_dirs:
        if os.path.lexists(dst / rel):
            _remove_staging_entry(staging / rel)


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
            f"baseline ref {ref!r} has no source for Booley Directory "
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
    return _lexical_path((state_dir / rel).parent / link_text)


def _is_transient_booley_target(relative: Path) -> bool:
    """True when *relative* names transient Booley Directory storage rather than authored content."""
    if relative == Path():
        return False
    try:
        return (
            booley_dir_parts.booley_dir_class(relative)
            is not booley_dir_parts.BooleyDirClass.VERSIONED
        )
    except booley_dir_parts.UnclassifiedBooleyPathError:
        head = relative.parts[0]
        try:
            booley_dir_parts.booley_dir_class(head)
        except booley_dir_parts.UnclassifiedBooleyPathError:
            return booley_dir_parts.is_booley_reserved_path(head)
        return False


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
