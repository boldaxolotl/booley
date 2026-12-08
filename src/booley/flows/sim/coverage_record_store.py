"""Durable Coverage Record persistence behind one filesystem seam."""

from __future__ import annotations

from pathlib import Path

from .coverage_record import CoverageRecord, DurableTargetIdentity
from .coverage_record_types import (
    COVERAGE_RECORD_SCHEMA,
    MAX_MANIFEST_BYTES,
    CoveragePointStoreReference,
    CoverageRecordPaths,
    CoverageRecordStoreError,
    CoverageRecordSummary,
    LoadedCoverageRecord,
)

#: The point store schema and filename (ADR 0103).
POINT_STORE_SCHEMA = "booley.coverage-sqlite/v1"
POINT_STORE_NAME = "coverage.sqlite"

__all__ = [
    "COVERAGE_RECORD_SCHEMA",
    "MAX_MANIFEST_BYTES",
    "POINT_STORE_NAME",
    "POINT_STORE_SCHEMA",
    "CoveragePointStoreReference",
    "CoverageRecordPaths",
    "CoverageRecordStoreError",
    "CoverageRecordSummary",
    "LoadedCoverageRecord",
    "load_coverage_record",
    "load_coverage_record_bytes",
    "publish_coverage_record",
]


def publish_coverage_record(
    target_dir: Path, coverage_record: CoverageRecord
) -> CoverageRecordPaths:
    """Publish a complete ``coverage.sqlite`` + ``coverage.json`` Coverage Record (ADR 0103)."""
    from .coverage_sqlite import publish_coverage_sqlite_record

    return publish_coverage_sqlite_record(
        target_dir, coverage_record, max_manifest_bytes=MAX_MANIFEST_BYTES
    )


def load_coverage_record(
    path: Path, expected_target: DurableTargetIdentity | None = None
) -> LoadedCoverageRecord:
    """Validate and hydrate one ``coverage.sqlite`` Coverage Record (ADR 0103)."""
    from .coverage_sqlite import load_coverage_sqlite_record

    return load_coverage_sqlite_record(
        path, expected_target, max_manifest_bytes=MAX_MANIFEST_BYTES
    )


def load_coverage_record_bytes(
    path: Path, raw: bytes, expected_target: DurableTargetIdentity | None = None
) -> LoadedCoverageRecord:
    """Validate and hydrate one Coverage Record from authenticated manifest bytes (ADR 0103)."""
    from .coverage_sqlite import load_coverage_sqlite_record_bytes

    return load_coverage_sqlite_record_bytes(
        path, raw, expected_target, max_manifest_bytes=MAX_MANIFEST_BYTES
    )
