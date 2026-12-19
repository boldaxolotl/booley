"""Canonical JSON codecs for immutable Simulation Record values.

This module is deliberately infrastructure-free. Records Booley wrote are trusted
on read: decoding parses the document, enforces its size ceiling, and checks
``$schema`` and the required keys. No field is checked one by one (coding
principle 17).
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Callable, Mapping
from typing import ParamSpec, TypeAlias, TypeVar, cast

from booley.core.boundary import BoundaryError, require_dict, require_str_value
from booley.flows.sim.record_files import canonical_json

from .model import BundleBuildAttempt, BundleBuildResult, SimulationRecordDocument, SimulatorBundle

JsonScalar: TypeAlias = str | int | float | bool | None
FrozenJson: TypeAlias = JsonScalar | tuple["FrozenJson", ...] | Mapping[str, "FrozenJson"]

MANIFEST_MAX_BYTES = 16 * 1024 * 1024
RECORD_MAX_BYTES = 1024 * 1024
MAX_WORK_ITEMS = 1_000
MAX_OBSERVATIONS = 4_000
MAX_PATH_BYTES = 1_024
MAX_COMMAND_BYTES = 16 * 1024
MAX_DETAIL_BYTES = 2 * 1024

_WINDOWS_DRIVE_RE = re.compile(r"[A-Za-z]:")


class SimulationRecordIntegrityError(ValueError):
    """An authoritative record value violates its exact contract."""


class OlderBooleyRecordError(ValueError):
    """A record from Booley 0.5's ``record/manifest.json`` resume layout.

    Never report it as unreadable or corrupt.
    """


def canonical_json_bytes(value: object) -> bytes:
    """Encode finite JSON as sorted UTF-8 with one trailing newline."""
    try:
        return canonical_json(value)
    except (TypeError, ValueError) as exc:
        raise SimulationRecordIntegrityError(f"value is not canonical JSON: {exc}") from exc


# The schema of an in-memory Simulation Result; the checkpoint stores selected fields. v5 = the
# Simulation Record identity key, on top of v3's required ``test_run`` of every observation: the
# resolved name of the Test Run it observed (ADR 0072), and ``bundle_verification``, the
# in-place check of the launched bundle. Observations are unique by Test Run.
RESULT_SCHEMA = "booley.simulation-result/v5"

_BUILD_ATTEMPT_FIELDS = frozenset(
    {
        "$schema",
        "simulation_record_id",
        "manifest_sha256",
        "workload_sha256",
        "build_variant_id",
        "build_attempt_id",
        "build_attempt_ordinal",
        "producer_invocation_id",
        "sharing",
        "owner",
        "tool_provenance",
        "started_at",
    }
)
_BUILD_RESULT_FIELDS = frozenset(
    {
        "$schema",
        "simulation_record_id",
        "manifest_sha256",
        "workload_sha256",
        "build_variant_id",
        "build_attempt",
        "state",
        "phase",
        "finished_at",
        "elapsed_seconds",
        "bundle",
        "observation",
        "evidence",
    }
)
_BUNDLE_FIELDS = frozenset(
    {
        "$schema",
        "simulation_record_id",
        "manifest_sha256",
        "workload_sha256",
        "build_variant_id",
        "build_attempt_id",
        "bundle_id",
        "sharing",
        "owner",
        "tool_provenance",
        "created_at",
        "artifacts",
        "inventory_sha256",
    }
)

T = TypeVar("T", bound=SimulationRecordDocument)
_P = ParamSpec("_P")
_R = TypeVar("_R")


def reads_simulation_record_documents(function: Callable[_P, _R]) -> Callable[_P, _R]:
    """Report bad nested data in a published record as record corruption.

    Decoders check only the document boundary (#1743, #1744, #5747), so the code that reads a nested member of a record from disk wraps itself
    here: a missing or mistyped member becomes the integrity error instead of a
    bare ``KeyError``/``TypeError``/``ValueError``/``AttributeError``. OS errors, including lock
    timeouts, pass through.
    """

    @functools.wraps(function)
    def guarded(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return function(*args, **kwargs)
        except SimulationRecordIntegrityError:
            raise
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise SimulationRecordIntegrityError(
                f"published record is malformed: {exc!r}"
            ) from exc

    return guarded


def _require_within_ceiling(raw: bytes, limit: int) -> None:
    """Refuse *raw* larger than its record's size ceiling."""
    if len(raw) > limit:
        raise SimulationRecordIntegrityError(f"document exceeds {limit}-byte size ceiling")


def _decode(
    raw: bytes, *, schema: str, fields: frozenset[str], limit: int, value_type: type[T]
) -> T:
    _require_within_ceiling(raw, limit)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise SimulationRecordIntegrityError(f"document is not valid UTF-8 JSON: {exc}") from exc
    try:
        document = require_dict(value, field="document")
    except BoundaryError as exc:
        raise SimulationRecordIntegrityError(str(exc)) from exc
    if "$schema" in document and document["$schema"] != schema:
        raise SimulationRecordIntegrityError(f"unsupported $schema {document['$schema']!r}")
    missing = sorted(fields - set(document))
    if missing:
        raise SimulationRecordIntegrityError(f"document lacks required fields {missing}")
    return value_type(cast(Mapping[str, FrozenJson], document))


_DOCUMENT_SPECS: dict[type[SimulationRecordDocument], tuple[str, frozenset[str], int]] = {
    BundleBuildAttempt: (
        "booley.bundle-build-attempt/v2",
        _BUILD_ATTEMPT_FIELDS,
        RECORD_MAX_BYTES,
    ),
    BundleBuildResult: ("booley.bundle-build-result/v2", _BUILD_RESULT_FIELDS, RECORD_MAX_BYTES),
    SimulatorBundle: ("booley.simulator-bundle/v3", _BUNDLE_FIELDS, MANIFEST_MAX_BYTES),
}


def _decode_registered(raw: bytes, value_type: type[T]) -> T:
    schema, fields, limit = _DOCUMENT_SPECS[value_type]
    return _decode(raw, schema=schema, fields=fields, limit=limit, value_type=value_type)


def decode_bundle_build_attempt(raw: bytes) -> BundleBuildAttempt:
    return _decode_registered(raw, BundleBuildAttempt)


def decode_bundle_build_result(raw: bytes) -> BundleBuildResult:
    return _decode_registered(raw, BundleBuildResult)


def decode_simulator_bundle(raw: bytes) -> SimulatorBundle:
    return _decode_registered(raw, SimulatorBundle)


def _encode_checked(value: SimulationRecordDocument, expected_type: type[T]) -> bytes:
    if type(value) is not expected_type:
        raise SimulationRecordIntegrityError(f"expected {expected_type.__name__}")
    raw = canonical_json_bytes(value.document)
    # Builders never decode what they build, so publication enforces each record's ceiling.
    _require_within_ceiling(raw, _DOCUMENT_SPECS[expected_type][2])
    return raw


def encode_bundle_build_attempt(value: BundleBuildAttempt) -> bytes:
    return _encode_checked(value, BundleBuildAttempt)


def encode_bundle_build_result(value: BundleBuildResult) -> bytes:
    return _encode_checked(value, BundleBuildResult)


def encode_simulator_bundle(value: SimulatorBundle) -> bytes:
    return _encode_checked(value, SimulatorBundle)


def encode_simulation_record_document(value: SimulationRecordDocument) -> bytes:
    """Canonically encode any Phase-1 record document value."""
    value_type = type(value)
    if value_type not in _DOCUMENT_SPECS:
        raise SimulationRecordIntegrityError(f"unsupported record value {type(value).__name__}")
    return _encode_checked(value, value_type)


def validate_relative_path(path: object) -> str:
    """Validate a normalized contained portable relative record path."""
    try:
        parsed = require_str_value(path, field="path")
    except BoundaryError as exc:
        raise SimulationRecordIntegrityError(str(exc)) from exc
    if len(parsed.encode("utf-8")) > MAX_PATH_BYTES:
        raise SimulationRecordIntegrityError("path must be nonempty and at most 1 KiB")
    if "\\" in parsed or parsed.startswith("/") or _WINDOWS_DRIVE_RE.match(parsed):
        raise SimulationRecordIntegrityError("path must be separator-normalized and relative")
    parts = parsed.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise SimulationRecordIntegrityError("path must be contained and normalized")
    return parsed
