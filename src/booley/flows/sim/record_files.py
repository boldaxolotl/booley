"""Shared file, JSON and digest helpers for Simulation Records and Coverage Records.

The bounded record read, canonical-JSON object read, sha256 helper and streaming
hash of the record modules live here so each rule is stated once, as does the
path containment of Coverage Record and artifact references.  The module
imports nothing from ``booley.flows.sim.record`` (whose package ``__init__`` pulls
in the coordinator), so the Coverage Record reference can use it without a cycle.
Callers name the domain error type each refusal raises.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import TypeAlias

from booley.core.atomic_files import Durability, atomic_replace_bytes
from booley.core.boundary import BoundaryError, require_dict
from booley.core.file_hash import file_sha256_and_size
from booley.core.path_links import is_link_or_junction
from booley.flows.sim.coverage_json import REFERENCE_JSON, SHA256_PREFIX, content_digest
from booley.runtime.regular_file import open_regular_nofollow

_CHUNK_BYTES = 64 * 1024

ErrorFactory: TypeAlias = Callable[[str], Exception]
"""Build the caller's domain error from a refusal message; an exception class fits."""


def canonical_json(value: object) -> bytes:
    """Encode finite JSON as the canonical record form (sorted, compact, trailing newline).

    Mappings and tuples are thawed to plain objects first.  Raises ``ValueError`` for a
    value that is not JSON (a YAML date, say) or is a non-finite number.
    """
    try:
        return REFERENCE_JSON.encode(value)
    except TypeError as exc:
        raise ValueError(str(exc)) from exc


def document_digest(value: object) -> str:
    """Digest a JSON document as its canonical bytes without the trailing newline."""
    return content_digest(canonical_json(value)[:-1])


def stream_digest(path: Path) -> tuple[int, str]:
    """Return ``(size, evidence digest)`` of a file read in chunks.

    The caller decides beforehand what kind of file *path* may be.
    """
    digest, size = file_sha256_and_size(path)
    return size, SHA256_PREFIX + digest


def create_immutable(path: Path, raw: bytes, *, mode: int = 0o600) -> None:
    """Atomically create *path* with *mode* without replacing an existing entry."""
    if os.path.lexists(path):
        raise FileExistsError(path)
    if os.name == "nt" and not (mode & stat.S_IWRITE):
        atomic_replace_bytes(path, raw, mode=0o600, durability=Durability.NONE)
        path.chmod(mode)
        return
    atomic_replace_bytes(path, raw, mode=mode, durability=Durability.NONE)


def record_reference(
    path: Path, root: Path, raw: bytes | None, kind: str, owner: str
) -> dict[str, object]:
    """Reference the record at *path* by digest, size and owner.

    When *raw* is ``None``, stream *path* from disk instead of loading it into memory.
    """
    size, digest = stream_digest(path) if raw is None else (len(raw), content_digest(raw))
    return known_record_reference(path, root, size, digest, kind, owner)


def known_record_reference(
    path: Path, root: Path, size: int, digest: str, kind: str, owner: str
) -> dict[str, object]:
    """Reference the record at *path* by a size and digest the caller already holds."""
    return {
        "path": path.relative_to(root).as_posix(),
        "bytes": size,
        "sha256": digest,
        "kind": kind,
        "owner": owner,
    }


def read_bounded(
    path: Path, *, limit: int, error: ErrorFactory, oversize: ErrorFactory | None = None
) -> bytes:
    """Read a regular file of at most *limit* bytes reached without links.

    A file that grows past *limit* while it is read is refused.  Every refusal
    raises *error*, except that a size refusal raises *oversize* when given.
    """
    too_large = oversize or error
    descriptor: int | None = None
    try:
        # Refuse a link or FIFO before opening: open would follow or block.
        info = path.lstat()
        if is_link_or_junction(info, any_reparse_point=True) or not stat.S_ISREG(info.st_mode):
            raise error(f"not a regular file reached without links: {path}")
        descriptor = open_regular_nofollow(path)
        if os.fstat(descriptor).st_size > limit:
            raise too_large(f"file exceeds size limit: {path}")
        raw = bytearray()
        while len(raw) <= limit:
            chunk = os.read(descriptor, min(_CHUNK_BYTES, limit + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
        if len(raw) > limit:
            raise too_large(f"file exceeds size limit: {path}")
        return bytes(raw)
    except OSError as exc:
        raise error(f"not a regular file reached without links: {path}: {exc}") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def normalized_relative(value: str, *, error: ErrorFactory) -> PurePosixPath:
    """Return *value* as a normalized, non-empty relative POSIX path."""
    path = PurePosixPath(value)
    if (
        not value
        or "\\" in value
        or "\x00" in value
        or path.is_absolute()
        or not path.parts
        or any(part in {"", ".", ".."} for part in path.parts)
        or path.as_posix() != value
    ):
        raise error(f"path is not normalized: {value!r}")
    return path


def contained_path(root: Path, relative: str, *, error: ErrorFactory) -> Path:
    """Join *relative* below *root*, refusing an escape or a link up to *root* itself."""
    parts = normalized_relative(relative, error=error).parts
    path = root.joinpath(*parts)
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise error(f"path escapes its base: {path}") from exc
    for depth in range(len(parts), -1, -1):
        candidate = root.joinpath(*parts[:depth])
        if is_link_or_junction(candidate, any_reparse_point=True):
            raise error(f"path contains a link: {candidate}")
    return path


def parse_json_object(
    raw: bytes, *, error: ErrorFactory, canonical: bool = False
) -> dict[str, object]:
    """Parse UTF-8 JSON that must be an object, canonical bytes when *canonical*."""
    try:
        document = require_dict(json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, json.JSONDecodeError, BoundaryError) as exc:
        raise error(f"not a JSON object: {exc}") from exc
    if canonical:
        try:
            matches = canonical_json(document) == raw
        except ValueError as exc:
            raise error(f"not canonical JSON: {exc}") from exc
        if not matches:
            raise error("not canonical JSON")
    return document


def read_json_object(path: Path, *, limit: int, error: ErrorFactory) -> dict[str, object]:
    """Read a bounded file with ``read_bounded`` and parse it as one JSON object."""
    raw = read_bounded(path, limit=limit, error=error)
    return parse_json_object(raw, error=error)
