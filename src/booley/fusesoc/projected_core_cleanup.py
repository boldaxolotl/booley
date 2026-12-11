"""Standalone listing and sweeping of projected-core leftovers from older Booley versions.

Those leftovers are owned root copies, the isolated core registry, source mirrors,
and interrupted-publication state.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import stat
from pathlib import Path
from typing import Any

from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.core.boundary import as_dict

PROJECTED_CORE_PREFIX = ".booley-projected-"
PROJECTED_CORE_GLOB = f"{PROJECTED_CORE_PREFIX}*.core"
_MARKER_PREFIX = "# Booley stealth core projection: "
_PENDING = "pending.json"
# Retired state older Booley versions left at fixed spots. Deliberately
# unclassified (#5626), so these do not move with ADR 0111's folders.
_RETIRED_ISOLATED_CORES = "tmp/fusesoc-isolated-cores"
_RETIRED_PUBLICATION_STATE = "tmp/core-projection-publication"

_LEFTOVER_MIRROR_GLOBS = (
    (booley_dir_parts.EDALIZE_BUILDS, "*/*/core-mirror"),
    (booley_dir_parts.EDALIZE_BUILDS, "sim/*/g/*/core-mirror"),
    (booley_dir_parts.EDALIZE_BUILDS, "*/.plan-*/*/core-mirror"),
    (booley_dir_parts.MUTATION_RUNTIME, "campaign/builds/*/core-mirror"),
    (booley_dir_parts.JOB_LOGS, "*/.runtime/mutation/campaign/builds/*/core-mirror"),
)


def leftover_paths(project_root: Path | str) -> tuple[Path, ...]:
    """List what older Booley versions left: owned root copies and retired state directories.

    A foreign file named like a copy is not listed, nor is the publication state while its
    record still claims a temporary. No link is followed: a path below a linked directory
    inside the Booley Directory is not listed.
    """
    root = Path(project_root)
    booley_dir = root / BOOLEY_DIR_NAME
    found = [path for path in root.glob(PROJECTED_CORE_GLOB) if _is_owned_projection(path)]
    candidates = [booley_dir / _RETIRED_ISOLATED_CORES, _publication_state(booley_dir)]
    for entry, pattern in _LEFTOVER_MIRROR_GLOBS:
        candidates.extend(entry.under(booley_dir).glob(pattern))
    state = _publication_state(booley_dir)
    found.extend(
        path
        for path in candidates
        if _unlinked_below(path, booley_dir)
        and not (path == state and _has_entry(path / _PENDING))
    )
    return tuple(sorted(found))


def _has_entry(path: Path) -> bool:
    """Whether *path* exists as any directory entry, including a dangling link."""
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _is_link(path: Path) -> bool:
    """Whether *path* is a symlink or Windows NTFS junction (Python 3.11+ safe)."""
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        return True
    try:
        tag = getattr(path.lstat(), "st_reparse_tag", None)
    except OSError:
        return False
    return tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _unlinked_below(path: Path, booley_dir: Path) -> bool:
    """Whether *path* is a directory and neither it, *booley_dir*, nor any link between is a link."""
    if not path.is_dir():
        return False
    for part in (path, *path.parents):
        if _is_link(part):
            return False
        if part == booley_dir:
            break
    return True


def sweep_leftovers(project_root: Path | str) -> tuple[Path, ...]:
    """Delete a killed publication's recorded temporary, then :func:`leftover_paths`.

    Return the listed paths that went. The publication state stays while its record
    still claims a temporary.
    Raises OSError; callers treat a failure as best effort.
    """
    root = Path(project_root)
    _drop_cancelled_publication(root)
    removed: list[Path] = []
    for path in leftover_paths(root):
        if path.is_dir():
            with contextlib.suppress(FileNotFoundError):  # a concurrent run removed it first
                shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)  # a concurrent run may delete it first
        removed.append(path)
    return tuple(removed)


def _publication_state(booley_dir: Path) -> Path:
    return booley_dir / _RETIRED_PUBLICATION_STATE


def _drop_cancelled_publication(root: Path) -> None:
    """Remove the temporary a killed older publication left in the Project Root.

    Only the file the publication recorded is removed, while it is still what
    Booley wrote. Symlinked publication state or records are never traversed.
    """
    booley_dir = root / BOOLEY_DIR_NAME
    state = _publication_state(booley_dir)
    if not _unlinked_below(state, booley_dir):
        return
    pending = state / _PENDING
    if pending.is_symlink():
        return
    if pending.exists():
        _remove_recorded_temporary(root, state)


def _remove_recorded_temporary(root: Path, state: Path) -> None:
    """Delete the recorded temporary when it is still Booley's, then drop the record.

    The record stays when the file exists but cannot be read or deleted now, so a later
    sweep retries.
    """
    try:
        record = as_dict(json.loads((state / _PENDING).read_text(encoding="utf-8")))
        if record is not None:
            temporary = _recorded_leftover_path(root, record)
            if temporary is not None:
                temporary.unlink()
    except FileNotFoundError:
        pass  # the temporary is already gone
    except OSError:
        return  # a transient obstruction: keep the claim for the next sweep
    except (ValueError, KeyError, TypeError):
        pass  # an unreadable or foreign record names nothing Booley may delete
    (state / _PENDING).unlink(missing_ok=True)


def _recorded_leftover_path(root: Path, record: dict[str, Any]) -> Path | None:
    """Return the recorded temporary path when it is still Booley's file in *root*.

    A completely written temporary must be the recorded object with the exact content.
    A record made before the write finished cannot name the object, so a file holding
    only leading bytes of the content (a kill inside the write) counts.
    """
    raw_temporary = record["temporary"]
    raw_content = record["content"]
    if not isinstance(raw_temporary, str) or not isinstance(raw_content, str):
        return None
    temporary = Path(raw_temporary)
    if (
        not temporary.is_absolute()
        or ".." in temporary.parts
        or not temporary.name.startswith(f".{PROJECTED_CORE_PREFIX}")
    ):
        return None
    resolved_root = root.resolve()
    if (
        temporary.parent not in {root, resolved_root}
        or temporary.parent.resolve() != resolved_root
    ):
        return None
    content = raw_content.encode("utf-8")
    found = temporary.lstat()
    if not (stat.S_ISREG(found.st_mode) and found.st_size <= len(content)):
        return None
    held = temporary.read_bytes()
    created = record["created"]
    if created is None:
        return temporary if content.startswith(held) else None
    return temporary if [found.st_dev, found.st_ino] == created and held == content else None


def _is_owned_projection(path: Path) -> bool:
    # Check lstat() before open() so symlinks, FIFOs, and directories are never opened;
    # read bytes so a decode error past the header does not make an owned copy foreign.
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        with path.open("rb") as stream:
            stream.readline()
            return stream.readline().startswith(_MARKER_PREFIX.encode())
    except OSError:
        return False
