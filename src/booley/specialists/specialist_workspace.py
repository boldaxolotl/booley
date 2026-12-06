"""Provider-independent workspace isolation for read-only Specialists."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal

from booley.agent_workspace.isolation import (
    WorkspaceSnapshot,
    hide_opposite_sources,
    owned_copy_roots,
)
from booley.core.models import AgentCallParams, AgentResult
from booley.runtime.owned_scratch import owned_tempdir

WorkspaceAccess = Literal["read_only", "read_write"]
MERGE_BASE_DIR_NAME = ".booley-merge-base"


@dataclass(frozen=True)
class MergeBaseSnapshot:
    """Read-only merge-base copies to materialize inside a Specialist snapshot."""

    source_root: Path
    commit: str
    paths: tuple[str, ...]


def _run_git(args: list[str], cwd: Path, *, text: bool = True) -> str | bytes:
    """Run a bounded git plumbing command or fail with its diagnostic."""
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=text)
    return result.stdout


def _git_root(cwd: Path) -> Path:
    output = _run_git(["rev-parse", "--show-toplevel"], cwd)
    assert isinstance(output, str)
    return Path(output.strip()).resolve()


def _visible_paths(root: Path) -> list[Path]:
    """Return tracked and ordinary untracked paths in the current worktree."""
    output = _run_git(
        ["ls-files", "-z", "--cached", "--others", "--exclude-standard"], root, text=False
    )
    assert isinstance(output, bytes)
    return [Path(os.fsdecode(raw)) for raw in output.split(b"\0") if raw]


def _safe_symlink_target(source: Path, real_root: Path, snapshot_root: Path) -> Path | None:
    """Map an in-worktree symlink target into the snapshot."""
    try:
        relative = source.resolve(strict=False).relative_to(real_root)
    except ValueError:
        return None
    return snapshot_root / relative


def _copy_path(source: Path, destination: Path, real_root: Path, snapshot_root: Path) -> None:
    """Copy one git-visible path without following symlinks."""
    if not source.parent.resolve().is_relative_to(real_root):
        raise ValueError(f"source parent escapes Project Root: {source.relative_to(real_root)}")
    if not source.exists() and not source.is_symlink():
        return  # tracked deletion in the live worktree
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_symlink():
        target = _safe_symlink_target(source, real_root, snapshot_root)
        if target is not None:
            destination.symlink_to(target, target_is_directory=source.is_dir())
    elif source.is_dir():
        destination.mkdir(exist_ok=True)
        for child in source.iterdir():
            if child.name != ".git":
                _copy_path(child, destination / child.name, real_root, snapshot_root)
        shutil.copystat(source, destination, follow_symlinks=False)
    else:
        shutil.copy2(source, destination, follow_symlinks=False)


def _populate_snapshot(real_root: Path, snapshot_root: Path) -> None:
    for relative in _visible_paths(real_root):
        _copy_path(real_root / relative, snapshot_root / relative, real_root, snapshot_root)


def initialize_snapshot_git(snapshot_root: Path, *, include_ignored: bool = False) -> None:
    """Record only the sources the agent is allowed to read.

    *include_ignored* records files a ``.gitignore`` would skip too, for a tree that
    was exported from a commit: its tracked files and its built inputs must all show.
    """
    _run_git(["init", "--quiet"], snapshot_root)
    _run_git(["add", "--all", *(["--force"] if include_ignored else [])], snapshot_root)
    _run_git(
        [
            "-c",
            "user.name=Booley",
            "-c",
            "user.email=booley@localhost",
            # Keep Git from spawning detached auto-maintenance that would still hold
            # files inside the snapshot (objects/maintenance.lock) while it is removed.
            "-c",
            "gc.auto=0",
            "-c",
            "maintenance.auto=false",
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            "read-only specialist snapshot",
        ],
        snapshot_root,
    )


def _replace_path(value: Any, old: str, new: str) -> Any:
    """Replace workspace paths recursively in agent-facing data."""
    if isinstance(value, str):
        # Agent output can embed Windows paths inside serialized JSON.
        escaped_old = json.dumps(old)[1:-1]
        escaped_new = json.dumps(new)[1:-1]
        return value.replace(escaped_old, escaped_new).replace(old, new)
    if isinstance(value, list):
        return [_replace_path(item, old, new) for item in value]
    if isinstance(value, dict):
        return {key: _replace_path(item, old, new) for key, item in value.items()}
    return value


def restore_result_paths(result: AgentResult, snapshot: WorkspaceSnapshot) -> AgentResult:
    """Translate disposable absolute paths back to their real-worktree form."""
    old = str(snapshot.snapshot_root)
    new = str(snapshot.real_root)
    return replace(
        result,
        output=_replace_path(result.output, old, new),
        structured=_replace_path(result.structured, old, new),
        captured_agent_capability_calls=_replace_path(
            result.captured_agent_capability_calls, old, new
        ),
    )


def _project_category_paths(
    project_root: Path, repository_root: Path, scope: tuple[str, ...]
) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...]]:
    """Resolve Project-owned roles, then express them in the copied Git tree."""
    from booley.fusesoc.fusesoc_registry import canonical_project_path, classified_sources

    sources = classified_sources(project_root, strict=True)
    prefix = project_root.relative_to(repository_root)
    category_files = {
        category: tuple((prefix / path).as_posix() for path in paths)
        for category, paths in (("rtl", sources.rtl_source_files), ("tb", sources.tb_files))
    }
    return category_files, tuple(
        (prefix / canonical_project_path(project_root, path)).as_posix() for path in scope
    )


def _normalize_merge_base_path(project_root: Path, raw_path: str) -> str:
    """Validate and normalize one project-relative merge-base path."""
    if not raw_path or "\x00" in raw_path:
        raise ValueError(f"merge-base path escapes Project Root: {raw_path!r}")
    win = PureWindowsPath(raw_path)
    cleaned = raw_path.replace("\\", "/")
    posix = PurePosixPath(cleaned)
    if win.drive or win.is_absolute() or posix.is_absolute() or ".." in posix.parts:
        raise ValueError(f"merge-base path escapes Project Root: {raw_path}")
    root = project_root.resolve()
    resolved = (root / cleaned).resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise ValueError(f"merge-base path escapes Project Root: {raw_path}")
    return resolved.relative_to(root).as_posix()


def _authorize_merge_base_paths(
    merge_base: MergeBaseSnapshot,
    *,
    real_root: Path,
    relative_cwd: Path,
    source_prefix: Path,
    category: str | None,
    category_files: dict[str, tuple[str, ...]] | None,
    scope: tuple[str, ...],
    excluded_roots: tuple[Path, ...],
) -> dict[str, str]:
    """Validate category, scope, and excluded-root bounds before any Git read."""
    excluded = [
        PurePosixPath(resolved.relative_to(real_root).as_posix())
        for path in excluded_roots
        if (
            resolved := (path if path.is_absolute() else real_root / path).resolve()
        ).is_relative_to(real_root)
    ]
    opposite: set[str] = set()
    own: set[str] = set()
    if category is not None:
        assert category_files is not None
        opposite = set(category_files["tb" if category == "rtl" else "rtl"])
        own = set(category_files[category]) | set(scope)
    authorized: dict[str, str] = {}
    for raw in merge_base.paths:
        project_rel = _normalize_merge_base_path(merge_base.source_root, raw)
        snapshot_rel = (relative_cwd / project_rel).as_posix()
        if category is not None:
            if snapshot_rel in opposite:
                raise ValueError(f"merge-base path is opposite-category source: {project_rel}")
            if snapshot_rel not in own:
                raise ValueError(
                    f"merge-base path is not authorized for {category} review: {project_rel}"
                )
        snapshot_posix = PurePosixPath(snapshot_rel)
        if any(snapshot_posix.is_relative_to(root) for root in excluded):
            raise ValueError(f"merge-base path falls under excluded root: {project_rel}")
        source_rel = (source_prefix / project_rel).as_posix()
        authorized[source_rel] = project_rel
    return authorized


def _merge_base_blobs(
    source_repo_root: Path, commit: str, source_paths: Sequence[str]
) -> list[tuple[str, str]]:
    """Return ``(repo_rel, blob_sha)`` for regular tracked files present at *commit*."""
    resolved = _run_git(
        ["rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}"], source_repo_root
    )
    assert isinstance(resolved, str)
    output = _run_git(
        ["--literal-pathspecs", "ls-tree", "-z", resolved.strip(), "--", *source_paths],
        source_repo_root,
        text=False,
    )
    assert isinstance(output, bytes)
    allowed = set(source_paths)
    blobs: list[tuple[str, str]] = []
    for entry in output.split(b"\0"):
        if not entry:
            continue
        header, _, raw_path = entry.partition(b"\t")
        parts = header.split(b" ")
        if len(parts) != 3:
            continue
        mode, obj_type, sha = parts
        if mode not in (b"100644", b"100755") or obj_type != b"blob":
            continue
        rel_path = raw_path.decode("utf-8", errors="surrogateescape")
        if rel_path in allowed:
            blobs.append((rel_path, sha.decode("ascii")))
    return blobs


def _exclude_snapshot_path(snapshot_root: Path, relative_dir: Path) -> None:
    """Ignore materialized merge-base copies so snapshot ``git status`` stays clean."""
    exclude = snapshot_root / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    prefix = "\n" if existing and not existing.endswith("\n") else ""
    exclude.write_text(
        f"{existing}{prefix}/{relative_dir.as_posix()}/\n", encoding="utf-8", newline="\n"
    )


def _materialize_merge_base(
    merge_base: MergeBaseSnapshot,
    *,
    snapshot_root: Path,
    real_root: Path,
    relative_cwd: Path,
    category: str | None,
    category_files: dict[str, tuple[str, ...]] | None,
    scope: tuple[str, ...],
    excluded_roots: tuple[Path, ...],
) -> None:
    """Materialize read-only merge-base copies for authorized in-scope paths."""
    if not merge_base.paths:
        return
    source_root = merge_base.source_root.resolve()
    source_repo_root = _git_root(source_root)
    authorized = _authorize_merge_base_paths(
        merge_base,
        real_root=real_root,
        relative_cwd=relative_cwd,
        source_prefix=source_root.relative_to(source_repo_root),
        category=category,
        category_files=category_files,
        scope=scope,
        excluded_roots=excluded_roots,
    )
    merge_base_root = snapshot_root / relative_cwd / MERGE_BASE_DIR_NAME
    if merge_base_root.exists() or merge_base_root.is_symlink():
        raise ValueError(
            f"merge-base destination already exists in snapshot: {MERGE_BASE_DIR_NAME}"
        )
    blobs = _merge_base_blobs(source_repo_root, merge_base.commit, sorted(authorized))
    if not blobs:
        return
    merge_base_root.mkdir()
    resolved_base = merge_base_root.resolve()
    for source_rel, blob_sha in blobs:
        project_rel = authorized[source_rel]
        dest = merge_base_root / project_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.parent.resolve().is_relative_to(resolved_base):
            raise ValueError(f"merge-base destination escapes snapshot: {project_rel}")
        if dest.exists() or dest.is_symlink():
            raise ValueError(f"merge-base file collision: {project_rel}")
        content = _run_git(["cat-file", "blob", blob_sha], source_repo_root, text=False)
        assert isinstance(content, bytes)
        dest.write_bytes(content)
        dest.chmod(0o444)
    _exclude_snapshot_path(snapshot_root, relative_cwd / MERGE_BASE_DIR_NAME)


def _prepare_snapshot_workspace(
    snapshot: WorkspaceSnapshot,
    *,
    relative_cwd: Path,
    category: str | None,
    category_files: dict[str, tuple[str, ...]] | None,
    scope: tuple[str, ...],
    excluded_roots: tuple[Path, ...],
    merge_base: MergeBaseSnapshot | None,
) -> None:
    """Populate, isolate, initialize Git, and optionally add read-only merge-base copies."""
    _populate_snapshot(snapshot.real_root, snapshot.snapshot_root)
    if category is not None:
        assert category_files is not None
        hide_opposite_sources(
            snapshot,
            category,
            category_files=category_files,
            scope=scope,
            excluded_roots=excluded_roots,
            cwd=snapshot.snapshot_root / relative_cwd,
        )
    initialize_snapshot_git(snapshot.snapshot_root)
    if merge_base is not None:
        _materialize_merge_base(
            merge_base,
            snapshot_root=snapshot.snapshot_root,
            real_root=snapshot.real_root,
            relative_cwd=relative_cwd,
            category=category,
            category_files=category_files,
            scope=scope,
            excluded_roots=excluded_roots,
        )


@contextmanager
def isolated_agent_workspace(
    params: AgentCallParams,
    access: WorkspaceAccess,
    category: str | None = None,
    *,
    scope: tuple[str, ...] = (),
    excluded_roots: tuple[Path, ...] = (),
    merge_base: MergeBaseSnapshot | None = None,
) -> Iterator[tuple[AgentCallParams, WorkspaceSnapshot | None]]:
    """Point a read-only agent call at a category-isolated disposable copy."""
    if access == "read_write":
        yield params, None
        return
    if access != "read_only":
        raise ValueError(f"unknown Specialist workspace_access {access!r}")

    real_cwd = Path(params.cwd).resolve()
    real_root = _git_root(real_cwd)
    category_files = None
    if category is not None:
        category_files, scope = _project_category_paths(real_cwd, real_root, scope)
        excluded_roots = (*owned_copy_roots(real_cwd), *excluded_roots)
    relative_cwd = real_cwd.relative_to(real_root)
    with owned_tempdir("booley-specialist-ro-") as owned:
        # The owner marker sits beside the snapshot, invisible to the agent and Git.
        snapshot_root = owned.resolve() / "workspace"
        snapshot_root.mkdir()
        snapshot = WorkspaceSnapshot(real_root, snapshot_root)
        _prepare_snapshot_workspace(
            snapshot,
            relative_cwd=relative_cwd,
            category=category,
            category_files=category_files,
            scope=scope,
            excluded_roots=excluded_roots,
            merge_base=merge_base,
        )
        old = str(real_root)
        new = str(snapshot.snapshot_root)
        isolated = replace(
            params,
            cwd=snapshot.snapshot_root / relative_cwd,
            prompt=_replace_path(params.prompt, old, new),
            system_prompt=_replace_path(params.system_prompt, old, new),
        )
        yield isolated, snapshot
