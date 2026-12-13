"""Category isolation for disposable source snapshots and workspace cleanup."""

from __future__ import annotations

import json
import logging
import os
import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from booley.core import booley_dir_parts
from booley.core.config_paths import main_repository_root
from booley.flows.endpoint_diff import read_source_dirs_from_toml

if TYPE_CHECKING:
    from booley.core.booley_dir import BooleyPaths

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Legacy fallback when no ``.core`` is authored. Category membership otherwise
# comes only from the ``.core`` filesets; no project directory is special-cased.
CATEGORY_DIRS_DEFAULT: dict[str, tuple[str, ...]] = {"rtl": ("rtl/",), "tb": ("tb/",)}

# ---------------------------------------------------------------------------
# Category directory resolution
# ---------------------------------------------------------------------------


def get_category_dirs(work_dir: Path) -> dict[str, tuple[str, ...]]:
    """Resolve category source prefixes in *work_dir* from its ``.core`` filesets.

    Falls back to the main Project Root (for git worktrees where .booley/ is
    gitignored), then to hardcoded defaults. Directory prefixes end in ``/``;
    root-level flat-repository files are exact paths so snapshot isolation can
    remove the file itself.
    """
    parsed = read_source_dirs_from_toml(work_dir)
    if parsed is None:
        main_root = main_repository_root(work_dir)
        if main_root is not None:
            parsed = read_source_dirs_from_toml(main_root)
            if parsed is not None:
                logger.debug(
                    "Resolved category dirs from main Project Root %s "
                    "(worktree %s lacks .booley/)",
                    main_root,
                    work_dir,
                )
    if parsed is None:
        return CATEGORY_DIRS_DEFAULT

    from booley.runtime.shared_infra import source_dir_prefixes

    rtl_dirs, tb_dirs = parsed
    return {
        "rtl": tuple(sorted(p for p in source_dir_prefixes(rtl_dirs, work_dir) if "\\" not in p)),
        "tb": tuple(sorted(p for p in source_dir_prefixes(tb_dirs, work_dir) if "\\" not in p)),
    }


@dataclass(frozen=True)
class WorkspaceSnapshot:
    """A disposable workspace plus the real path it represents."""

    real_root: Path
    snapshot_root: Path


def _validate_snapshot_path(root: Path, path: Path) -> None:
    """Reject removal outside the copy, including through symlink ancestors."""
    if path == root or ".." in path.parts or not path.is_relative_to(root):
        raise ValueError(f"source path is outside the disposable snapshot: {path}")
    if not path.parent.resolve().is_relative_to(root):
        raise ValueError(f"source parent escapes the disposable snapshot: {path}")


# Undeclared HDL-named files (stray copies, backups) stay hidden from both
# Reviewers: they may be RTL or TB sources no fileset admits. Every other
# undeclared file is readable context.
_HDL_SUFFIXES = frozenset({".v", ".vh", ".sv", ".svh"})


def _hdl_like(path: Path) -> bool:
    return bool({suffix.lower() for suffix in path.suffixes} & _HDL_SUFFIXES) or (
        path.name.lower().rstrip("~").endswith(tuple(_HDL_SUFFIXES))
    )


def _configured_outputs(value: object, table: tuple[str, ...] = ()) -> list[Path]:
    """Collect configured output directories; ``table`` is the key path to ``value``."""
    if not isinstance(value, dict):
        return []
    return [
        path
        for key, item in value.items()
        # ``[flows.sim].output_dir`` is retired: nothing reads it, so it hides nothing.
        if (*table, key) != ("flows", "sim", "output_dir")
        for path in (
            [Path(item)]
            if key in {"output_dir", "report_dir"} and isinstance(item, str)
            else _configured_outputs(item, (*table, key))
        )
    ]


# Rows outside ``build/`` and the two runtime containers that hold only disposable copies.
_DISPOSABLE_COPY_ENTRIES = (
    booley_dir_parts.SELFTEST,
    booley_dir_parts.WORKTREES,
    booley_dir_parts.T3_WORKTREES,
    booley_dir_parts.LOGS,
    booley_dir_parts.JOB_LOGS,
)


