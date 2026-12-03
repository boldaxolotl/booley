"""Resolve, claim, and clean Simulation Record run directories."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from booley.flows.sim.config import literal_run_cwd_error
from booley.flows.sim.record_reports import is_report_link, report_link_ancestor
from booley.runtime.booley_dir import checkout_runtime_dir
from booley.runtime.file_lock import (
    LockContentionError,
    LockTimeoutError,
    acquire_file_lock,
    release_file_lock,
    wait_for_file_lock,
)
from booley.runtime.filesystem_utils import make_directories
from booley.runtime.mount_history import MountHistoryError, translate_stored_path

from .codec import SimulationRecordIntegrityError, canonical_json_bytes

_MARKER = ".booley-simulation-attempt.json"
_PARENT_MARKER = ".booley-simulation-parent.json"
_KEPT_MARKER = ".booley-simulation-kept.json"
_RETENTION_LOCK = "retention.lock"
_PARENT_LOCK = "parents.lock"
_NOTE_SUFFIX = ".creating"
_FIELDS = frozenset({"simulation_record_id", "work_item_id", "attempt_id"})
_LOCK_TIMEOUT_S = 60.0
_CREATE_ATTEMPTS = 3


@dataclass(frozen=True, slots=True)
class RunDirectory:
    """One canonical resolved cwd and its cleanup ownership."""

    path: Path
    collision_key: str
    owned: bool
    lock_path: Path
    # Deepest directory above the attempt that no placeholder touches (kept, never
    # removed); None for literal directories.
    template_root: Path | None
    # The one Booley Directory entry that may be a symlink (#2191); None keeps every link refused.
    booley_dir: Path | None = None


def _template_root(configured: str, resolved: Path) -> Path | None:
    """Return the path before the first placeholder component of ``configured``.

    Every placeholder expands to exactly one component, so the rendered path has
    the same component count as the template and the root is a prefix of it.
    """
    parts = Path(configured).parts
    first = next((index for index, part in enumerate(parts) if "{" in part), None)
    if first is None:
        return None
    keep = len(resolved.parts) - len(parts) + first
    return Path(*resolved.parts[:keep]) if keep >= 1 else None


def _absolute(rendered: str, project_root: Path) -> Path:
    """Resolve one rendered run_cwd against the Project Root without following links."""
    path = Path(rendered)
    return (path if path.is_absolute() else project_root / path).absolute()


def require_run_directory_outside(run: RunDirectory, evidence_root: Path) -> None:
    """Refuse a run directory that is, or lies inside, the attempt's evidence folder.

    Evidence there is referenced where it is, and an owned run directory is
    removed when the run ends.
    """
    path = Path(os.path.normcase(str(run.path.resolve(strict=False))))
    root = Path(os.path.normcase(str(evidence_root.resolve(strict=False))))
    if path.is_relative_to(root):
        raise SimulationRecordIntegrityError(
            f"run directory lies inside the attempt's evidence folder: {run.path}"
        )


def literal_run_path(configured: str, *, project_root: Path) -> Path:
    """Return the absolute path a literal run_cwd names."""
    return _absolute(configured, project_root)


def require_literal_run_directory(path: Path) -> None:
    """Raise with the actionable remedy unless ``path`` is an existing real directory."""
    message = literal_run_cwd_error(path)
    if message is not None:
        raise SimulationRecordIntegrityError(message)


def target_run_key(selector: str) -> str:
    """Return *selector* as the one path component that fills ``{target}``."""
    return selector.replace("/", "%2F")


def expand_run_directory(
    configured: str,
    *,
    project_root: Path,
    simulation_record_id: str,
    target_key: str,
    work_item_key: str,
    attempt_key: str,
) -> RunDirectory:
    """Expand the four supported placeholders and canonicalize collisions."""
    values = {
        "record": simulation_record_id,
        "target": target_key,
        "test": work_item_key,
        "attempt": attempt_key,
    }
    rendered = configured
    for name, value in values.items():
        if not value or any(character in value for character in ("/", "\\", "\0")):
            raise SimulationRecordIntegrityError(
                f"run-directory placeholder {name!r} is not one component"
            )
        rendered = rendered.replace("{" + name + "}", value)
    if "{" in rendered or "}" in rendered or not rendered or "\0" in rendered:
        raise SimulationRecordIntegrityError("run-directory template is invalid")
    resolved = _absolute(rendered, project_root)
    collision_key = os.path.normcase(str(resolved.resolve(strict=False)))
    lock_name = hashlib.sha256(collision_key.encode("utf-8")).hexdigest() + ".lock"
    return RunDirectory(
        path=resolved,
        collision_key=collision_key,
        owned=rendered != configured,
        lock_path=checkout_runtime_dir(project_root) / "simulation-run-locks" / lock_name,
        template_root=_template_root(configured, resolved) if rendered != configured else None,
        booley_dir=checkout_runtime_dir(project_root).parent,
    )


@contextmanager
def claimed_run_directory(
    run: RunDirectory, *, identity: Mapping[str, str], keep: bool = False
) -> Iterator[Path]:
    """Claim a templated cwd, cleaning only the matching owned directory.

    With ``keep`` a body that exits normally leaves the directory to the caller; a body
    that raises still removes it.
    """
    with (
        _held_path_lock(run.lock_path, discard=run.owned),
        _claimed_run_directory(run, identity=identity, keep=keep) as path,
    ):
        yield path


@contextmanager
def _claimed_run_directory(
    run: RunDirectory, *, identity: Mapping[str, str], keep: bool
) -> Iterator[Path]:
    """Apply ownership semantics while the canonical collision lock is held."""
    if set(identity) != _FIELDS or any(not value for value in identity.values()):
        raise SimulationRecordIntegrityError("run-directory identity is incomplete")
    if not run.owned:
        require_literal_run_directory(run.path)
        yield run.path
        return
    _require_no_links(run.path, run.booley_dir)
    marker = run.path / _MARKER
    expected = canonical_json_bytes(dict(identity))
    created = False
    if run.path.exists():
        if not marker.is_file() or marker.read_bytes() != expected:
            raise SimulationRecordIntegrityError(
                f"run directory is not owned by this attempt: {run.path}"
            )
    else:
        _create_run_directory(run, expected)
        created = True
    try:
        yield run.path
    except BaseException:
        _end_claim(run, expected, created=created)
        raise
    if not keep:
        _end_claim(run, expected, created=created)


def _end_claim(run: RunDirectory, expected: bytes, *, created: bool) -> None:
    """Remove the claimed directory when its marker still matches."""
    marker = run.path / _MARKER
    if marker.is_file() and marker.read_bytes() == expected:
        _remove_owned_tree(run.path)
        _remove_booley_parents(run)
    elif created:
        raise SimulationRecordIntegrityError(
            f"run-directory ownership changed before cleanup: {run.path}"
        )


def mark_run_directory_kept(
    run: RunDirectory, identity: Mapping[str, str], *, target: str, failed: bool, invocation: Path
) -> bool:
    """Write the kept marker into the attempt's directory; ``False`` when it never existed.

    A build failure ends an attempt before any directory is claimed. The marker names the
    attempt, its Target, whether it failed, and the record's invocation directory.
    """
    with _held_path_lock(run.lock_path, discard=run.owned):
        _require_no_links(run.path, run.booley_dir)
        if not run.path.is_dir():
            return False
        _require_attempt_marker(run, identity)
        document = {**identity, "target": target, "failed": failed, "invocation": str(invocation)}
        marker = run.path / _KEPT_MARKER
        if (
            marker.is_symlink()
        ):  # a Project file of that name: drop the link, never write through it
            marker.unlink()
        _write_marker(marker, canonical_json_bytes(document))
        return True


def discard_run_directory(run: RunDirectory, identity: Mapping[str, str]) -> bool:
    """Remove the attempt's directory when its attempt marker matches; report whether it did."""
    return _remove_matching(run, identity, kept=False)


