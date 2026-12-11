"""Find the top-level simulation outputs no run uses when attempts run in Run Views (#6429)."""

from __future__ import annotations

import fnmatch
import glob
import posixpath
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from booley.core.sandbox_layout import WORK_DIR
from booley.flows.sim.config import own_run_cwd, resolve_trace_files
from booley.flows.sim.runtime_inputs import (
    RuntimeInputError,
    preview_runtime_inputs,
    safe_runtime_relative,
)

from .artifacts import COMPATIBILITY_ARTIFACTS, TRACE_FILE_PATTERNS

if TYPE_CHECKING:
    from booley.targets.domain import TargetInput


def _copyto_output_names(target_inputs: Iterable[Iterable[TargetInput]]) -> list[str]:
    """Return the ``copyto`` destinations the runs of the sim Targets write."""
    names: list[str] = []
    for declarations in target_inputs:
        for copyto in preview_runtime_inputs(declarations):
            try:
                names.append(safe_runtime_relative(copyto).as_posix())
            except RuntimeInputError:
                continue  # The run rejects the destination, so it writes nothing.
    return names


def _is_fixed_location(value: str) -> bool:
    """True when *value* names a place an own run directory does not move."""
    path = Path(value)
    return bool(path.anchor) or ".." in path.parts


def _fixed_location_glob(root: Path, pattern: str) -> str:
    """Spell the fixed POSIX *pattern* as an absolute glob seen from the checkout at *root*.

    The Sandbox mounts the Project Root at ``WORK_DIR``, and ``..`` can lead back into it.
    """
    path = PurePosixPath(pattern)
    if path.is_relative_to(WORK_DIR):
        path = path.relative_to(WORK_DIR)
    return (Path(glob.escape(str(root))) / str(path)).as_posix()


def _segments_match(pattern: tuple[str, ...], parts: tuple[str, ...]) -> bool:
    """Match glob *pattern* segments to path *parts* like ``Path.glob``.

    ``*``/``?``/``[..]`` stay within one segment; ``**`` spans zero or more.
    """
    if not pattern:
        return not parts
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        return any(_segments_match(rest, parts[skip:]) for skip in range(len(parts) + 1))
    return bool(parts) and fnmatch.fnmatchcase(parts[0], head) and _segments_match(rest, parts[1:])


def _covers(pattern: str, path: str) -> bool:
    """True when the ``Path.glob`` *pattern* matches the POSIX *path*."""
    pattern_parts = PurePosixPath(posixpath.normpath(pattern)).parts
    return _segments_match(pattern_parts, PurePosixPath(posixpath.normpath(path)).parts)


def _project_spellings(root: Path, path: Path) -> list[str]:
    """Spell *path* as given and, when it resolves inside *root*, as resolved there.

    Every link of a symlink chain shares the resolved spelling of its end.
    """
    resolved_root = root.resolve()
    resolved = (root / path).resolve()
    if resolved.is_relative_to(resolved_root):
        return [path.as_posix(), resolved.relative_to(resolved_root).as_posix()]
    return [path.as_posix()]


def _stale_output_patterns(
    declared: list[str], sim_target_inputs: Iterable[Iterable[TargetInput]]
) -> list[str]:
    """Return the globs, relative to the Project Root, of top-level simulation outputs."""
    from booley.flows.sim.record.own_run_directory import declared_trace_pattern

    stale = [*TRACE_FILE_PATTERNS, *(name for _kind, name in COMPATIBILITY_ARTIFACTS)]
    stale += [str(p) for p in map(declared_trace_pattern, declared) if p is not None]
    # A destination is literal; a path with a directory matches no top-level name.
    stale += [glob.escape(name) for name in _copyto_output_names(sim_target_inputs)]
    return stale


def _live_path_globs(
    root: Path, declared: list[str], declared_inputs: Iterable[TargetInput]
) -> list[str]:
    """Return, as absolute globs, the fixed ``trace_files`` entries and every declared input.

    A fixed entry is absolute or contains ``..``.
    """
    fixed = [Path(entry).as_posix() for entry in declared if _is_fixed_location(entry)]
    fixed += [
        glob.escape(spelling)
        for item in declared_inputs
        for spelling in _project_spellings(root, Path(item.path))
    ]
    return [_fixed_location_glob(root, pattern) for pattern in fixed]


def stale_top_level_outputs(
    root: Path,
    sim_target_inputs: Iterable[Iterable[TargetInput]],
    declared_inputs: Iterable[TargetInput],
) -> frozenset[str]:
    """Return the untracked top-level files of *root* that are stale simulation outputs.

    *sim_target_inputs* holds the inputs of each sim Target, whose ``copyto`` destinations
    are outputs; *declared_inputs* holds the inputs of every Target. A declared input, a
    link that leads to one, and a fixed ``trace_files`` entry are never named. Empty, with
    neither iterable read, unless runs use Run Views; *declared_inputs* is read only when
    an untracked candidate exists.

    Raises:
        RuntimeError: Git cannot list the untracked files, or an iterable cannot be read.
    """
    # Imported here: ``booley.flows.sim.record`` imports this package.
    from booley.flows.sim.record.own_run_directory import probe_run_view_symlinks, untracked_files

    if own_run_cwd(root) is None or probe_run_view_symlinks(root) is not None:
        return frozenset()
    declared = resolve_trace_files(root)
    stale = _stale_output_patterns(declared, sim_target_inputs)
    candidates = untracked_files(
        root,
        [
            entry.name
            for entry in root.iterdir()
            if not entry.is_dir() and any(_covers(pattern, entry.name) for pattern in stale)
        ],
    )
    if not candidates:
        return candidates
    live = _live_path_globs(root, declared, declared_inputs)
    return frozenset(
        name
        for name in candidates
        if not any(
            _covers(pattern, (root / spelling).as_posix())
            for spelling in _project_spellings(root, Path(name))
            for pattern in live
        )
    )