def _booley_copy_roots(paths: BooleyPaths) -> list[Path]:
    """Known disposable copies in one authoritative or checkout Booley Directory.

    ``build/`` and both runtime containers stay whole, so a temporary written beside
    a row in them (such as Doctor's atomic-write stamp temporary) stays excluded too.
    Each old Build path an earlier layout left (ADR 0111) stays disposable as well.
    """
    from booley.core.booley_layout import BOOLEY_DIR_NAME

    directory = paths.checkout_dir
    roots = [
        paths.path(booley_dir_parts.BUILD),
        # ``common/.runtime/`` holds Common state.
        booley_dir_parts.EXECUTIONS.under(directory).parent,
        # ``runtime/`` has no row of its own; Doctor's state sits directly in it.
        booley_dir_parts.DOCTOR_STATE.under(directory).parent,
        *(entry.under(directory) for entry in _DISPOSABLE_COPY_ENTRIES),
    ]
    for old, entry in booley_dir_parts.MOVED_BOOLEY_DIR_PATHS.items():
        if (
            entry.booley_class is booley_dir_parts.BooleyDirClass.VERSIONED
            and entry not in _DISPOSABLE_COPY_ENTRIES
        ):
            continue
        leftover = booley_dir_parts.BooleyDirPath(old, entry.booley_class).under(directory)
        if not any(leftover.is_relative_to(root) for root in roots):
            roots.append(leftover)
    if directory.name == BOOLEY_DIR_NAME and directory.is_dir():
        for child in directory.iterdir():
            if not child.is_symlink() and child.is_dir() and (child / ".git").exists():
                roots.append(child)
    return roots


def owned_copy_roots(real_root: Path) -> tuple[Path, ...]:
    """Read artifact authorities without creating runtime state in the live tree."""
    from booley.core.booley_dir import BooleyPaths
    from booley.core.config_paths import resolve_toml

    roots = [
        Path(value)
        for key in ("BOOLEY_RUNTIME_DIR", "BOOLEY_LOGS_DIR")
        if (value := os.environ.get(key))
    ]
    booley_paths: dict[Path, BooleyPaths] = {}
    for resolve_paths in (BooleyPaths.from_ambient, BooleyPaths.for_checkout):
        try:
            paths = resolve_paths(real_root)
        except FileNotFoundError:
            continue
        booley_paths.setdefault(paths.checkout_dir, paths)
    for paths in booley_paths.values():
        roots.extend(_booley_copy_roots(paths))
    for config in (resolve_toml(path) for path in (*booley_paths, real_root)):
        if config.is_file():
            roots.extend(_configured_outputs(tomllib.loads(config.read_text(encoding="utf-8"))))
    return tuple(path if path.is_absolute() else real_root / path for path in roots)