def remove_kept_run_directory(run: RunDirectory, identity: Mapping[str, str]) -> bool:
    """Remove a kept directory when its attempt and kept markers both match."""
    return _remove_matching(run, identity, kept=True)


def _remove_matching(run: RunDirectory, identity: Mapping[str, str], *, kept: bool) -> bool:
    with _held_path_lock(run.lock_path, discard=run.owned):
        _require_no_links(run.path, run.booley_dir)
        if not run.path.is_dir():
            return False
        _require_attempt_marker(run, identity)
        if kept and not _kept_marker_matches(run.path, identity):
            raise SimulationRecordIntegrityError(f"run directory is not kept: {run.path}")
        _remove_owned_tree(run.path)
        _remove_booley_parents(run)
        return True


def _require_attempt_marker(run: RunDirectory, identity: Mapping[str, str]) -> None:
    marker = run.path / _MARKER
    if not marker.is_file() or marker.read_bytes() != canonical_json_bytes(dict(identity)):
        raise SimulationRecordIntegrityError(
            f"run directory is not owned by this attempt: {run.path}"
        )


def _kept_marker_matches(directory: Path, identity: Mapping[str, str]) -> bool:
    document = read_kept_marker(directory)
    return document is not None and all(document.get(k) == v for k, v in identity.items())


