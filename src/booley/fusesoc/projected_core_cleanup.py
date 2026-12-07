"""Standalone listing and sweeping of projected-core leftovers from older Booley versions.

Those leftovers are owned root copies, the isolated core registry, source mirrors,
and interrupted-publication state. This module has no dependency on Stealth core
resolution.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import stat
from pathlib import Path
from typing import Any

from booley.core.booley_dir import BOOLEY_DIR_NAME

PROJECTED_CORE_PREFIX = ".booley-projected-"
PROJECTED_CORE_GLOB = f"{PROJECTED_CORE_PREFIX}*.core"
_MARKER_PREFIX = "# Booley stealth core projection: "
_PENDING = "pending.json"

_LEFTOVER_MIRROR_GLOBS = (
    ".runtime/edalize/*/*/core-mirror",
    ".runtime/edalize/sim/*/g/*/core-mirror",
    ".runtime/edalize/*/.plan-*/*/core-mirror",
    ".runtime/mutation/campaign/builds/*/core-mirror",
    "job_logs/*/.runtime/mutation/campaign/builds/*/core-mirror",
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
    candidates = [booley_dir / "tmp" / "fusesoc-isolated-cores", _publication_state(booley_dir)]
    for pattern in _LEFTOVER_MIRROR_GLOBS:
        candidates.extend(booley_dir.glob(pattern))
    state = _publication_state(booley_dir)
    found.extend(
        path
        for path in candidates
        if _unlinked_below(path, booley_dir) and not (path == state and (path / _PENDING).exists())
    )
    return tuple(sorted(found))


def _unlinked_below(path: Path, booley_dir: Path) -> bool:
    """Whether *path* is a directory and no link lies between it and *booley_dir*."""
    if not path.is_dir():
        return False
    for part in (path, *path.parents):
        if part == booley_dir:
            break
        if part.is_symlink() or getattr(part, "is_junction", lambda: False)():
            return False
    return True


def sweep_leftovers(project_root: Path | str) -> tuple[Path, ...]:
    """Delete a killed publication's recorded temporary, then :func:`leftover_paths`.

    Return the listed paths that went. The publication state stays while its record
    still claims a temporary.
    Raises OSError; callers treat a failure as best effort.
    """
    root = Path(project_root)
    _drop_cancelled_publication(root / BOOLEY_DIR_NAME)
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
    return booley_dir / "tmp" / "core-projection-publication"


def _drop_cancelled_publication(booley_dir: Path) -> None:
    """Remove the temporary a killed older publication left in the Project Root.

    Only the file the publication recorded is removed, while it is still what
    Booley wrote. A symlinked publication-state directory is never traversed.
    """
    state = _publication_state(booley_dir)
    if not _unlinked_below(state, booley_dir):
        return
    if (state / _PENDING).exists():
        _remove_recorded_temporary(state)


def _remove_recorded_temporary(state: Path) -> None:
    """Delete the recorded temporary when it is still Booley's, then drop the record.

    The record stays when the file exists but cannot be read or deleted now, so a later
    sweep retries.
    """
    try:
        record: dict[str, Any] = json.loads((state / _PENDING).read_text(encoding="utf-8"))
        if _is_recorded_leftover(record):
            Path(record["temporary"]).unlink()
    except FileNotFoundError:
        pass  # the temporary is already gone
    except OSError:
        return  # a transient obstruction: keep the claim for the next sweep
    except (ValueError, KeyError, TypeError):
        pass  # an unreadable or foreign record names nothing Booley may delete
    (state / _PENDING).unlink(missing_ok=True)


def _is_recorded_leftover(record: dict[str, Any]) -> bool:
    """Whether the recorded temporary is the file Booley created, with only its own bytes.

    A completely written temporary must be the recorded object with the exact content.
    A record made before the write finished cannot name the object, so a file holding
    only leading bytes of the content (a kill inside the write) counts.
    """
    temporary = Path(record["temporary"])
    content = record["content"].encode("utf-8")
    found = temporary.lstat()
    if not (
        temporary.is_absolute()
        and temporary.name.startswith(f".{PROJECTED_CORE_PREFIX}")
        and stat.S_ISREG(found.st_mode)
        and found.st_size <= len(content)
    ):
        return False
    held = temporary.read_bytes()
    created = record["created"]
    if created is None:
        return content.startswith(held)
    return [found.st_dev, found.st_ino] == created and held == content


def _is_owned_projection(path: Path) -> bool:
    # Never follow a user symlink; read bytes so a decode error past the header
    # does not make an owned copy foreign.
    if path.is_symlink():
        return False
    try:
        with path.open("rb") as stream:
            stream.readline()
            return stream.readline().startswith(_MARKER_PREFIX.encode())
    except OSError:
        return False
