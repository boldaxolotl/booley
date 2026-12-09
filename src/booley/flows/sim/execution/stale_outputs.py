"""Find the top-level simulation outputs no run uses when attempts run in Run Views (#6429)."""

from __future__ import annotations

import glob
from collections.abc import Callable, Iterable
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


def _stale_output_patterns(
    root: Path, target_inputs: Iterable[Iterable[TargetInput]], dumps: list[str]
) -> tuple[list[str], list[str]]:
    """Return the globs of top-level simulation outputs, and the fixed ones runs still use.

    The first list is relative to the Project Root; the second holds, as absolute globs, the
    ``trace_files`` entries and C++ dump names that are absolute or contain ``..``.
    """
    from booley.flows.sim.record.own_run_directory import declared_trace_pattern

    declared = resolve_trace_files(root)
    stale = [*TRACE_FILE_PATTERNS, *(name for _kind, name in COMPATIBILITY_ARTIFACTS)]
    stale += [str(p) for p in map(declared_trace_pattern, declared) if p is not None]
    literals = _copyto_output_names(target_inputs)
    literals += [dump for dump in dumps if not Path(dump).is_absolute()]
    # A destination or dump name is literal; a path with a directory matches no top-level name.
    stale += [glob.escape(name) for name in literals]
    fixed = [Path(entry).as_posix() for entry in declared if _is_fixed_location(entry)]
    fixed += [glob.escape(Path(dump).as_posix()) for dump in dumps if _is_fixed_location(dump)]
    return stale, [_fixed_location_glob(root, pattern) for pattern in fixed]


def stale_top_level_outputs(
    root: Path,
    target_inputs: Iterable[Iterable[TargetInput]],
    main_dumps: Iterable[str],
    covers: Callable[[str, str], bool],
) -> frozenset[str]:
    """Return the untracked top-level files of *root* that are stale simulation outputs.

    *target_inputs* holds the inputs of each sim Target, *main_dumps* the dump names the C++
    mains open, and *covers* tells whether a glob matches a POSIX path. Empty, with neither
    iterable read, unless runs use their own run directory.

    Raises:
        RuntimeError: Git cannot list the untracked files.
    """
    # Imported here: ``booley.flows.sim.record`` imports this package.
    from booley.flows.sim.record.own_run_directory import probe_run_view_symlinks, untracked_files

    if own_run_cwd(root) is None or probe_run_view_symlinks(root) is not None:
        return frozenset()
    stale, live = _stale_output_patterns(root, target_inputs, list(main_dumps))
    names = [
        entry.name
        for entry in root.iterdir()
        if not entry.is_dir()
        and any(covers(pattern, entry.name) for pattern in stale)
        and not any(covers(pattern, entry.as_posix()) for pattern in live)
    ]
    return untracked_files(root, names)
