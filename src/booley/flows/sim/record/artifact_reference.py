"""Profile-aware mechanics for Simulation Record artifact references."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from booley.flows.sim.coverage_json import content_digest
from booley.flows.sim.record_files import contained_path, read_bounded


class ArtifactReferenceError(ValueError):
    """A typed artifact reference is malformed or fails authentication."""


@dataclass(frozen=True, slots=True)
class ArtifactReference:
    """One immutable, typed reference to a digest-bound artifact."""

    path_base: str
    path: str
    bytes: int
    sha256: str
    kind: str
    owner: str


@dataclass(frozen=True, slots=True)
class ResolvedArtifact:
    """One authenticated regular file selected below a named base."""

    path: Path
    raw: bytes


def build_artifact_reference(
    path: Path,
    *,
    base_name: str,
    base: Path,
    kind: str,
    owner: str,
    maximum: int,
    raw: bytes | None = None,
) -> ArtifactReference:
    """Build a typed reference after authenticating an already published file.

    With *raw*, the bytes the caller just wrote, the file is neither opened nor stat'ed.
    """
    base = base.absolute()
    absolute = path.absolute()
    try:
        relative = absolute.relative_to(base).as_posix()
    except ValueError as exc:
        raise ArtifactReferenceError("artifact is outside its declared base") from exc
    if raw is None:
        contained = contained_path(base, relative, error=ArtifactReferenceError)
        raw = read_bounded(contained, limit=maximum, error=ArtifactReferenceError)
    return _artifact_reference(
        path_base=base_name,
        path=relative,
        bytes_=len(raw),
        sha256=content_digest(raw),
        kind=kind,
        owner=owner,
    )


def encode_artifact_reference(reference: ArtifactReference) -> dict[str, object]:
    """Encode one validated artifact reference for JSON persistence."""
    return {
        "path_base": reference.path_base,
        "path": reference.path,
        "bytes": reference.bytes,
        "sha256": reference.sha256,
        "kind": reference.kind,
        "owner": reference.owner,
    }


def resolve_artifact_reference(
    value: object,
    *,
    bases: Mapping[str, Path],
    expected_kind: str,
    expected_owner: str,
    maximum: int,
) -> ResolvedArtifact:
    """Resolve a recorded reference below its named base and match its bytes.

    The reference mapping is trusted as recorded; a malformed one fails at use.
    """
    if not isinstance(value, Mapping):
        raise ArtifactReferenceError("artifact reference must be a mapping")
    reference = cast(Mapping[str, object], value)
    try:
        kind = reference["kind"]
        owner = reference["owner"]
        path_base = reference["path_base"]
        rel_path = reference["path"]
        expected_bytes = reference["bytes"]
        expected_sha256 = reference["sha256"]
    except KeyError as exc:
        raise ArtifactReferenceError(f"artifact reference missing field {exc}") from exc
    if kind != expected_kind or owner != expected_owner:
        raise ArtifactReferenceError("artifact kind or owner disagrees")
    if not isinstance(path_base, str) or not isinstance(rel_path, str):
        raise ArtifactReferenceError("artifact reference path fields must be strings")
    try:
        base = bases[path_base].absolute()
    except KeyError as exc:
        raise ArtifactReferenceError("artifact base is unavailable") from exc
    path = base / rel_path
    raw = read_bounded(path, limit=maximum, error=ArtifactReferenceError)
    if len(raw) != expected_bytes or content_digest(raw) != expected_sha256:
        raise ArtifactReferenceError("artifact bytes disagree with reference")
    return ResolvedArtifact(path, raw)


def _artifact_reference(
    *, path_base: object, path: str, bytes_: object, sha256: str, kind: object, owner: object
) -> ArtifactReference:
    base = _nonempty(path_base, "path_base")
    if type(bytes_) is not int or bytes_ < 1:
        raise ArtifactReferenceError("artifact byte count is invalid")
    return ArtifactReference(
        base, path, bytes_, sha256, _nonempty(kind, "kind"), _nonempty(owner, "owner")
    )


def _nonempty(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or len(value.encode()) > 4096:
        raise ArtifactReferenceError(f"artifact {field} is invalid")
    return value


def report_artifact_reference(
    path: Path,
    *,
    report_invocation: Path | None,
    external_origin_target: Path,
    kind: str,
    owner: str,
    maximum: int,
    raw: bytes | None = None,
) -> dict[str, object] | None:
    if report_invocation is None or (raw is None and not path.is_file()):
        return None
    reports_root = report_invocation.parent.parent
    if path.is_relative_to(report_invocation):
        base_name, base = "report_invocation", report_invocation
    elif path.is_relative_to(reports_root):
        base_name, base = "reports_root", reports_root
    elif path.is_relative_to(external_origin_target):
        base_name, base = "external_origin_target", external_origin_target
    else:
        return None
    reference = build_artifact_reference(
        path, base_name=base_name, base=base, kind=kind, owner=owner, maximum=maximum, raw=raw
    )
    return encode_artifact_reference(reference)


__all__ = [
    "ArtifactReference",
    "ArtifactReferenceError",
    "ResolvedArtifact",
    "build_artifact_reference",
    "encode_artifact_reference",
    "report_artifact_reference",
    "resolve_artifact_reference",
]
