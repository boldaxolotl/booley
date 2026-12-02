"""Stealth-only projection of authored FuseSoC cores into the Project Root.

The authoritative cores stay versioned under ``.booley/cores/``.  A
small generated copy at the RTL repository root gives FuseSoC the repository
itself as the core root, so filesets can name pristine upstream sources
directly instead of reaching them through a farm of resolution symlinks.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import shutil
import stat
import tempfile
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import quote

from booley.core.booley_dir import in_checkout_booley_dir
from booley.core.file_lock import (
    LockTimeoutError,
    release_file_lock,
    try_file_lock,
    wait_for_file_lock,
)

PROJECTED_CORE_PREFIX = ".booley-projected-"
PROJECTED_CORE_GLOB = f"{PROJECTED_CORE_PREFIX}*.core"
_MARKER_PREFIX = "# Booley stealth core projection: "
_PUBLICATION_LOCK_TIMEOUT_S = 30.0
_PENDING = "pending.json"


class CoreProjectionError(RuntimeError):
    """A projected core could not be created without risking user data."""


def projection_enabled(project_root: Path | str) -> bool:
    """Whether explicit stealth mode enables root-level core projections.

    Like every Stealth consumer, a filesystem projection requires
    ``[stealth] enabled = true``; a missing key means off.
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


def authoritative_cores(project_root: Path | str) -> tuple[Path, ...]:
    """Return projection-eligible cores under the stealth core root."""
    core_root = stealth_core_root(project_root)
    if not core_root.is_dir() or (core_root / "FUSESOC_IGNORE").is_file():
        return ()
    cores = (path for path in core_root.rglob("*.core") if not _under_ignore(path, core_root))
    return tuple(sorted(cores))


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


def _require_stealth_relative(project_root: Path | str, core_file: Path) -> str:
    """Return the stealth-root-relative path of *core_file* or refuse it."""
    relative = stealth_core_relative(project_root, core_file)
    if relative is None:
        raise CoreProjectionError(f"core is outside the stealth core root: {core_file}")
    return relative


def projected_core_path(project_root: Path | str, core_file: Path) -> Path:
    """Return the deterministic root-level projection path for *core_file*."""
    root = Path(project_root)
    relative = _require_stealth_relative(root, core_file)
    encoded = quote(relative, safe="")
    return root / f"{PROJECTED_CORE_PREFIX}{encoded}"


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
            return True
        if part.is_symlink() or getattr(part, "is_junction", lambda: False)():
            return False
    return True


def sweep_leftovers(project_root: Path | str) -> tuple[Path, ...]:
    """Delete :func:`leftover_paths` after the cancelled-publication sweep; return what went.

    The publication state stays while its record still claims a temporary.
    Raises OSError; callers treat a failure as best effort.
    """
    root = Path(project_root)
    sweep_cancelled_publication(in_checkout_booley_dir(root))
    removed: list[Path] = []
    for path in leftover_paths(root):
        if path.is_dir():
            with contextlib.suppress(FileNotFoundError):  # a concurrent run removed it first
                shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)  # a concurrent run may delete it first
        removed.append(path)
    return tuple(removed)


def _expected_projections(root: Path) -> dict[Path, str]:
    return {
        projected_core_path(root, core): _render_projection(root, core)
        for core in authoritative_cores(root)
    }


def _render_projection(root: Path, core_file: Path) -> str:
    try:
        content = core_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:  # bad UTF-8 is a ValueError, not an OSError
        raise CoreProjectionError(f"could not read authoritative core {core_file}: {exc}") from exc
    lines = content.splitlines(keepends=True)
    if not lines or lines[0].strip() != "CAPI=2:":
        raise CoreProjectionError(f"authoritative core lacks leading CAPI=2: marker: {core_file}")
    source = core_file.relative_to(root).as_posix()
    newline = "\r\n" if lines[0].endswith("\r\n") else "\n"
    first_line = lines[0] if lines[0].endswith(("\n", "\r")) else lines[0] + newline
    return "".join((first_line, f"{_MARKER_PREFIX}{source}{newline}", *lines[1:]))


