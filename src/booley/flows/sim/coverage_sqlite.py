"""Closed, immutable, versioned SQLite storage backend for Coverage Records."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import NoReturn, Self, TypeAlias

from booley.core.atomic_files import STAGED_SUFFIX, atomic_write_once
from booley.core.boundary import (
    BoundaryError,
    require_dict,
    require_int,
    require_sha256_digest,
    require_str,
)
from booley.core.directories import make_directories
from booley.core.file_hash import file_sha256_and_size
from booley.core.sandbox_layout import canonical_project_alias_path
from booley.flows.artifact_durability import durable_in_place, fsync_directory
from booley.runtime.regular_file import open_regular_nofollow

from .coverage_json import (
    MANIFEST_JSON,
    SQLITE_TEXT_JSON,
    content_digest,
    coverage_mapping_document,
    freeze_coverage_mapping,
)
from .coverage_metrics import SCORED_METRICS
from .coverage_point_query_contract import (
    COVERAGE_POINT_QUERY_CONTRACT,
    CoveragePointOrder,
    CoveragePointOverview,
    CoveragePointPage,
    CoveragePointQueryError,
    CoverageRecordMetadata,
    CoverageSourceView,
    IndexedCoveragePoint,
    ZeroPointSourcesPage,
    build_source_excerpt,
    validate_point_query_filters,
    validate_query_int_range,
    validate_query_point_ids,
)
from .coverage_policy import StoredEvaluationError, criterion_from_evaluation, score_thresholds
from .coverage_record import (
    EVALUATION_MISMATCH,
    CoverageFinding,
    CoveragePoint,
    CoveragePointIdentity,
    CoverageRecord,
    CoverageRecordValidationError,
    CoverageRollup,
    DurableTargetIdentity,
    coverage_metric_semantics,
    decode_manifest,
    derive_coverage_source_rollups,
    encode_coverage_record,
)
from .coverage_record_types import (
    COVERAGE_RECORD_SCHEMA,
    MAX_MANIFEST_BYTES,
    CoveragePointStoreReference,
    CoverageRecordPaths,
    CoverageRecordStoreError,
    CoverageRecordSummary,
    CoverageSourceClosure,
    LoadedCoverageRecord,
)
from .coverage_source_gaps import source_gap_paths
from .record_reports import report_link_ancestor

SQLITE_POINT_STORE_SCHEMA = "booley.coverage-sqlite/v1"
SQLITE_POINT_STORE_NAME = "coverage.sqlite"
SQLITE_APPLICATION_ID = 0x424F4356  # "BOCV"
SQLITE_SCHEMA_VERSION = 1
_SQLITE_SIDECAR_SUFFIXES = ("-journal", "-wal", "-shm")

_MAX_SQLITE_INT = (1 << 63) - 1
_C = COVERAGE_POINT_QUERY_CONTRACT
_ROLLUP_METRICS = ("line", "branch", "expression", "toggle", "cover_property")
_MANIFEST_FIELDS = frozenset(
    {
        "$schema",
        "coverage_record_id",
        "invocation",
        "target",
        "collector",
        "build",
        "coverage_window",
        "fingerprints",
        "source_closure",
        "tests",
        "artifacts",
        "normalization",
        "point_store",
        "rollups",
        "source_rollups",
        "scoring",
        "collection",
        "findings",
        "evaluation",
    }
)
_TABLE_DDL: dict[str, str] = {
    "meta": "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID, STRICT",
    "runs": "CREATE TABLE runs (run_id TEXT PRIMARY KEY) WITHOUT ROWID, STRICT",
    "points": (
        "CREATE TABLE points ("
        "ordinal INTEGER PRIMARY KEY, "
        "point_id TEXT NOT NULL UNIQUE CHECK ("
        "substr(point_id, 1, 4) = 'cp1:' AND length(point_id) > 4 "
        "AND substr(point_id, 5) NOT GLOB '*[^A-Za-z0-9_-]*'), "
        "metric TEXT NOT NULL, source TEXT NOT NULL, "
        "start_line INTEGER NOT NULL CHECK (start_line > 0), "
        "start_column INTEGER NOT NULL CHECK (start_column > 0), "
        "end_line INTEGER NOT NULL CHECK (end_line > 0), "
        "end_column INTEGER NOT NULL CHECK (end_column > 0), "
        "hierarchy TEXT NOT NULL, detail TEXT NOT NULL, subject_json TEXT NOT NULL, "
        "collector_record_type TEXT NOT NULL, collector_native_key TEXT NOT NULL, "
        "collector_extra_json TEXT, "
        "disposition_kind TEXT NOT NULL CHECK (disposition_kind IN ('eligible', 'waived', 'unscored')), "
        "disposition_extra_json TEXT) STRICT"
    ),
    "point_hits": (
        "CREATE TABLE point_hits ("
        "ordinal INTEGER NOT NULL REFERENCES points(ordinal), "
        "run_id TEXT NOT NULL REFERENCES runs(run_id), "
        "hits INTEGER NOT NULL CHECK (hits > 0), "
        "PRIMARY KEY (ordinal, run_id)) WITHOUT ROWID, STRICT"
    ),
    "point_waivers": (
        "CREATE TABLE point_waivers ("
        "ordinal INTEGER PRIMARY KEY REFERENCES points(ordinal), "
        "waiver_file TEXT NOT NULL, waiver_fingerprint TEXT NOT NULL, "
        "reason TEXT, justification TEXT, provenance_json TEXT, extra_json TEXT) WITHOUT ROWID, STRICT"
    ),
    "findings": (
        "CREATE TABLE findings ("
        "seq INTEGER PRIMARY KEY, severity TEXT NOT NULL, code TEXT NOT NULL, "
        "pointer TEXT NOT NULL, message TEXT NOT NULL) STRICT"
    ),
    "zero_point_sources": (
        "CREATE TABLE zero_point_sources (path TEXT PRIMARY KEY) WITHOUT ROWID, STRICT"
    ),
}
_INDEX_DDL: dict[str, str] = {
    "idx_points_filter": "CREATE INDEX idx_points_filter ON points(disposition_kind, metric, source, ordinal)",
    "idx_points_source_metric": (
        "CREATE INDEX idx_points_source_metric ON points(source, metric, disposition_kind, ordinal)"
    ),
    "idx_points_listing": (
        "CREATE INDEX idx_points_listing ON points(source, start_line, metric, hierarchy, detail, point_id)"
    ),
}
_EXPECTED_DDL: dict[tuple[str, str], str] = {
    **{("table", k): " ".join(v.split()) for k, v in _TABLE_DDL.items()},
    **{("index", k): " ".join(v.split()) for k, v in _INDEX_DDL.items()},
}
_POINT_SELECT = (
    "SELECT p.ordinal, p.point_id, p.metric, p.source, p.start_line, p.start_column, "
    "p.end_line, p.end_column, p.hierarchy, p.subject_json, p.collector_record_type, "
    "p.collector_native_key, p.collector_extra_json, p.disposition_kind, p.disposition_extra_json, "
    "w.waiver_file, w.waiver_fingerprint, w.reason, w.provenance_json, w.extra_json "
    "FROM points p LEFT JOIN point_waivers w ON w.ordinal = p.ordinal"
)

_ExcType: TypeAlias = type[BaseException] | None
_Exc: TypeAlias = BaseException | None
_Tb: TypeAlias = TracebackType | None
_OverviewCache: TypeAlias = tuple[
    Mapping[str, int], Mapping[str, int], tuple[tuple[str, int], ...]
]


@dataclass(frozen=True)
class CoverageSqliteReference:
    """Persisted identity of one ``coverage.sqlite`` point store."""

    path: str
    schema: str
    sha256: str
    bytes: int
    point_count: int


def _reject_non_finite_json(token: str) -> NoReturn:
    raise ValueError(f"Non-finite JSON constant: {token}")


def _dump_json(value: Mapping[str, object]) -> str:
    return SQLITE_TEXT_JSON.encode(coverage_mapping_document(value)).decode("utf-8")


def _load_json_dict(raw: str) -> dict[str, object]:
    try:
        parsed: object = json.loads(raw, parse_constant=_reject_non_finite_json)
        return dict(require_dict(parsed))
    except (ValueError, BoundaryError) as exc:
        raise CoverageRecordStoreError(
            "COV_POINT_FORMAT", f"Malformed SQLite JSON column: {exc}"
        ) from exc


def _load_extra_dict(raw: str, reserved: frozenset[str]) -> dict[str, object]:
    extra = _load_json_dict(raw)
    if reserved.intersection(extra):
        raise CoverageRecordStoreError(
            "COV_POINT_FORMAT", "SQLite extra JSON column collides with authoritative column"
        )
    return extra


def _canonical_path(path: Path) -> Path:
    try:
        resolved = canonical_project_alias_path(path.absolute())
    except ValueError as exc:
        raise CoverageRecordStoreError("COV_PATH_UNSAFE", str(exc)) from exc
    if report_link_ancestor(resolved) is not None:
        raise CoverageRecordStoreError(
            "COV_PATH_UNSAFE", f"Coverage Record path contains a link: {path}"
        )
    return resolved


def _open_regular(path: Path) -> int:
    try:
        return open_regular_nofollow(path)
    except OSError as exc:
        raise CoverageRecordStoreError(
            "COV_PATH_UNSAFE", f"Cannot open retained regular file: {path}"
        ) from exc


def _pack_waiver(ordinal: int, disp: Mapping[str, object]) -> tuple[object, ...]:
    w_file, w_fp = require_str(disp, "waiver_file"), require_str(disp, "waiver_fingerprint")
    reason = disp.get("reason") if isinstance(disp.get("reason"), str) else None
    prov = disp.get("provenance")
    prov_json = _dump_json(prov) if isinstance(prov, Mapping) else None
    just = (
        prov.get("justification")
        if isinstance(prov, Mapping) and isinstance(prov.get("justification"), str)
        else None
    )
    extra = {
        k: v
        for k, v in disp.items()
        if k not in {"kind", "waiver_file", "waiver_fingerprint"}
        and not (k == "reason" and isinstance(v, str))
        and not (k == "provenance" and isinstance(v, Mapping))
    }
    return (ordinal, w_file, w_fp, reason, just, prov_json, _dump_json(extra) if extra else None)


def _require_positive_sqlite_int(value: object, *, field: str) -> int:
    n = require_int(value, field=field)
    if n <= 0 or n > _MAX_SQLITE_INT:
        raise BoundaryError(f"{field} must be between 1 and {_MAX_SQLITE_INT}")
    return n


def _pack_one_point(
    ordinal: int, pt: CoveragePoint
) -> tuple[tuple[object, ...], tuple[object, ...] | None, list[tuple[int, str, int]]]:
    loc = pt.identity.location
    start, end = (
        require_dict(loc.get("start"), field="start"),
        require_dict(loc.get("end"), field="end"),
    )
    sl = _require_positive_sqlite_int(start.get("line"), field="start.line")
    sc = _require_positive_sqlite_int(start.get("column"), field="start.column")
    el = _require_positive_sqlite_int(end.get("line"), field="end.line")
    ec = _require_positive_sqlite_int(end.get("column"), field="end.column")
    subject = freeze_coverage_mapping(pt.identity.subject)
    if not subject:
        raise BoundaryError("subject must be non-empty")
    detail = str(next(iter(subject.values()))) or "-"
    col = pt.identity.collector
    col_extra = {k: v for k, v in col.items() if k not in {"record_type", "native_key"}}
    kind = require_str(pt.disposition, "kind")
    waiver = _pack_waiver(ordinal, pt.disposition) if kind == "waived" else None
    extra = {k: v for k, v in pt.disposition.items() if k != "kind"} if kind != "waived" else {}
    row: tuple[object, ...] = (
        ordinal,
        pt.id,
        pt.identity.metric,
        pt.identity.source,
        sl,
        sc,
        el,
        ec,
        pt.identity.hierarchy,
        detail,
        _dump_json(subject),
        require_str(col, "record_type"),
        require_str(col, "native_key"),
        _dump_json(col_extra) if col_extra else None,
        kind,
        _dump_json(extra) if extra else None,
    )
    hits = [
        (ordinal, run_id, _require_positive_sqlite_int(count, field="hits"))
        for run_id, count in sorted(pt.hits_by_run.items())
    ]
    return row, waiver, hits


def _pack_point_rows(
    points: Sequence[CoveragePoint],
) -> tuple[list[tuple[object, ...]], list[tuple[int, str, int]], list[tuple[object, ...]]]:
    pt_rows: list[tuple[object, ...]] = []
    hit_rows: list[tuple[int, str, int]] = []
    waiver_rows: list[tuple[object, ...]] = []
    for ordinal, pt in enumerate(sorted(points, key=lambda p: p.id), start=1):
        row, waiver, hits = _pack_one_point(ordinal, pt)
        pt_rows.append(row)
        hit_rows.extend(hits)
        if waiver is not None:
            waiver_rows.append(waiver)
    return pt_rows, hit_rows, waiver_rows


def _build_sqlite_file(staged: Path, record: CoverageRecord) -> None:
    pt_rows, hit_rows, waiver_rows = _pack_point_rows(record.points)
    conn = sqlite3.connect(staged)
    try:
        conn.execute(f"PRAGMA application_id = {SQLITE_APPLICATION_ID}")
        conn.execute(f"PRAGMA user_version = {SQLITE_SCHEMA_VERSION}")
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            for ddl in _TABLE_DDL.values():
                conn.execute(ddl)
            meta = [
                ("schema", SQLITE_POINT_STORE_SCHEMA),
                ("coverage_record_id", record.coverage_record_id),
                ("target_identity", record.target.identity),
                ("target_selector", record.target.selector),
                ("point_count", str(len(pt_rows))),
            ]
            conn.executemany("INSERT INTO meta VALUES (?, ?)", meta)
            conn.executemany("INSERT INTO runs VALUES (?)", [(r.id,) for r in record.runs])
            conn.executemany(f"INSERT INTO points VALUES ({','.join('?' * 16)})", pt_rows)
            conn.executemany("INSERT INTO point_hits VALUES (?, ?, ?)", hit_rows)
            conn.executemany("INSERT INTO point_waivers VALUES (?, ?, ?, ?, ?, ?, ?)", waiver_rows)
            conn.executemany(
                "INSERT INTO findings VALUES (?, ?, ?, ?, ?)",
                [
                    (i, f.severity, f.code, f.pointer, f.message)
                    for i, f in enumerate(record.findings)
                ],
            )
            conn.executemany(
                "INSERT INTO zero_point_sources VALUES (?)",
                [(p,) for p in source_gap_paths(record)],
            )
            for ddl in _INDEX_DDL.values():
                conn.execute(ddl)
    finally:
        conn.close()


def _unlink_with_sidecars(path: Path) -> None:
    path.unlink(missing_ok=True)
    for suffix in _SQLITE_SIDECAR_SUFFIXES:
        path.with_name(f"{path.name}{suffix}").unlink(missing_ok=True)


def _reject_sqlite_sidecars(sqlite_path: Path) -> None:
    for suffix in _SQLITE_SIDECAR_SUFFIXES:
        sidecar = sqlite_path.with_name(f"{sqlite_path.name}{suffix}")
        if os.path.lexists(sidecar):
            raise CoverageRecordStoreError(
                "COV_POINT_FORMAT", f"Unexpected SQLite sidecar file: {sidecar.name}"
            )


def _is_orphan_entry(name: str, *, final_absent: bool) -> bool:
    if name.startswith(f".{SQLITE_POINT_STORE_NAME}.") and (
        name.endswith(STAGED_SUFFIX)
        or any(name.endswith(f"{STAGED_SUFFIX}{s}") for s in _SQLITE_SIDECAR_SUFFIXES)
    ):
        return True
    if name.startswith(".coverage.json.") and (
        name.endswith(".tmp") or name.endswith(STAGED_SUFFIX)
    ):
        return True
    return final_absent and name in {
        f"{SQLITE_POINT_STORE_NAME}{s}" for s in _SQLITE_SIDECAR_SUFFIXES
    }


def cleanup_coverage_record_orphans(target_dir: Path) -> tuple[Path, ...]:
    """Remove orphan staged temporary files and uncommitted SQLite sidecars."""
    dest_dir = _canonical_path(target_dir)
    if not dest_dir.is_dir():
        return ()
    cjson, sqlite_path = dest_dir / "coverage.json", dest_dir / SQLITE_POINT_STORE_NAME
    final_absent = not os.path.lexists(cjson) and not os.path.lexists(sqlite_path)
    removed: list[Path] = []
    with os.scandir(dest_dir) as entries:
        for entry in entries:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            if _is_orphan_entry(entry.name, final_absent=final_absent):
                candidate = Path(entry.path)
                candidate.unlink(missing_ok=True)
                removed.append(candidate)
    if removed:
        fsync_directory(dest_dir)
    return tuple(removed)


def _validate_staged_sqlite(staged: Path, record: CoverageRecord) -> None:
    _reject_sqlite_sidecars(staged)
    try:
        with os.fdopen(_open_regular(staged), "rb") as stream:
            header = stream.read(100)
        if (
            len(header) != 100
            or header[:16] != b"SQLite format 3\x00"
            or header[18:20] != b"\x01\x01"
        ):
            raise CoverageRecordStoreError(
                "COV_POINT_FORMAT", "Staged SQLite file has invalid or non-rollback header"
            )
        conn = sqlite3.connect(f"{staged.as_uri()}?mode=ro&immutable=1", uri=True)
    except CoverageRecordStoreError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise CoverageRecordStoreError(
            "COV_POINT_FORMAT", f"Staged SQLite validation failed: {exc}"
        ) from exc
    staged_ref = CoverageSqliteReference(
        SQLITE_POINT_STORE_NAME, SQLITE_POINT_STORE_SCHEMA, "", 0, len(record.points)
    )
    try:
        _validate_sqlite_structure(conn, record, staged_ref, staged)
    except sqlite3.Error as exc:
        raise CoverageRecordStoreError(
            "COV_POINT_FORMAT", f"Staged SQLite validation failed: {exc}"
        ) from exc
    finally:
        conn.close()


def write_coverage_sqlite(path: Path, coverage_record: CoverageRecord) -> CoverageSqliteReference:
    """Write a closed, immutable ``coverage.sqlite`` point store atomically without overwriting."""
    dest = _canonical_path(path)
    if os.path.lexists(dest):
        raise CoverageRecordStoreError("Coverage Record publication cannot replace evidence")
    _reject_sqlite_sidecars(dest)
    make_directories(dest.parent)
    staged = dest.parent / f".{dest.name}.{secrets.token_hex(8)}{STAGED_SUFFIX}"
    linked = False
    try:
        try:
            _build_sqlite_file(staged, coverage_record)
        except (sqlite3.Error, BoundaryError, ValueError, TypeError, OverflowError) as exc:
            raise CoverageRecordStoreError("COV_POINT_FORMAT", str(exc)) from exc
        if os.name == "posix":
            staged.chmod(0o600)
        durable_in_place(staged)
        _validate_staged_sqlite(staged, coverage_record)
        digest, size = file_sha256_and_size(staged)
        try:
            os.link(staged, dest)
            linked = True
        except FileExistsError as exc:
            raise CoverageRecordStoreError(
                "Coverage Record publication cannot replace evidence"
            ) from exc
        fsync_directory(dest.parent)
    except BaseException:
        if linked:
            _unlink_with_sidecars(dest)
        raise
    finally:
        _unlink_with_sidecars(staged)
    return CoverageSqliteReference(
        SQLITE_POINT_STORE_NAME,
        SQLITE_POINT_STORE_SCHEMA,
        f"sha256:{digest}",
        size,
        len(coverage_record.points),
    )


def _rollup_doc(rollup: CoverageRollup) -> dict[str, object]:
    return {
        "metric": rollup.metric,
        "semantics": rollup.semantics,
        "total_points": rollup.total_points,
        "eligible_points": rollup.eligible_points,
        "covered_points": rollup.covered_points,
        "waived_points": rollup.waived_points,
        "percent": rollup.percent,
    }


def _sqlite_manifest(record: CoverageRecord, ref: CoverageSqliteReference) -> dict[str, object]:
    doc = encode_coverage_record(record)
    doc["$schema"] = COVERAGE_RECORD_SCHEMA
    del doc["points"]
    doc["point_store"] = {
        "$schema": ref.schema,
        "path": ref.path,
        "encoding": "sqlite3",
        "sha256": ref.sha256,
        "bytes": ref.bytes,
        "point_count": ref.point_count,
    }
    status = record.collection.get("status")
    scoring: dict[str, object] = (
        {"status": "valid", "reason": None}
        if status == "complete"
        else {"status": "invalid", "reason": status}
    )
    doc["scoring"] = scoring
    doc["source_rollups"] = [
        {"source": item.source, "rollups": [_rollup_doc(r) for r in item.rollups]}
        for item in (
            derive_coverage_source_rollups(record.points) if scoring["status"] == "valid" else ()
        )
    ]
    return doc


def publish_coverage_sqlite_record(
    target_dir: Path, coverage_record: CoverageRecord, *, max_manifest_bytes: int | None = None
) -> CoverageRecordPaths:
    """Publish an additive ``coverage.sqlite`` + ``coverage.json`` Coverage Record atomically."""
    limit = MAX_MANIFEST_BYTES if max_manifest_bytes is None else max_manifest_bytes
    dest_dir = _canonical_path(target_dir)
    make_directories(dest_dir)
    cjson, sqlite_path = dest_dir / "coverage.json", dest_dir / SQLITE_POINT_STORE_NAME
    if os.path.lexists(cjson) or os.path.lexists(sqlite_path):
        raise CoverageRecordStoreError("Coverage Record publication cannot replace evidence")
    cleanup_coverage_record_orphans(dest_dir)
    _reject_sqlite_sidecars(sqlite_path)
    ref = write_coverage_sqlite(sqlite_path, coverage_record)
    try:
        manifest_bytes = MANIFEST_JSON.encode(_sqlite_manifest(coverage_record, ref))
        if len(manifest_bytes) > limit:
            raise CoverageRecordStoreError(
                "COV_MANIFEST_LIMIT", "Coverage Record manifest exceeds its size limit"
            )
        atomic_write_once(cjson, manifest_bytes)
    finally:
        if not cjson.exists():
            _unlink_with_sidecars(sqlite_path)
            fsync_directory(dest_dir)
    return CoverageRecordPaths(cjson, sqlite_path)


def _unsupported_schema_error(path: Path, detail: str) -> CoverageRecordStoreError:
    return CoverageRecordStoreError(
        "COV_SCHEMA_VERSION_UNSUPPORTED",
        f"{detail}; delete the Coverage Record directory {path.parent} "
        "or recollect coverage with this Booley version",
    )


def _decode_sqlite_ref(value: object, path: Path) -> CoverageSqliteReference:
    ps = require_dict(value, field="point_store")
    ps_schema = ps.get("$schema")
    if ps_schema != SQLITE_POINT_STORE_SCHEMA:
        if (
            isinstance(ps_schema, str)
            or ps.get("path") == "coverage-points.jsonl.gz"
            or ps.get("encoding") == "jsonl+gzip"
        ):
            raise _unsupported_schema_error(
                path, f"Unsupported Coverage Record point store schema {ps_schema!r}"
            )
        raise CoverageRecordStoreError(
            "COV_MANIFEST_FORMAT",
            f"Coverage Record point store is not {SQLITE_POINT_STORE_SCHEMA}",
        )
    ps_path = require_str(ps, "path")
    encoding = require_str(ps, "encoding")
    sha256 = require_sha256_digest(ps.get("sha256"), field="sha256")
    size = require_int(ps.get("bytes"), field="bytes")
    count = require_int(ps.get("point_count"), field="point_count")
    if ps_path != SQLITE_POINT_STORE_NAME or encoding != "sqlite3" or size < 0 or count < 0:
        raise CoverageRecordStoreError(
            "COV_MANIFEST_FORMAT", "Malformed SQLite point_store reference"
        )
    return CoverageSqliteReference(ps_path, SQLITE_POINT_STORE_SCHEMA, sha256, size, count)


def _check_retired_schema(path: Path, schema: object) -> None:
    from booley.flows.sim.record.codec import (
        UnsupportedSimulationRecordFormatError,
        raise_if_retired_schema,
    )

    try:
        raise_if_retired_schema(schema)
    except UnsupportedSimulationRecordFormatError as exc:
        parents = path.parents
        inv = next(
            (
                parents[d + 1]
                for d in (1, 7)
                if len(parents) > d + 1 and parents[d].name == "targets"
            ),
            None,
        )
        raise (exc if inv is None else exc.located(inv)) from None


def _read_manifest_bytes(path: Path, *, max_manifest_bytes: int | None = None) -> bytes:
    limit = MAX_MANIFEST_BYTES if max_manifest_bytes is None else max_manifest_bytes
    try:
        with os.fdopen(_open_regular(path), "rb") as stream:
            raw = stream.read(limit + 1)
    except OSError as exc:
        raise CoverageRecordStoreError(
            "COV_PATH_UNSAFE", f"Cannot read Coverage Record manifest: {path}"
        ) from exc
    if len(raw) > limit:
        raise CoverageRecordStoreError(
            "COV_MANIFEST_LIMIT", "Coverage Record manifest exceeds its size limit"
        )
    return raw


def _validate_manifest_bytes(
    path: Path,
    raw: bytes,
    expected_target: DurableTargetIdentity | None,
    *,
    max_manifest_bytes: int | None = None,
) -> tuple[dict[str, object], CoverageSqliteReference, CoverageRecord]:
    from booley.flows.sim.record.codec import UnsupportedSimulationRecordFormatError

    limit = MAX_MANIFEST_BYTES if max_manifest_bytes is None else max_manifest_bytes
    if len(raw) > limit:
        raise CoverageRecordStoreError(
            "COV_MANIFEST_LIMIT", "Coverage Record manifest exceeds its size limit"
        )
    try:
        parsed: object = json.loads(raw, parse_constant=_reject_non_finite_json)
        doc = dict(require_dict(parsed))
        schema = doc.get("$schema")
        _check_retired_schema(path, schema)
        if schema != COVERAGE_RECORD_SCHEMA:
            raise _unsupported_schema_error(path, f"Unsupported schema: {schema}")
        if set(doc) != _MANIFEST_FIELDS:
            raise CoverageRecordStoreError(
                "COV_MANIFEST_FORMAT", "Malformed Coverage Record manifest"
            )
        ref = _decode_sqlite_ref(doc["point_store"], path)
        target = (
            DurableTargetIdentity(
                require_str(require_dict(doc.get("target"), field="target"), "identity")
            )
            if expected_target is None
            else expected_target
        )
        return doc, ref, decode_manifest(doc, [], target)
    except (
        CoverageRecordValidationError,
        CoverageRecordStoreError,
        UnsupportedSimulationRecordFormatError,
    ):
        raise
    except (ValueError, UnicodeError, BoundaryError) as exc:
        raise CoverageRecordStoreError(
            "COV_MANIFEST_FORMAT", f"Cannot load Coverage Record: {exc}"
        ) from exc


def _authenticate_sqlite_file(sqlite_path: Path, ref: CoverageSqliteReference) -> None:
    if report_link_ancestor(sqlite_path) is not None:
        raise CoverageRecordStoreError(
            "COV_PATH_UNSAFE", f"SQLite store path contains a link: {sqlite_path}"
        )
    _reject_sqlite_sidecars(sqlite_path)
    hasher = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(_open_regular(sqlite_path), "rb") as stream:
            header = stream.read(100)
            if (
                len(header) != 100
                or header[:16] != b"SQLite format 3\x00"
                or header[18:20] != b"\x01\x01"
            ):
                raise CoverageRecordStoreError(
                    "COV_POINT_FORMAT", "Invalid or non-rollback SQLite header"
                )
            hasher.update(header)
            size = len(header)
            while chunk := stream.read(1024 * 1024):
                hasher.update(chunk)
                size += len(chunk)
    except OSError as exc:
        raise CoverageRecordStoreError(
            "COV_PATH_UNSAFE", f"Cannot read SQLite point store: {sqlite_path}"
        ) from exc
    if f"sha256:{hasher.hexdigest()}" != ref.sha256 or size != ref.bytes:
        raise CoverageRecordStoreError(
            "COV_POINT_FORMAT", "SQLite point store digest or size mismatch"
        )


def _validate_sqlite_structure(
    conn: sqlite3.Connection, record: CoverageRecord, ref: CoverageSqliteReference, path: Path
) -> None:
    conn.execute("PRAGMA query_only = ON")
    if conn.execute("PRAGMA application_id").fetchone() != (SQLITE_APPLICATION_ID,):
        raise CoverageRecordStoreError("COV_POINT_FORMAT", "Unexpected SQLite application_id")
    if conn.execute("PRAGMA user_version").fetchone() != (SQLITE_SCHEMA_VERSION,):
        raise _unsupported_schema_error(path, "Unsupported SQLite user_version")
    actual_ddl = {
        (t, n): " ".join(s.split())
        for t, n, s in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
        )
    }
    if actual_ddl != _EXPECTED_DDL:
        raise CoverageRecordStoreError(
            "COV_POINT_FORMAT", "SQLite schema does not match closed contract"
        )
    if conn.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]:
        raise CoverageRecordStoreError("COV_POINT_FORMAT", "SQLite integrity_check failed")
    if conn.execute("PRAGMA foreign_key_check").fetchall():
        raise CoverageRecordStoreError("COV_POINT_FORMAT", "SQLite foreign_key_check failed")
    meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    if meta.get("schema") != SQLITE_POINT_STORE_SCHEMA:
        raise _unsupported_schema_error(path, "SQLite meta schema mismatch")
    expected_meta = {
        "schema": SQLITE_POINT_STORE_SCHEMA,
        "coverage_record_id": record.coverage_record_id,
        "target_identity": record.target.identity,
        "target_selector": record.target.selector,
        "point_count": str(ref.point_count),
    }
    if meta != expected_meta:
        raise CoverageRecordStoreError("COV_POINT_FORMAT", "SQLite meta identity mismatch")


def _validate_waiver_integrity(conn: sqlite3.Connection) -> None:
    if conn.execute(
        "SELECT 1 FROM points p LEFT JOIN point_waivers w ON w.ordinal = p.ordinal "
        "WHERE p.disposition_kind = 'waived' AND w.ordinal IS NULL LIMIT 1"
    ).fetchone():
        raise CoverageRecordValidationError(
            (
                CoverageFinding(
                    "error",
                    "COV_WAIVER_REFERENCE_INCOMPLETE",
                    "/points",
                    "Waived point missing waiver row.",
                ),
            )
        )
    if conn.execute(
        "SELECT 1 FROM points p JOIN point_waivers w ON w.ordinal = p.ordinal "
        "WHERE p.disposition_kind != 'waived' LIMIT 1"
    ).fetchone():
        raise CoverageRecordStoreError(
            "COV_POINT_FORMAT", "Orphan point_waivers row on non-waived point"
        )
    if conn.execute(
        "SELECT 1 FROM points WHERE disposition_kind = 'waived' "
        "AND disposition_extra_json IS NOT NULL LIMIT 1"
    ).fetchone():
        raise CoverageRecordStoreError(
            "COV_POINT_FORMAT", "Waived point carries disposition_extra_json"
        )


def _validate_sqlite_contents(
    conn: sqlite3.Connection, record: CoverageRecord, ref: CoverageSqliteReference
) -> None:
    row = conn.execute("SELECT COUNT(*), MIN(ordinal), MAX(ordinal) FROM points").fetchone()
    assert row is not None
    cnt, min_o, max_o = row
    if cnt != ref.point_count or (cnt > 0 and (min_o != 1 or max_o != cnt)):
        raise CoverageRecordStoreError("COV_POINT_FORMAT", "SQLite points ordinal range mismatch")
    non_mono = conn.execute(
        "SELECT 1 FROM (SELECT point_id, LAG(point_id) OVER (ORDER BY ordinal) AS prev FROM points) "
        "WHERE prev IS NOT NULL AND prev >= point_id LIMIT 1"
    ).fetchone()
    if non_mono is not None:
        raise CoverageRecordStoreError(
            "COV_POINT_FORMAT", "SQLite point_id order is not strictly increasing"
        )
    if {r[0] for r in conn.execute("SELECT run_id FROM runs")} != {r.id for r in record.runs}:
        raise CoverageRecordStoreError("COV_POINT_FORMAT", "SQLite runs mismatch manifest")
    expected_f = [
        (i, f.severity, f.code, f.pointer, f.message) for i, f in enumerate(record.findings)
    ]
    if (
        conn.execute(
            "SELECT seq, severity, code, pointer, message FROM findings ORDER BY seq"
        ).fetchall()
        != expected_f
    ):
        raise CoverageRecordStoreError("COV_POINT_FORMAT", "SQLite findings mismatch manifest")
    if [r[0] for r in conn.execute("SELECT path FROM zero_point_sources ORDER BY path")] != list(
        source_gap_paths(record)
    ):
        raise CoverageRecordStoreError(
            "COV_POINT_FORMAT", "SQLite zero_point_sources mismatch manifest"
        )
    _validate_waiver_integrity(conn)
    _validate_point_semantics(conn, record)


def _validate_point_semantics(conn: sqlite3.Connection, record: CoverageRecord) -> None:
    reported = {c.record_class for c in record.collector.capabilities if c.status == "reported"}
    rtl_list = record.source_closure["rtl"]
    assert isinstance(rtl_list, tuple)
    rtl = {str(item["path"]) for item in rtl_list if isinstance(item, Mapping)}
    findings: list[CoverageFinding] = []
    for metric, kind, source in conn.execute(
        "SELECT DISTINCT metric, disposition_kind, source FROM points"
    ):
        if metric not in reported:
            findings.append(
                CoverageFinding(
                    "error",
                    "COV_POINT_CAPABILITY_MISSING",
                    "/points",
                    f"Unreported metric {metric}",
                )
            )
        if metric not in SCORED_METRICS and kind != "unscored":
            findings.append(
                CoverageFinding(
                    "error", "COV_REPORTED_ONLY_POINT_SCORED", "/points", f"Scored {metric}"
                )
            )
        if kind in {"eligible", "waived"} and source not in rtl:
            findings.append(
                CoverageFinding(
                    "error", "COV_SCORED_POINT_OUTSIDE_RTL", "/points", f"Outside RTL: {source}"
                )
            )
    if findings:
        raise CoverageRecordValidationError(tuple(findings))


def _derive_rollups_and_rescore(
    conn: sqlite3.Connection, record: CoverageRecord
) -> CoverageRecord:
    rollups: tuple[CoverageRollup, ...] = ()
    if record.collection["status"] == "complete":
        stats: dict[str, list[int]] = {}
        for metric, kind, cov, cnt in conn.execute(
            "SELECT p.metric, p.disposition_kind, "
            "EXISTS (SELECT 1 FROM point_hits h WHERE h.ordinal = p.ordinal) AS cov, COUNT(*) "
            "FROM points p GROUP BY p.metric, p.disposition_kind, cov"
        ):
            bucket = stats.setdefault(metric, [0, 0, 0, 0])
            bucket[0] += cnt
            if kind == "eligible":
                bucket[1] += cnt
                if cov:
                    bucket[2] += cnt
            elif kind == "waived":
                bucket[3] += cnt
        rollups = tuple(
            CoverageRollup(
                m, coverage_metric_semantics(m), t, e, c, w, round(c * 100 / e, 2) if e else None
            )
            for m in _ROLLUP_METRICS
            if (b := stats.get(m)) is not None
            for t, e, c, w in (b,)
        )
    record = replace(record, rollups=rollups)
    if record.evaluation["status"] not in {"pass", "fail"}:
        return record
    try:
        criterion = criterion_from_evaluation(record)
    except StoredEvaluationError as exc:
        raise CoverageRecordValidationError((EVALUATION_MISMATCH,)) from exc
    score = score_thresholds(rollups, criterion.thresholds)
    if score.empty:
        raise CoverageRecordValidationError((EVALUATION_MISMATCH,))
    evaluation = {**record.evaluation, "status": score.status, "metrics": list(score.metrics)}
    return replace(record, evaluation=freeze_coverage_mapping(evaluation))


def _hydrate_one_point(r: tuple[object, ...], hits: dict[str, int]) -> IndexedCoveragePoint:
    ord_id, pid, metric, src, sl, sc, el, ec, hier, subj_j = r[:10]
    rec_t, nat_k, col_ex, d_kind, d_ex, w_f, w_fp, w_r, w_p, w_ex = r[10:]
    assert isinstance(ord_id, int) and isinstance(pid, str) and isinstance(metric, str)
    assert isinstance(src, str) and isinstance(hier, str) and isinstance(subj_j, str)
    subject = _load_json_dict(subj_j)
    if not subject:
        raise CoverageRecordStoreError("COV_POINT_FORMAT", "Empty SQLite subject_json")
    col: dict[str, object] = {"record_type": rec_t, "native_key": nat_k}
    if isinstance(col_ex, str):
        col.update(_load_extra_dict(col_ex, frozenset({"record_type", "native_key"})))
    disp: dict[str, object] = {"kind": d_kind}
    if d_kind == "waived":
        disp["waiver_file"], disp["waiver_fingerprint"] = w_f, w_fp
        reserved = {"kind", "waiver_file", "waiver_fingerprint"}
        if isinstance(w_r, str):
            disp["reason"] = w_r
            reserved.add("reason")
        if isinstance(w_p, str):
            disp["provenance"] = _load_json_dict(w_p)
            reserved.add("provenance")
        if isinstance(w_ex, str):
            disp.update(_load_extra_dict(w_ex, frozenset(reserved)))
    elif isinstance(d_ex, str):
        disp.update(_load_extra_dict(d_ex, frozenset({"kind"})))
    loc = {"source": src, "start": {"line": sl, "column": sc}, "end": {"line": el, "column": ec}}
    ident = CoveragePointIdentity(
        metric,
        freeze_coverage_mapping(loc),
        hier,
        freeze_coverage_mapping(subject),
        freeze_coverage_mapping(col),
    )
    return IndexedCoveragePoint(
        ord_id, CoveragePoint(pid, ident, MappingProxyType(hits), freeze_coverage_mapping(disp))
    )


def _hydrate_points(
    conn: sqlite3.Connection, rows: Sequence[tuple[object, ...]]
) -> tuple[IndexedCoveragePoint, ...]:
    if not rows:
        return ()
    ordinals = [int(str(r[0])) for r in rows]
    hits_by_ord: dict[int, dict[str, int]] = {o: {} for o in ordinals}
    ph = ",".join("?" * len(ordinals))
    try:
        for ord_id, run_id, hits in conn.execute(
            f"SELECT ordinal, run_id, hits FROM point_hits WHERE ordinal IN ({ph}) ORDER BY ordinal, run_id",
            ordinals,
        ):
            hits_by_ord[ord_id][run_id] = hits
    except sqlite3.Error as exc:
        raise CoverageRecordStoreError(
            "COV_POINT_FORMAT", f"SQLite point_hits query failed: {exc}"
        ) from exc
    return tuple(_hydrate_one_point(r, hits_by_ord[int(str(r[0]))]) for r in rows)


class SqliteCoveragePointQuery:
    """Bounded Coverage Point query backed by one validated immutable ``coverage.sqlite``."""

    def __init__(self, conn: sqlite3.Connection, metadata: CoverageRecordMetadata) -> None:
        self._conn: sqlite3.Connection | None = conn
        self._metadata = metadata
        self._overview_cache: _OverviewCache | None = None

    @property
    def metadata(self) -> CoverageRecordMetadata:
        return self._metadata

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        self._overview_cache = None

    def __enter__(self) -> Self:
        self._require_open()
        return self

    def __exit__(self, exc_type: _ExcType, exc: _Exc, tb: _Tb) -> None:
        self.close()

    def _require_open(self) -> sqlite3.Connection:
        if self._conn is None:
            raise CoveragePointQueryError("Coverage Point query is closed")
        return self._conn

    def overview(
        self, *, max_source_groups: int = 100, gap_preview: int = 50
    ) -> CoveragePointOverview:
        conn = self._require_open()
        limit = validate_query_int_range(
            max_source_groups, "max_source_groups", 0, _C.max_point_limit
        )
        preview = validate_query_int_range(gap_preview, "gap_preview", 0, _C.max_point_limit)
        if self._overview_cache is None:
            counts = dict(
                conn.execute(
                    "SELECT disposition_kind, COUNT(*) FROM points GROUP BY disposition_kind ORDER BY disposition_kind"
                ).fetchall()
            )
            metrics = dict(
                conn.execute(
                    "SELECT metric, COUNT(*) FROM points p WHERE disposition_kind = 'eligible' "
                    "AND NOT EXISTS (SELECT 1 FROM point_hits h WHERE h.ordinal = p.ordinal) "
                    "GROUP BY metric ORDER BY metric"
                ).fetchall()
            )
            sources = tuple(
                conn.execute(
                    "SELECT source, COUNT(*) AS cnt FROM points p WHERE disposition_kind = 'eligible' "
                    "AND NOT EXISTS (SELECT 1 FROM point_hits h WHERE h.ordinal = p.ordinal) "
                    "GROUP BY source ORDER BY cnt DESC, source ASC"
                ).fetchall()
            )
            self._overview_cache = (MappingProxyType(counts), MappingProxyType(metrics), sources)
        counts_m, metrics_m, all_sources = self._overview_cache
        groups = all_sources[:limit]
        return CoveragePointOverview(
            counts_m,
            metrics_m,
            groups,
            len(all_sources) - len(groups),
            self.zero_point_sources(offset=0, limit=preview),
        )

    def points(
        self,
        *,
        metric: str | None = None,
        source: str | None = None,
        covered: bool | None = None,
        disposition: str | None = None,
        point_ids: Sequence[str] | None = None,
        order: CoveragePointOrder = "id",
        offset: int = 0,
        limit: int = 50,
    ) -> CoveragePointPage:
        conn = self._require_open()
        validate_point_query_filters(metric, source, covered, disposition, order)
        start = validate_query_int_range(offset, "offset", 0)
        page_limit = validate_query_int_range(limit, "limit", 0, _C.max_point_limit)
        built = _points_where_clause(metric, source, covered, disposition, point_ids)
        if built is None:
            return CoveragePointPage(0, (), start, False)
        where, params = built
        cnt_row = conn.execute(f"SELECT COUNT(*) FROM points p{where}", params).fetchone()
        matched = int(cnt_row[0]) if cnt_row is not None else 0
        if page_limit == 0 or start >= matched:
            return CoveragePointPage(matched, (), start, start < matched)
        order_sql = (
            "p.ordinal ASC"
            if order == "id"
            else "p.source ASC, p.start_line ASC, p.metric ASC, p.hierarchy ASC, p.detail ASC, p.point_id ASC"
        )
        rows = conn.execute(
            f"{_POINT_SELECT}{where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            [*params, page_limit, start],
        ).fetchall()
        items = _hydrate_points(conn, rows)
        return CoveragePointPage(matched, items, start, (start + len(items)) < matched)

    def source(
        self,
        point_ids: Sequence[str],
        sources: CoverageSourceClosure | None,
        *,
        context_lines: int = 8,
    ) -> CoverageSourceView:
        conn = self._require_open()
        ids = validate_query_point_ids(point_ids, minimum=1, maximum=_C.max_source_points)
        ctx = validate_query_int_range(context_lines, "context_lines", 0, _C.max_context_lines)
        if sources is None:
            return CoverageSourceView("report_only", ())
        if sources.target_identity != self._metadata.target.identity:
            raise CoveragePointQueryError("Verified source closure target identity mismatch")
        uniq = tuple(dict.fromkeys(ids))
        rows = conn.execute(
            f"{_POINT_SELECT} WHERE p.point_id IN ({','.join('?' * len(uniq))})", uniq
        ).fetchall()
        by_id = {item.point.id: item for item in _hydrate_points(conn, rows)}
        excerpts = []
        for pid in ids:
            if (indexed := by_id.get(pid)) is None:
                raise CoveragePointQueryError(f"Unknown Coverage Point: {pid}")
            excerpts.append(build_source_excerpt(indexed, sources, ctx))
        return CoverageSourceView("verified", tuple(excerpts))

    def zero_point_sources(self, *, offset: int = 0, limit: int = 50) -> ZeroPointSourcesPage:
        conn = self._require_open()
        start = validate_query_int_range(offset, "offset", 0)
        page_limit = validate_query_int_range(limit, "limit", 0, _C.max_point_limit)
        cnt_row = conn.execute("SELECT COUNT(*) FROM zero_point_sources").fetchone()
        total = int(cnt_row[0]) if cnt_row is not None else 0
        if page_limit == 0 or start >= total:
            return ZeroPointSourcesPage(total, (), start, start < total)
        paths = tuple(
            r[0]
            for r in conn.execute(
                "SELECT path FROM zero_point_sources ORDER BY path ASC LIMIT ? OFFSET ?",
                (page_limit, start),
            ).fetchall()
        )
        return ZeroPointSourcesPage(total, paths, start, (start + len(paths)) < total)


def _points_where_clause(
    metric: str | None,
    source: str | None,
    covered: bool | None,
    disposition: str | None,
    point_ids: Sequence[str] | None,
) -> tuple[str, list[object]] | None:
    clauses: list[str] = []
    params: list[object] = []
    if point_ids is not None:
        ids = tuple(
            dict.fromkeys(
                validate_query_point_ids(point_ids, minimum=0, maximum=_C.max_point_limit)
            )
        )
        if not ids:
            return None
        clauses.append(f"p.point_id IN ({','.join('?' * len(ids))})")
        params.extend(ids)
    for col, val in (
        ("p.metric", metric),
        ("p.source", source),
        ("p.disposition_kind", disposition),
    ):
        if val is not None:
            clauses.append(f"{col} = ?")
            params.append(val)
    if covered is not None:
        op = "EXISTS" if covered else "NOT EXISTS"
        clauses.append(f"{op} (SELECT 1 FROM point_hits h WHERE h.ordinal = p.ordinal)")
    return (f" WHERE {' AND '.join(clauses)}" if clauses else ""), params


def _build_record_metadata(
    raw: bytes, doc: Mapping[str, object], ref: CoverageSqliteReference, record: CoverageRecord
) -> CoverageRecordMetadata:
    ps_ref = CoveragePointStoreReference(
        ref.path, ref.sha256, ref.bytes, ref.bytes, ref.point_count
    )
    summary = CoverageRecordSummary(
        source_schema=COVERAGE_RECORD_SCHEMA,
        document=freeze_coverage_mapping(
            {
                **doc,
                "rollups": [_rollup_doc(r) for r in record.rollups],
                "evaluation": record.evaluation,
            }
        ),
        manifest_sha256=content_digest(raw),
        point_store=ps_ref,
    )
    return CoverageRecordMetadata(
        record.coverage_record_id,
        record.invocation,
        record.target,
        record.collector,
        record.build,
        record.coverage_window,
        record.fingerprints,
        record.source_closure,
        record.declared_tests,
        record.selected_tests,
        record.runs,
        record.artifacts,
        record.normalization,
        record.rollups,
        record.collection,
        record.findings,
        record.evaluation,
        ref.point_count,
        summary,
    )


def _open_validated_sqlite(
    cjson: Path,
    raw: bytes,
    expected_target: DurableTargetIdentity | None,
    *,
    max_manifest_bytes: int | None = None,
) -> SqliteCoveragePointQuery:
    doc, ref, record = _validate_manifest_bytes(
        cjson, raw, expected_target, max_manifest_bytes=max_manifest_bytes
    )
    sqlite_path = cjson.parent / SQLITE_POINT_STORE_NAME
    _authenticate_sqlite_file(sqlite_path, ref)
    try:
        conn = sqlite3.connect(f"{sqlite_path.as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error as exc:
        raise CoverageRecordStoreError("COV_POINT_FORMAT", f"SQLite open failed: {exc}") from exc
    try:
        try:
            _validate_sqlite_structure(conn, record, ref, cjson)
            _validate_sqlite_contents(conn, record, ref)
            record = _derive_rollups_and_rescore(conn, record)
        except sqlite3.Error as exc:
            raise CoverageRecordStoreError(
                "COV_POINT_FORMAT", f"SQLite validation failed: {exc}"
            ) from exc
        metadata = _build_record_metadata(raw, doc, ref, record)
    except BaseException:
        conn.close()
        raise
    return SqliteCoveragePointQuery(conn, metadata)


def open_coverage_sqlite_query(
    path: Path,
    expected_target: DurableTargetIdentity | None = None,
    *,
    max_manifest_bytes: int | None = None,
) -> SqliteCoveragePointQuery:
    """Validate and open one ``coverage.sqlite`` Coverage Record for bounded queries."""
    cjson = _canonical_path(path)
    raw = _read_manifest_bytes(cjson, max_manifest_bytes=max_manifest_bytes)
    return _open_validated_sqlite(
        cjson, raw, expected_target, max_manifest_bytes=max_manifest_bytes
    )


def open_coverage_sqlite_query_bytes(
    path: Path,
    raw: bytes,
    expected_target: DurableTargetIdentity | None = None,
    *,
    max_manifest_bytes: int | None = None,
) -> SqliteCoveragePointQuery:
    """Validate and open one ``coverage.sqlite`` Coverage Record from authenticated bytes."""
    return _open_validated_sqlite(
        _canonical_path(path), raw, expected_target, max_manifest_bytes=max_manifest_bytes
    )


def hydrate_coverage_sqlite_record(query: SqliteCoveragePointQuery) -> LoadedCoverageRecord:
    """Materialize a full ``LoadedCoverageRecord`` from an open SQLite query."""
    conn = query._require_open()
    meta = query.metadata
    summary = meta.summary
    assert summary is not None
    hits_by_ord: dict[int, dict[str, int]] = {}
    try:
        for ord_id, run_id, hits in conn.execute(
            "SELECT ordinal, run_id, hits FROM point_hits ORDER BY ordinal, run_id"
        ):
            hits_by_ord.setdefault(ord_id, {})[run_id] = hits
        rows = conn.execute(f"{_POINT_SELECT} ORDER BY p.ordinal ASC").fetchall()
    except sqlite3.Error as exc:
        raise CoverageRecordStoreError(
            "COV_POINT_FORMAT", f"SQLite hydration failed: {exc}"
        ) from exc
    points = tuple(_hydrate_one_point(r, hits_by_ord.get(int(str(r[0])), {})).point for r in rows)
    record = CoverageRecord(
        coverage_record_id=meta.coverage_record_id,
        invocation=meta.invocation,
        target=meta.target,
        collector=meta.collector,
        build=meta.build,
        coverage_window=meta.coverage_window,
        fingerprints=meta.fingerprints,
        source_closure=meta.source_closure,
        declared_tests=meta.declared_tests,
        selected_tests=meta.selected_tests,
        runs=meta.runs,
        artifacts=meta.artifacts,
        normalization=meta.normalization,
        points=points,
        rollups=meta.rollups,
        collection=meta.collection,
        findings=meta.findings,
        evaluation=meta.evaluation,
    )
    return LoadedCoverageRecord(summary, record)


def load_coverage_sqlite_record(
    path: Path,
    expected_target: DurableTargetIdentity | None = None,
    *,
    max_manifest_bytes: int | None = None,
) -> LoadedCoverageRecord:
    """Validate, hydrate, and close one ``coverage.sqlite`` Coverage Record."""
    with open_coverage_sqlite_query(
        path, expected_target, max_manifest_bytes=max_manifest_bytes
    ) as query:
        return hydrate_coverage_sqlite_record(query)


def load_coverage_sqlite_record_bytes(
    path: Path,
    raw: bytes,
    expected_target: DurableTargetIdentity | None = None,
    *,
    max_manifest_bytes: int | None = None,
) -> LoadedCoverageRecord:
    """Validate, hydrate, and close one ``coverage.sqlite`` Coverage Record from bytes."""
    with open_coverage_sqlite_query_bytes(
        path, raw, expected_target, max_manifest_bytes=max_manifest_bytes
    ) as query:
        return hydrate_coverage_sqlite_record(query)