def _campaign_roots(root: Path) -> list[Path]:
    roots: list[Path] = []
    for manifest in root.rglob("manifest.json"):
        if manifest.is_symlink() or not manifest.is_file():
            continue
        try:
            value = json.loads(manifest.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if (
            isinstance(value, dict)
            and value.get("schema_version") == 2
            and isinstance(value.get("artifacts"), dict)
            and value["artifacts"].get("specs") == "mutation-specs.md"
            and "scope_hashes" in value
            and "mutants" in value
        ):
            roots.append(manifest.parent)
    return roots


def _snapshot_removals(
    snapshot: WorkspaceSnapshot, own: set[str], opposite: set[str], excluded: list[Path]
) -> set[Path]:
    root = snapshot.snapshot_root
    identities = {
        (stat.st_dev, stat.st_ino)
        for name in opposite
        if (source := snapshot.real_root / name).is_file()
        for stat in [source.stat()]
    }
    paths = {root / name for name in opposite}
    paths.update(excluded)
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if ".git" in path.relative_to(root).parts:
            continue
        live = snapshot.real_root / relative
        alias = False
        if live.is_file():
            stat = live.stat()
            alias = (stat.st_dev, stat.st_ino) in identities
        if alias and relative in own:
            raise ValueError(f"source alias conflicts with opposite role: {relative}")
        if alias:
            paths.add(path)
        elif path.is_symlink():
            # Directory aliases can reveal an opposite file even when their name
            # has no source suffix. Remove the alias without following it.
            paths.add(path)
        elif (
            path.is_file() and relative not in own and relative not in opposite and _hdl_like(path)
        ):
            paths.add(path)
    return paths


def _remove_snapshot_paths(root: Path, paths: set[Path], category: str) -> list[str]:
    hidden: list[str] = []
    for path in sorted(paths, key=lambda p: (-len(p.parts), str(p))):
        if path.is_symlink() or path.is_file():
            path.unlink()
            hidden.append(path.relative_to(root).as_posix())
        elif path.is_dir():
            hidden.extend(
                child.relative_to(root).as_posix()
                for child in path.rglob("*")
                if child.is_file() or child.is_symlink()
            )
            shutil.rmtree(path)
    for name in hidden:
        logger.info("Isolation: removed %s from %s snapshot", name, category)
    return hidden


def _category_membership(
    root: Path, category: str, category_files: dict[str, tuple[str, ...]], scope: tuple[str, ...]
) -> tuple[set[str], set[str]]:
    """Validate exact declarations and grant only explicit unregistered files."""
    if category not in ("rtl", "tb"):
        raise ValueError(f"unknown isolation category {category!r}")
    opposite = set(category_files["tb" if category == "rtl" else "rtl"])
    own = set(category_files[category])
    for path in (*own, *opposite, *scope):
        _validate_snapshot_path(root, root / path)
        if (root / path).is_dir():
            raise ValueError(f"declared source is a directory: {path}")
    for name in scope:
        if name in opposite:
            raise ValueError(f"explicit scope is opposite-category source: {name}")
        own.add(name)  # unregistered explicit scope is a narrow own-category grant
    return own, opposite


def hide_opposite_sources(
    snapshot: WorkspaceSnapshot,
    category: str,
    *,
    category_files: dict[str, tuple[str, ...]],
    cwd: Path | None = None,
    scope: tuple[str, ...] = (),
    excluded_roots: tuple[Path, ...] = (),
) -> list[str]:
    """Sanitize exact sources and owned copies before recording snapshot history."""
    root = snapshot.snapshot_root.resolve()
    real = snapshot.real_root.resolve()
    if root.is_relative_to(real) or real.is_relative_to(root):
        raise ValueError("disposable snapshot must be separate from the live worktree")
    own, opposite = _category_membership(root, category, category_files, scope)
    excluded = []
    for path in excluded_roots:
        resolved = (path if path.is_absolute() else real / path).resolve()
        if resolved.is_relative_to(real):
            excluded.append(root / resolved.relative_to(real))
    excluded.extend(_campaign_roots(root))
    paths = _snapshot_removals(snapshot, own, opposite, excluded)
    protected = [cwd or root, root / ".git", *(root / name for name in scope)]
    for path in paths:
        _validate_snapshot_path(root, path)
        if any(keep.is_relative_to(path) for keep in protected):
            raise ValueError(
                f"source removal conflicts with own-category scope or agent cwd: {path.relative_to(root)}"
            )
    for name in scope:
        if not (root / name).is_file():
            raise ValueError(f"review scope unavailable in snapshot: {name}")
    hidden = _remove_snapshot_paths(root, paths, category)
    present = [name for name in opposite if (root / name).exists()]
    if present:
        raise ValueError(f"opposite sources remain in snapshot: {present}")
    logger.info(
        "Isolation %s: opposite=%d absent=%d removed=%d",
        category,
        len(opposite),
        len(opposite - set(hidden)),
        len(hidden),
    )
    return hidden


# ---------------------------------------------------------------------------
# Shadow package removal
# ---------------------------------------------------------------------------


def remove_shadow_package(work_dir: Path) -> None:
    """Remove agent-created booley/ directory that shadows the installed package.

    Agents running inside Docker at /work may create /work/booley/ (e.g. via
    file writes or package installs).  This persists on the host worktree and
    causes Python's import machinery to resolve ``import booley`` to the
    partial copy instead of the installed package -- breaking style-guide
    lookups and anything else that uses ``importlib.resources.files("booley")``.
    """
    shadow = Path(work_dir) / "booley"
    if not shadow.is_dir():
        return
    if (shadow / "data" / "refs").is_dir():
        return
    try:
        shutil.rmtree(shadow)
        logger.info("Removed shadow booley/ package from %s", work_dir)
    except OSError as exc:
        logger.warning("Failed to remove shadow booley/ from %s: %s", work_dir, exc)