def _publication_state(booley_dir: Path) -> Path:
    return booley_dir / "tmp" / "core-projection-publication"


def sweep_cancelled_publication(booley_dir: Path) -> None:
    """Remove the temporary a killed projection publication left in the Project Root.

    Nothing is removed while a publication holds the state lock, and only the file
    the publication recorded is removed, while it is still what Booley wrote.
    """
    state = _publication_state(booley_dir)
    if not (state / _PENDING).exists():
        return
    with (state / "lock").open("a+", encoding="utf-8") as handle, try_file_lock(handle) as held:
        if held:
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


def _write_record(state: Path, temporary: Path, content: str, created: list[int] | None) -> None:
    staged = state / f"{_PENDING}.new"
    document = {"temporary": str(temporary), "content": content, "created": created}
    staged.write_text(json.dumps(document), encoding="utf-8", newline="\n")
    os.replace(staged, state / _PENDING)  # noqa: PTH105 - not the publication's Path.replace


def _publish_recorded(destination: Path, content: str, state: Path) -> None:
    """Replace *destination* with *content*, recording the temporary so a kill leaves a claim."""
    state.mkdir(parents=True, exist_ok=True)
    with (state / "lock").open("a+", encoding="utf-8") as handle:
        try:
            wait_for_file_lock(handle, timeout_s=_PUBLICATION_LOCK_TIMEOUT_S)
        except LockTimeoutError as exc:
            raise CoreProjectionError(
                f"another core projection publication holds {state / 'lock'}"
            ) from exc
        try:
            _remove_recorded_temporary(state)
            if (state / _PENDING).exists():
                raise CoreProjectionError(
                    f"a cancelled projection publication left a temporary that cannot be removed: {state / _PENDING}"
                )
            _replace_recorded(destination, content, state)
        finally:
            release_file_lock(handle)


def _replace_recorded(destination: Path, content: str, state: Path) -> None:
    temporary = destination.absolute().with_name(f".{destination.name}.{secrets.token_hex(8)}")
    _write_record(state, temporary, content, None)
    created = False
    try:
        with temporary.open("x", encoding="utf-8", newline="") as stream:
            created = True
            stream.write(content)
            stream.flush()
            identity = os.fstat(stream.fileno())
        _write_record(state, temporary, content, [identity.st_dev, identity.st_ino])
        temporary.chmod(0o644)
        temporary.replace(destination)
    except BaseException:
        if created:
            temporary.unlink(missing_ok=True)
        (state / _PENDING).unlink(missing_ok=True)
        raise
    (state / _PENDING).unlink()


def _write_projection(destination: Path, content: str, state: Path | None = None) -> bool:
    if destination.exists():
        if not _is_owned_projection(destination):
            raise CoreProjectionError(
                f"refusing to overwrite non-Booley file at projected core path {destination}"
            )
        if _projection_current(destination, content):
            return False
    if state is not None:
        _publish_recorded(destination, content, state)
        return True
    # No state recorded: write through a temporary beside the destination.
    fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
        Path(temporary).chmod(0o644)
        Path(temporary).replace(destination)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return True


def _is_owned_projection(path: Path) -> bool:
    # Bytes, not text: a decode error past the header must not make an owned copy foreign.
    try:
        with path.open("rb") as stream:
            stream.readline()
            return stream.readline().startswith(_MARKER_PREFIX.encode())
    except OSError:
        return False


def _projection_current(destination: Path, content: str) -> bool:
    """Whether an owned projection holds *content*; bytes that do not decode are stale."""
    try:
        return destination.read_text(encoding="utf-8") == content
    except UnicodeDecodeError:
        return False


def _under_ignore(path: Path, core_root: Path) -> bool:
    directory = path.parent
    while True:
        if (directory / "FUSESOC_IGNORE").is_file():
            return True
        if directory in (core_root, directory.parent):
            return False
        directory = directory.parent
