"""Shared immutable Coverage Record store and source-closure types."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .coverage_json import FrozenJson
from .coverage_record import CoveragePoint, CoverageRecord
from .coverage_waiver_entries import point_source_lines_sha256

#: The stored Coverage Record: every run names its Test Run and declared-inputs
#: fingerprint (ADR 0072), and one selected Test may have several runs. Booley reads
#: and writes only this schema; Booley 0.4.0's ``booley.coverage-campaign/v5`` is refused.
COVERAGE_RECORD_SCHEMA = "booley.coverage-record/v1"
MAX_MANIFEST_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class CoveragePointStoreReference:
    """The point-store identity the writer recorded; readers do not re-check it."""

    path: str
    sha256: str
    bytes: int
    uncompressed_bytes: int
    point_count: int


@dataclass(frozen=True)
class CoverageRecordSummary:
    """The persisted envelope callers bind to; Coverage Record facts come from the codec."""

    source_schema: str
    document: Mapping[str, FrozenJson]
    manifest_sha256: str
    point_store: CoveragePointStoreReference | None


@dataclass(frozen=True)
class LoadedCoverageRecord:
    """A complete Coverage Record together with its validated persisted envelope."""

    summary: CoverageRecordSummary
    coverage_record: CoverageRecord


@dataclass(frozen=True)
class CoverageRecordPaths:
    """Canonical files published for one current Coverage Record."""

    coverage_record: Path
    points: Path


class CoverageRecordStoreError(ValueError):
    """Coverage Record persistence cannot produce or recover exact evidence."""

    def __init__(self, code: str, message: str | None = None) -> None:
        if message is None:
            message, code = code, "COV_STORE_OPERATION"
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class CoverageSourceClosure:
    """Verified text snapshot of the producing Target's complete source closure."""

    target_identity: str
    files: Mapping[str, FrozenJson]

    def point_source_lines_sha256(self, point: CoveragePoint) -> str | None:
        """The waiver-entry digest of *point*'s source lines, or None outside this closure."""
        item = self.files.get(point.identity.source)
        if item is None:
            return None
        assert isinstance(item, Mapping)
        text = item["text"]
        assert isinstance(text, str)
        return point_source_lines_sha256(point, text.encode("utf-8"))