def read_kept_marker(directory: Path) -> dict[str, object] | None:
    """The kept marker of *directory*, or ``None`` unless it is a regular, well-formed file."""
    marker = directory / _KEPT_MARKER
    try:
        if is_report_link(marker) or not marker.is_file():
            return None
        document = json.loads(marker.read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    fields: dict[str, object] = dict(document)  # type: ignore[arg-type]
    complete = all(
        isinstance(fields.get(name), str) for name in (*_FIELDS, "target", "invocation")
    )
    return fields if complete and isinstance(fields.get("failed"), bool) else None


@contextmanager
def retention_lock(run: RunDirectory) -> Iterator[None]:
    """Hold the one lock that serializes the retention of every kept run directory."""
    with _held_path_lock(run.lock_path.parent / _RETENTION_LOCK, discard=False):
        yield


def cleanup_interrupted_run_directory(
    run: RunDirectory,
    *,
    identity: Mapping[str, str],
    wait: bool = True,
    refuse_links: bool = False,
) -> bool:
    """Clean one surviving owned cwd only when its marker matches exactly.

    With ``wait=False`` a busy per-path lock raises ``LockContentionError`` at once
    instead of waiting for its holder. With ``refuse_links`` a link on the path
    raises ``SimulationRecordIntegrityError``, checked under the lock just before
    anything is removed: Booley never creates a link there.
    """
    with _held_path_lock(run.lock_path, discard=run.owned, wait=wait):
        if refuse_links and run.owned:
            _require_no_links(run.path, run.booley_dir)
        return _cleanup_interrupted_run_directory(run, identity=identity)


def _cleanup_interrupted_run_directory(run: RunDirectory, *, identity: Mapping[str, str]) -> bool:
    """Remove the attempt tree if it survives, then any empty parents Booley created."""
    if not run.owned:
        return False
    removed = False
    if run.path.exists():
        marker = run.path / _MARKER
        expected = canonical_json_bytes(dict(identity))
        if marker.is_file() and marker.read_bytes() == expected:
            _remove_owned_tree(run.path)
        elif not _remove_unmarked_attempt(run, expected):
            raise SimulationRecordIntegrityError(
                f"refusing to clean unowned run directory: {run.path}; "
                "move the directory elsewhere, which keeps its files, then retry"
            )
        removed = True
    _remove_booley_parents(run, recovering=True)
    _creation_note(run, run.path).unlink(missing_ok=True)
    return removed


def _creation_note(run: RunDirectory, directory: Path) -> Path:
    """The note that says Booley is creating ``directory``, beside the run lock."""
    key = os.path.normcase(str(directory.resolve(strict=False)))
    return run.lock_path.parent / (hashlib.sha256(key.encode("utf-8")).hexdigest() + _NOTE_SUFFIX)


def _noted_mkdir(run: RunDirectory, directory: Path) -> Path:
    """Write the creation note, then create ``directory``; return the note."""
    note = _creation_note(run, directory)
    note.write_bytes(b"")
    try:
        directory.mkdir()
    except OSError:
        note.unlink(missing_ok=True)  # nothing was created, so the note names nothing
        raise
    return note


def _create_marked_attempt(run: RunDirectory, expected: bytes) -> None:
    """Create the attempt directory and its marker, bracketed by a creation note."""
    note = _noted_mkdir(run, run.path)
    note.write_bytes(_identity_bytes(run.path))
    _write_marker(run.path / _MARKER, expected)
    note.unlink()


def _identity_bytes(directory: Path) -> bytes:
    info = os.lstat(directory)
    return f"{info.st_dev}:{info.st_ino}".encode("ascii")


def _remove_unmarked_attempt(run: RunDirectory, expected: bytes) -> bool:
    """Remove an unmarked attempt directory that a killed Booley run created.

    The creation note decides. A confirmed note names this very directory, which
    may hold a partly written marker; an unconfirmed note allows removing an empty
    directory only. Anything else is not Booley's to remove.
    """
    path = run.path
    if is_report_link(path) or not path.is_dir():
        return False
    try:
        written = _creation_note(run, path).read_bytes()
    except OSError:
        return False
    identity = _identity_bytes(path)
    if not identity.startswith(written):
        return False
    entries = [entry.name for entry in path.iterdir()]
    if entries:
        marker = path / _MARKER
        partial = (
            written == identity
            and entries == [_MARKER]
            and marker.is_file()
            and not marker.is_symlink()
            and expected.startswith(marker.read_bytes())
        )
        if not partial:
            return False
        marker.unlink()
    path.rmdir()
    return True


def restore_run_directory_from_project_data(
    document: Mapping[str, object], *, project_data: Path, booley_dir: Path | None = None
) -> RunDirectory:
    """Reconstruct a persisted run directory from resolved Booley Directory.

    Only *booley_dir*, the caller-validated entry, may be a symlink (#2191).
    """
    return _restore_run_directory(document, project_data / ".runtime", booley_dir)


def _current_spelling(value: str) -> str:
    """Rebase *value* from a former Booley Directory mount onto the current one."""
    try:
        return translate_stored_path(value, record="Simulation Record attempt run directory")
    except MountHistoryError as exc:
        raise SimulationRecordIntegrityError(str(exc)) from exc


def stored_run_path(document: Mapping[str, object]) -> Path:
    """The persisted run directory, rebased from a former Booley Directory mount."""
    return Path(_current_spelling(str(document["resolved"])))


def _stored_collision_key(document: Mapping[str, object]) -> str:
    """The persisted collision key, canonicalized as the writer did after a mount rebase."""
    stored = str(document["collision_key"])
    current = _current_spelling(stored)
    if current == stored:
        return stored
    return os.path.normcase(str(Path(current).resolve(strict=False)))


def _restore_run_directory(
    document: Mapping[str, object], runtime: Path, booley_dir: Path | None
) -> RunDirectory:
    path = stored_run_path(document)
    collision_key = os.path.normcase(str(path.resolve(strict=False)))
    if collision_key != _stored_collision_key(document):
        raise SimulationRecordIntegrityError(
            "persisted run-directory collision key disagrees with resolved path"
        )
    lock_name = hashlib.sha256(collision_key.encode("utf-8")).hexdigest() + ".lock"
    return RunDirectory(
        path=path,
        collision_key=collision_key,
        owned=bool(document["owned"]),
        lock_path=runtime / "simulation-run-locks" / lock_name,
        template_root=(
            _template_root(str(document["configured"]), path) if bool(document["owned"]) else None
        ),
        booley_dir=booley_dir,
    )


def _lock_is_current(lock: IO[str], lock_path: Path) -> bool:
    """Return whether ``lock`` is still the file ``lock_path`` names (not unlinked)."""
    try:
        current = lock_path.stat()
    except FileNotFoundError:
        return False
    held = os.fstat(lock.fileno())
    return (held.st_dev, held.st_ino) == (current.st_dev, current.st_ino)


def _acquire_current_lock(lock_path: Path) -> IO[str]:
    """Lock ``lock_path`` and return the handle, retrying when the file was discarded.

    A waiter that opened the file before its holder unlinked it acquires a dead
    inode; it must queue again on the current file or two runs could overlap.
    """
    deadline = time.monotonic() + _LOCK_TIMEOUT_S
    while time.monotonic() <= deadline:
        make_directories(lock_path.parent)
        lock = lock_path.open("a+", encoding="utf-8")
        try:
            wait_for_file_lock(lock, timeout_s=max(0.0, deadline - time.monotonic()))
            if _lock_is_current(lock, lock_path):
                return lock
            release_file_lock(lock)
        except BaseException:
            lock.close()
            raise
        lock.close()
    raise LockTimeoutError(f"timed out waiting for run-directory lock: {lock_path}")


def _try_current_lock(lock_path: Path) -> IO[str]:
    """Lock ``lock_path`` without waiting; ``LockContentionError`` when it is busy."""
    make_directories(lock_path.parent)
    lock = lock_path.open("a+", encoding="utf-8")
    try:
        acquire_file_lock(lock)
        if not _lock_is_current(lock, lock_path):  # a holder just discarded it: it was busy
            release_file_lock(lock)
            raise LockContentionError(f"run-directory lock is busy: {lock_path}")
    except BaseException:
        lock.close()
        raise
    return lock


@contextmanager
def _held_path_lock(lock_path: Path, *, discard: bool, wait: bool = True) -> Iterator[None]:
    """Hold the lock at ``lock_path``; with ``discard`` unlink it again on exit.

    Discarding keeps one lock file per live attempt path instead of one per path
    ever used. The unlink follows a successful acquisition only.
    """
    lock = _acquire_current_lock(lock_path) if wait else _try_current_lock(lock_path)
    try:
        yield
    finally:
        try:
            if discard and sys.platform != "win32":
                # A failed unlink only leaves a lock file; it must not mask the body's
                # error or keep the lock held.
                with suppress(OSError):
                    lock_path.unlink()
        finally:
            release_file_lock(lock)
            lock.close()
        if discard and sys.platform == "win32":
            # A waiter may still hold the file open; it then needs it, so keep it.
            with suppress(PermissionError, FileNotFoundError):
                lock_path.unlink()


def _write_marker(path: Path, content: bytes) -> None:
    """Write one ownership marker and make it durable."""
    path.write_bytes(content)
    _fsync_file(path)


def _create_run_directory(run: RunDirectory, expected: bytes) -> None:
    """Create the attempt directory, marking each parent Booley itself creates.

    Runs under the checkout-wide parent lock so a sibling never sees (and removes)
    a marked parent that is still being filled. Safety does not depend on the lock:
    removal only ever succeeds on an empty directory.
    """
    root = run.template_root
    if root is None or not run.path.is_relative_to(root):
        run.path.parent.mkdir(parents=True, exist_ok=True)
        _create_marked_attempt(run, expected)
        return
    parents = run.path.relative_to(root).parts[:-1]
    with _held_path_lock(run.lock_path.parent / _PARENT_LOCK, discard=False):
        for _ in range(_CREATE_ATTEMPTS):
            try:
                _create_marked_chain(run, root, parents, expected)
            except FileNotFoundError:
                continue  # an ancestor vanished under us (unlocked sibling); start over
            return
    raise SimulationRecordIntegrityError(f"run directory could not be created: {run.path}")


def _create_marked_chain(
    run: RunDirectory, root: Path, parents: tuple[str, ...], expected: bytes
) -> None:
    """Create ``root``, the missing marked ``parents`` below it, then the attempt dir."""
    root.mkdir(parents=True, exist_ok=True)
    current = root
    for name in parents:
        current = current / name
        if os.path.lexists(current):
            continue  # an earlier killed run's note for it must stay
        try:
            note = _noted_mkdir(run, current)
        except FileExistsError:
            continue  # pre-existing or a sibling's: never ours to remove unmarked
        # No fsync: a lost parent marker only leaves the directory unmarked (safe).
        (current / _PARENT_MARKER).write_bytes(expected)
        note.unlink()
    _create_marked_attempt(run, expected)


def _remove_booley_parents(run: RunDirectory, *, recovering: bool = False) -> None:
    """Remove the empty, marked parents of ``run`` strictly below its template root.

    Walks upward and stops at the first link, unmarked directory, or directory
    holding anything besides its marker. A missing directory is skipped, so a
    resume after a partly finished walk completes it. Recovery also removes a
    parent a killed run noted but never marked, only while it is completely empty.
    """
    root = run.template_root
    if root is None or not run.path.is_relative_to(root):
        return
    with _held_path_lock(run.lock_path.parent / _PARENT_LOCK, discard=False):
        notes: list[Path] = []
        if recovering:
            for parent in run.path.parents:
                if parent == root or not parent.is_relative_to(root):
                    break
                note = _creation_note(run, parent)
                if note.exists():
                    notes.append(note)
                    _remove_empty_directory(parent)
        _remove_marked_parents(run, root)
        for note in notes:  # last, so a recovery killed mid-walk can be repeated
            note.unlink(missing_ok=True)


def _remove_empty_directory(directory: Path) -> None:
    """``rmdir`` a real directory; a link, a non-empty directory, or a missing one stays."""
    if not is_report_link(directory):
        with suppress(OSError):
            directory.rmdir()


def _remove_marked_parents(run: RunDirectory, root: Path) -> None:
    current = run.path.parent
    for _ in range(len(run.path.parts)):
        if current == root or not current.is_relative_to(root):
            return
        if not (current.is_symlink() or current.exists()):
            current = current.parent
            continue
        if not _remove_marked_empty_directory(current):
            return
        current = current.parent


def _remove_marked_empty_directory(directory: Path) -> bool:
    """Remove ``directory`` if it holds only Booley's parent marker; report success."""
    if is_report_link(directory):
        return False
    marker = directory / _PARENT_MARKER
    try:
        if [entry.name for entry in directory.iterdir()] != [_PARENT_MARKER]:
            return False
        if marker.is_symlink() or not marker.is_file():
            return False
        marker.unlink()
        directory.rmdir()
    except OSError:
        return False
    return True


def _remove_owned_tree(root: Path) -> None:
    for path in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if is_report_link(path):
            path.unlink()
        elif path.is_dir():
            path.rmdir()
        elif path.is_file():
            path.unlink()
        else:
            raise SimulationRecordIntegrityError(f"unsafe run-directory entry: {path}")
    root.rmdir()


def _require_no_links(path: Path, booley_dir: Path | None) -> None:
    existing = path
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    parent = report_link_ancestor(existing, booley_dir)
    if parent is not None:
        raise SimulationRecordIntegrityError(f"run-directory path contains a link: {parent}")


def _fsync_file(path: Path) -> None:
    descriptor = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise SimulationRecordIntegrityError("ownership marker is not regular")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = [
    "RunDirectory",
    "claimed_run_directory",
    "cleanup_interrupted_run_directory",
    "discard_run_directory",
    "expand_run_directory",
    "literal_run_path",
    "mark_run_directory_kept",
    "read_kept_marker",
    "remove_kept_run_directory",
    "require_literal_run_directory",
    "restore_run_directory_from_project_data",
    "retention_lock",
    "stored_run_path",
]
