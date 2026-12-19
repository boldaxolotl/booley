"""Strict reference from a Simulation Record to its nested Coverage Record."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Self, cast

from booley.core.boundary import BoundaryError, require_int, require_str_value
from booley.flows.artifact_durability import durable_create
from booley.flows.sim.coverage_json import content_digest, freeze_coverage_mapping
from booley.flows.sim.coverage_record_types import (
    COVERAGE_RECORD_SCHEMA,
    MAX_MANIFEST_BYTES,
    LoadedCoverageRecord,
)
from booley.flows.sim.record_files import canonical_json, parse_json_object, read_bounded
from booley.flows.sim.record_layout import (
    COVERAGE_RECORD_DIRECTORY,
    RECORD_DIRECTORY,
    refuse_older_nested_path,
)

if TYPE_CHECKING:
    from booley.flows.sim.coverage_point_query_contract import CoverageRecordMetadata
    from booley.flows.sim.coverage_sqlite import SqliteCoveragePointQuery

REFERENCE_SCHEMA = "booley.coverage-record-reference/v1"
MAX_REFERENCE_BYTES = 1024 * 1024
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_WORK_ITEM_RE = re.compile(r"^item:[0-9]{4}:[0-9a-f]{16}$")


class CoverageRecordReferenceError(ValueError):
    """A Coverage Record reference is malformed or cannot be authenticated."""


@dataclass(frozen=True, slots=True)
class CoverageRecordReference:
    """Immutable Coverage Record reference document.

    ``decode_coverage_record_reference`` validates bytes;
    ``build_coverage_record_reference`` constructs one from values Booley owns.
    """

    document: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class ResolvedCoverageRecord:
    """Nested Coverage Record selected by a public reference."""

    reference: CoverageRecordReference
    reference_path: Path
    coverage_record_path: Path
    loaded: LoadedCoverageRecord


@dataclass(frozen=True, slots=True)
class ResolvedCoverageQuery:
    """Open SQLite Coverage Point query selected by a public reference."""

    reference: CoverageRecordReference
    reference_path: Path
    coverage_record_path: Path
    query: SqliteCoveragePointQuery

    def close(self) -> None:
        self.query.close()

    def __enter__(self) -> Self:
        self.query.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


def encode_coverage_record_reference(value: CoverageRecordReference) -> bytes:
    """Encode one exact canonical reference."""
    return canonical_json(value.document)


def decode_coverage_record_reference(raw: bytes) -> CoverageRecordReference:
    """Decode bounded canonical bytes and reject every schema contradiction."""
    if not raw or len(raw) > MAX_REFERENCE_BYTES:
        raise CoverageRecordReferenceError("Coverage Record reference exceeds size limit")
    value = parse_json_object(raw, error=CoverageRecordReferenceError, canonical=True)
    # Imported here: ``booley.flows.sim.record`` imports this module through its coordinator.
    from booley.flows.sim.record.codec import raise_if_retired_schema

    # An older Booley's reference is refused as old before its fields are checked.
    raise_if_retired_schema(value.get("$schema"))
    _validate_reference(value)
    return CoverageRecordReference(freeze_coverage_mapping(value))


def publish_coverage_record_reference(
    path: Path, value: CoverageRecordReference
) -> CoverageRecordReference:
    """Create the immutable reference, or verify byte-identical prior publication."""
    raw = encode_coverage_record_reference(value)
    try:
        durable_create(path, raw)
    except FileExistsError:
        existing = read_bounded(
            path, limit=MAX_REFERENCE_BYTES, error=CoverageRecordReferenceError
        )
        decoded = decode_coverage_record_reference(existing)
        if existing != raw:
            raise CoverageRecordReferenceError(
                "existing Coverage Record reference conflicts with this attempt"
            ) from None
        return decoded
    return value


def open_coverage_record_reference_query(path: Path) -> ResolvedCoverageQuery:
    """Validate the reference and open its nested ``coverage.sqlite`` without hydrating points."""
    absolute = path.absolute()
    raw = read_bounded(absolute, limit=MAX_REFERENCE_BYTES, error=CoverageRecordReferenceError)
    return _resolve_located_query(absolute, raw)


def resolve_coverage_record_reference(path: Path) -> ResolvedCoverageRecord:
    """Load the reference and only its selected nested Coverage Record."""
    from booley.flows.sim.coverage_sqlite import hydrate_coverage_sqlite_record

    with open_coverage_record_reference_query(path) as resolved:
        return ResolvedCoverageRecord(
            resolved.reference,
            resolved.reference_path,
            resolved.coverage_record_path,
            hydrate_coverage_sqlite_record(resolved.query),
        )


def _resolve_located_query(absolute: Path, raw: bytes) -> ResolvedCoverageQuery:
    """Resolve the reference bytes; an older-Booley refusal names the directory to delete."""
    # Imported here: ``booley.flows.sim.record`` imports this module through its coordinator.
    from booley.flows.sim.record.codec import UnsupportedSimulationRecordFormatError

    try:
        return _resolve_coverage_record_reference_query_bytes(absolute, raw)
    except UnsupportedSimulationRecordFormatError as exc:
        # ``<invocation>/targets/<target>/coverage.json``: name the directory to delete.
        if absolute.parent.parent.name == "targets":
            raise exc.located(absolute.parents[2]) from None
        raise


def _resolve_coverage_record_reference_query_bytes(
    absolute: Path, raw: bytes
) -> ResolvedCoverageQuery:
    """Resolve one public reference byte sequence into an open SQLite query."""
    from booley.flows.sim.coverage_sqlite import open_coverage_sqlite_query_bytes

    reference = decode_coverage_record_reference(raw)
    document = reference.document
    nested = cast(Mapping[str, object], document["coverage_record"])
    coverage_record_path = _contained_relative(absolute.parent, cast(str, nested["path"]))
    coverage_record_raw = read_bounded(
        coverage_record_path, limit=MAX_MANIFEST_BYTES, error=CoverageRecordReferenceError
    )
    query = open_coverage_sqlite_query_bytes(coverage_record_path, coverage_record_raw)
    try:
        _verify_resolved_query_identity(document, nested, query)
    except BaseException:
        query.close()
        raise
    return ResolvedCoverageQuery(reference, absolute, coverage_record_path, query)


def _verify_resolved_query_identity(
    document: Mapping[str, object], nested: Mapping[str, object], query: SqliteCoveragePointQuery
) -> None:
    meta = query.metadata
    summary = meta.summary
    assert summary is not None
    target = cast(Mapping[str, str], document["target"])
    if (
        meta.coverage_record_id != nested["coverage_record_id"]
        or meta.target.identity != target["identity"]
        or meta.target.selector != target["selector"]
        or meta.invocation["id"] != document["origin_invocation_id"]
        or summary.source_schema != nested["schema"]
    ):
        raise CoverageRecordReferenceError(
            "nested Coverage Record identity disagrees with reference"
        )
    work_item_id = cast(str, document["simulation_work_item_id"])
    _, ordinal_text, work_digest = work_item_id.split(":")
    work_key = f"{int(ordinal_text) + 1:04d}-{work_digest}"
    attempt_id = cast(str, document["simulation_attempt_id"])
    parts = Path(cast(str, nested["path"])).parts
    if (
        len(parts) != 7
        or parts[:2] != (RECORD_DIRECTORY, "work-items")
        or parts[2] != work_key
        or parts[3] != "attempts"
        or not re.fullmatch(rf"[0-9]{{4}}-{re.escape(attempt_id)}", parts[4])
        or parts[5:] != (COVERAGE_RECORD_DIRECTORY, "coverage.json")
    ):
        raise CoverageRecordReferenceError(
            "nested Coverage Record path disagrees with Simulation Attempt identity"
        )


def _verify_nested_metadata(
    meta: CoverageRecordMetadata,
    target_identity: str,
    target_selector: str,
    origin_invocation_id: int,
) -> None:
    if (
        meta.target.identity != target_identity
        or meta.target.selector != target_selector
        or meta.invocation["id"] != origin_invocation_id
    ):
        raise CoverageRecordReferenceError(
            "nested Coverage Record identity disagrees with Simulation Record"
        )


def build_coverage_record_reference(
    *,
    simulation_record_id: str,
    simulation_manifest_sha256: str,
    target_identity: str,
    target_selector: str,
    origin_invocation_id: int,
    producer_invocation_id: int,
    simulation_work_item_id: str,
    simulation_attempt_id: str,
    origin_target_directory: Path,
    coverage_record_path: Path,
) -> CoverageRecordReference:
    """Construct a reference from an already committed nested Coverage Record."""
    from booley.flows.sim.coverage_sqlite import open_coverage_sqlite_query_bytes

    raw = read_bounded(
        coverage_record_path, limit=MAX_MANIFEST_BYTES, error=CoverageRecordReferenceError
    )
    with open_coverage_sqlite_query_bytes(coverage_record_path, raw) as query:
        _verify_nested_metadata(
            query.metadata, target_identity, target_selector, origin_invocation_id
        )
        summary = query.metadata.summary
        assert summary is not None
        coverage_record_id = query.metadata.coverage_record_id
        source_schema = summary.source_schema
    relative = coverage_record_path.relative_to(origin_target_directory).as_posix()
    return CoverageRecordReference(
        freeze_coverage_mapping(
            {
                "$schema": REFERENCE_SCHEMA,
                "simulation_record_id": simulation_record_id,
                "simulation_manifest_sha256": simulation_manifest_sha256,
                "target": {"identity": target_identity, "selector": target_selector},
                "origin_invocation_id": origin_invocation_id,
                "producer_invocation_id": producer_invocation_id,
                "simulation_work_item_id": simulation_work_item_id,
                "simulation_attempt_id": simulation_attempt_id,
                "coverage_record": {
                    "path_base": "origin_target",
                    "path": relative,
                    "bytes": len(raw),
                    "sha256": content_digest(raw),
                    "coverage_record_id": coverage_record_id,
                    "schema": source_schema,
                },
            }
        )
    )


def _validate_reference(value: Mapping[str, object]) -> None:
    _exact(
        value,
        {
            "$schema",
            "simulation_record_id",
            "simulation_manifest_sha256",
            "target",
            "origin_invocation_id",
            "producer_invocation_id",
            "simulation_work_item_id",
            "simulation_attempt_id",
            "coverage_record",
        },
        "reference",
    )
    if value["$schema"] != REFERENCE_SCHEMA:
        raise CoverageRecordReferenceError("unsupported Coverage Record reference schema")
    _uuid(value["simulation_record_id"], "simulation_record_id")
    _uuid(value["simulation_attempt_id"], "simulation_attempt_id")
    _digest(value["simulation_manifest_sha256"], "simulation_manifest_sha256")
    for field in ("origin_invocation_id", "producer_invocation_id"):
        try:
            parsed = require_int(value[field], field=field)
        except BoundaryError as exc:
            raise CoverageRecordReferenceError(f"{field} must be a positive integer") from exc
        if parsed < 1:
            raise CoverageRecordReferenceError(f"{field} must be a positive integer")
    work_item = _string(value["simulation_work_item_id"], "simulation_work_item_id")
    if not _WORK_ITEM_RE.fullmatch(work_item):
        raise CoverageRecordReferenceError("simulation_work_item_id is invalid")
    target = _exact(value["target"], {"identity", "selector"}, "target")
    _string(target["identity"], "target.identity")
    _string(target["selector"], "target.selector")
    _validate_nested_reference(
        _exact(
            value["coverage_record"],
            {"path_base", "path", "bytes", "sha256", "coverage_record_id", "schema"},
            "coverage_record",
        )
    )


def _validate_nested_reference(nested: Mapping[str, object]) -> None:
    # Imported here: ``booley.flows.sim.record`` imports this module through its coordinator.
    from booley.flows.sim.record.codec import raise_if_retired_schema

    raise_if_retired_schema(nested["schema"])
    if nested["path_base"] != "origin_target" or nested["schema"] != COVERAGE_RECORD_SCHEMA:
        raise CoverageRecordReferenceError("coverage_record storage contract is invalid")
    nested_path = _relative_path(nested["path"])
    refuse_older_nested_path(nested_path)
    nested_parts = Path(nested_path).parts
    if (
        len(nested_parts) != 7
        or nested_parts[:2] != (RECORD_DIRECTORY, "work-items")
        or nested_parts[3] != "attempts"
        or nested_parts[5:] != (COVERAGE_RECORD_DIRECTORY, "coverage.json")
    ):
        raise CoverageRecordReferenceError(
            "coverage_record.path is not an attempt-scoped Coverage Record path"
        )
    try:
        size = require_int(nested["bytes"], field="coverage_record.bytes")
    except BoundaryError as exc:
        raise CoverageRecordReferenceError("coverage_record.bytes is invalid") from exc
    if size < 1 or size > MAX_MANIFEST_BYTES:
        raise CoverageRecordReferenceError("coverage_record.bytes is invalid")
    _digest(nested["sha256"], "coverage_record.sha256")
    _string(nested["coverage_record_id"], "coverage_record.coverage_record_id")


def _exact(value: object, fields: set[str], label: str) -> Mapping[str, object]:
    if not isinstance(value, dict) or set(value) != fields:
        raise CoverageRecordReferenceError(f"{label} must have exact fields {sorted(fields)}")
    return value


def _string(value: object, field: str) -> str:
    try:
        result = require_str_value(value, field=field)
    except BoundaryError as exc:
        raise CoverageRecordReferenceError(f"{field} must be a nonempty string") from exc
    if len(result.encode()) > 4096:
        raise CoverageRecordReferenceError(f"{field} exceeds size limit")
    return result


def _uuid(value: object, field: str) -> None:
    text = _string(value, field)
    try:
        parsed = uuid.UUID(text)
    except ValueError as exc:
        raise CoverageRecordReferenceError(f"{field} must be lowercase UUIDv4") from exc
    if parsed.version != 4 or str(parsed) != text:
        raise CoverageRecordReferenceError(f"{field} must be lowercase UUIDv4")


def _digest(value: object, field: str) -> None:
    if not isinstance(value, str) or not _DIGEST_RE.fullmatch(value):
        raise CoverageRecordReferenceError(f"{field} must be a sha256 digest")


def _relative_path(value: object) -> str:
    text = _string(value, "coverage_record.path")
    path = Path(text)
    if (
        "\\" in text
        or "\x00" in text
        or path.is_absolute()
        or not path.parts
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise CoverageRecordReferenceError("coverage_record.path is not normalized")
    return text


def _contained_relative(root: Path, relative: str) -> Path:
    path = root / _relative_path(relative)
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise CoverageRecordReferenceError("coverage_record.path escapes origin Target") from exc
    for parent in (path, *path.parents):
        if parent == root.parent:
            break
        if parent.is_symlink():
            raise CoverageRecordReferenceError("Coverage Record reference path contains a link")
    return path


__all__ = [
    "REFERENCE_SCHEMA",
    "CoverageRecordReference",
    "CoverageRecordReferenceError",
    "ResolvedCoverageRecord",
    "build_coverage_record_reference",
    "decode_coverage_record_reference",
    "encode_coverage_record_reference",
    "publish_coverage_record_reference",
    "resolve_coverage_record_reference",
]
