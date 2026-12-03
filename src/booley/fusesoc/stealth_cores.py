"""Stealth core root helpers and the sweep of what older Booley versions left.

Those leftovers are root copies, the isolated core registry, source mirrors and
the publication state.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import stat
import tomllib
from pathlib import Path
from typing import Any

from booley.core.booley_dir import in_checkout_booley_dir

PROJECTED_CORE_PREFIX = ".booley-projected-"
PROJECTED_CORE_GLOB = f"{PROJECTED_CORE_PREFIX}*.core"
_MARKER_PREFIX = "# Booley stealth core projection: "
_PENDING = "pending.json"


def stealth_cores_enabled(project_root: Path | str) -> bool:
    """Whether explicit Stealth roots the authored cores' filesets at the Project Root.

    Like every Stealth consumer, this requires ``[stealth] enabled = true``;
    a missing key means off.
    """
    stealth = _stealth_config(project_root)
    return stealth.get("enabled") is True


def native_cores_ignored(project_root: Path | str) -> bool:
    """Whether stealth resolution excludes repository-native ``.core`` files."""
    stealth = _stealth_config(project_root)
    return stealth.get("enabled") is True and stealth.get("ignore_native_cores") is True


def _stealth_config(project_root: Path | str) -> dict[str, Any]:
    config = in_checkout_booley_dir(Path(project_root)) / "booley.toml"
    try:
        with config.open("rb") as stream:
            stealth = tomllib.load(stream).get("stealth")
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return dict(stealth) if isinstance(stealth, dict) else {}


STATE_CORES_SUBDIR = "cores"
"""Stealth authored-cores subdirectory of the Booley Directory (ADR 0036)."""


def stealth_core_root(project_root: Path | str) -> Path:
    """Return the stealth authored-cores root, ``<Booley Directory>/cores`` (ADR 0036).

    The Booley Directory is the checkout's own (``[project].dir``, else ``.booley``).
    Purely structural -- no ``BOOLEY_DIR`` or process cache -- so discovery stays a
    deterministic function of the tree it is handed.
    """
    return in_checkout_booley_dir(Path(project_root)) / STATE_CORES_SUBDIR


def stealth_core_relative(project_root: Path | str, path: Path) -> str | None:
    """Return *path* below the stealth core root as POSIX text, or ``None``.

    ``<root>/.booley`` may be a symlink to another directory, so the same core
    is spelled ``<root>/.booley/cores/x.core`` by callers that walk the Project
    and ``<target>/cores/x.core`` by those that hold a resolved path (the Target
    catalog, the core-library plan).  Both spellings of the root are accepted;
    the lexical one is tried first, so a stealth core in the plain layout costs
    no ``resolve()`` (any other path pays one).
    *path* itself is never resolved: a ``.core`` link inside the root that
    points elsewhere stays outside it.
    """
    core_root = stealth_core_root(project_root)
    for base in (core_root, core_root.resolve()):
        try:
            return path.relative_to(base).as_posix()
        except ValueError:
            continue
    return None


def lexical_stealth_path(project_root: Path | str, path: Path) -> Path:
    """Re-spell a stealth core path as ``<stealth core root>/<rel>``.

    Paths outside the stealth core root are returned unchanged.
    """
    relative = stealth_core_relative(project_root, path)
    if relative is None:
        return path
    return stealth_core_root(project_root) / relative


_LEFTOVER_MIRROR_GLOBS = (
    ".runtime/edalize/*/*/core-mirror",
    ".runtime/edalize/sim/*/g/*/core-mirror",
    ".runtime/edalize/*/.plan-*/*/core-mirror",
    ".runtime/mutation/campaign/builds/*/core-mirror",
    "job_logs/*/.runtime/mutation/campaign/builds/*/core-mirror",
)


def leftover_paths(project_root: Path | str) -> tuple[Path, ...]:
    """List what older Booley versions left: owned root copies and the retired state directories.

    A foreign file named like a copy is not listed, nor is the publication state while its
    record still claims a temporary. No link is followed: a path below a linked directory inside the Booley Directory is not listed.
    """
    root = Path(project_root)
    booley_dir = in_checkout_booley_dir(root)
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
    _drop_cancelled_publication(in_checkout_booley_dir(root))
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
    Booley wrote.
    """
    state = _publication_state(booley_dir)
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
    # Bytes, not text: a decode error past the header must not make an owned copy foreign.
    try:
        with path.open("rb") as stream:
            stream.readline()
            return stream.readline().startswith(_MARKER_PREFIX.encode())
    except OSError:
        return False
