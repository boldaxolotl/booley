"""Per-point coverage waiver files: parsing and source-line digests (ADR 0097)."""

from __future__ import annotations

import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass

from booley.config.coverage_waiver_inputs import is_sha256
from booley.core.boundary import (
    BoundaryError,
    as_str,
    require_dict,
    require_int,
    require_list,
    require_str,
)
from booley.flows.sim.coverage_json import content_digest
from booley.flows.sim.coverage_record import (
    CoverageFinding,
    CoveragePoint,
    decode_coverage_point_id,
)

#: The Feature Flag of the per-point waiver entry format and its digest listings.
WAIVER_ENTRIES_FLAG = "coverage-waivers-v2"
ENTRY_SCHEMA = "booley.coverage-waivers/v2"
_RECORD_SCHEMA = "booley.coverage-waivers/v1"
UNCONVERTED_CODE = "COV_WAIVER_FORMAT_UNCONVERTED"
_REQUIRED_FIELDS = ("point_id", "reason", "justification", "source_lines_sha256")
_ENTRY_FIELDS = frozenset({*_REQUIRED_FIELDS, "target"})


@dataclass(frozen=True)
class WaiverEntry:
    """One waived Coverage Point of the RTL file its waiver file mirrors."""

    point_id: str
    target: str | None
    reason: str
    justification: str
    source_lines_sha256: str
    waiver_file: str
    waiver_fingerprint: str
    source: str
    start_line: int
    end_line: int


def source_lines_sha256(source: bytes, start_line: int, end_line: int) -> str | None:
    """Digest lines *start_line* to *end_line* (1-based, inclusive), or None when absent.

    Each line loses its terminator and the lines are joined with LF. Lines end
    at LF only, as Verilator numbers them.
    """
    lines = source.split(b"\n")
    if source.endswith(b"\n"):
        lines.pop()
    if not 1 <= start_line <= end_line <= len(lines):
        return None
    selected = lines[start_line - 1 : end_line]
    return content_digest(b"\n".join(line.removesuffix(b"\r") for line in selected))


def point_id_lines(point_id: object) -> tuple[str, int, int] | None:
    """The source, first line, and last line a cp1 point id names, or None when malformed."""
    identity = decode_coverage_point_id(point_id)
    if identity is None:
        return None
    location = require_dict(identity.get("location"), field="location")
    start = require_dict(location.get("start"), field="start")
    end = require_dict(location.get("end"), field="end")
    return (
        require_str(location, "source"),
        require_int(start.get("line"), field="line"),
        require_int(end.get("line"), field="line"),
    )


def toml_string(value: str) -> str:
    """Render *value* as a TOML basic string."""
    # A JSON string is a TOML basic string.
    return json.dumps(value, ensure_ascii=False)


def point_source_lines_sha256(point: CoveragePoint, source: bytes) -> str | None:
    """Digest the lines of *point* in the bytes of its source, as a waiver entry names them."""
    start, end = point.identity.location["start"], point.identity.location["end"]
    assert isinstance(start, Mapping) and isinstance(end, Mapping)
    first, last = start["line"], end["line"]
    assert isinstance(first, int) and isinstance(last, int)
    return source_lines_sha256(source, first, last)


def _error(waiver_file: str, code: str, pointer: str, message: str) -> CoverageFinding:
    return CoverageFinding(
        "error", code, f"/files/{waiver_file}{pointer}", f"{waiver_file}: {message}"
    )


def _schema_finding(document: Mapping[str, object], waiver_file: str) -> CoverageFinding | None:
    schema = as_str(document.get("schema"))
    if schema == ENTRY_SCHEMA:
        return None
    if schema == _RECORD_SCHEMA:
        return _error(
            waiver_file,
            UNCONVERTED_CODE,
            "/schema",
            f"{_RECORD_SCHEMA} is not read; convert it with `booley coverage convert-waivers`.",
        )
    return _error(
        waiver_file, "COV_WAIVER_SCHEMA_UNSUPPORTED", "/schema", f"Expected {ENTRY_SCHEMA}."
    )


def _value_findings(
    record: Mapping[str, object], waiver_file: str, pointer: str
) -> list[CoverageFinding]:
    findings: list[CoverageFinding] = []

    def reject(code: str, field: str, message: str) -> None:
        findings.append(_error(waiver_file, code, f"{pointer}/{field}", message))

    if decode_coverage_point_id(record["point_id"]) is None:
        reject("COV_WAIVER_BINDING_NOT_EXACT", "point_id", "Exact cp1 point id required.")
    if record["reason"] not in ("excluded", "unreachable"):
        reject("COV_WAIVER_REASON_INVALID", "reason", "Reason must be excluded or unreachable.")
    if not is_sha256(record["source_lines_sha256"]):
        message = "Source-line digest must be sha256: and lowercase hex."
        reject("COV_WAIVER_LINES_DIGEST_INVALID", "source_lines_sha256", message)
    return findings


def _entry_findings(
    record: Mapping[str, object], waiver_file: str, pointer: str
) -> list[CoverageFinding]:
    findings: list[CoverageFinding] = []
    unknown = sorted(set(record) - _ENTRY_FIELDS)
    if unknown:
        findings.append(
            _error(
                waiver_file,
                "COV_WAIVER_ENTRY_FIELD_UNKNOWN",
                pointer,
                f"Unknown entry field: {', '.join(unknown)}.",
            )
        )
    present = [*_REQUIRED_FIELDS, *(["target"] if "target" in record else [])]
    incomplete = [name for name in present if not as_str(record.get(name))]
    if incomplete:
        findings.append(
            _error(
                waiver_file,
                "COV_WAIVER_ENTRY_INCOMPLETE",
                pointer,
                f"Entry field must be a non-empty string: {', '.join(incomplete)}.",
            )
        )
        return findings
    return [*findings, *_value_findings(record, waiver_file, pointer)]


def _entry(record: Mapping[str, object], waiver_file: str, fingerprint: str) -> WaiverEntry:
    lines = point_id_lines(record["point_id"])
    assert lines is not None
    _source, first, last = lines
    return WaiverEntry(
        point_id=str(record["point_id"]),
        target=as_str(record.get("target")),
        reason=str(record["reason"]),
        justification=str(record["justification"]),
        source_lines_sha256=str(record["source_lines_sha256"]),
        waiver_file=waiver_file,
        waiver_fingerprint=fingerprint,
        source=waiver_file.removesuffix(".toml"),
        start_line=first,
        end_line=last,
    )


def _parse_records(
    records: list[object], waiver_file: str, fingerprint: str
) -> tuple[list[WaiverEntry], list[CoverageFinding]]:
    entries: list[WaiverEntry] = []
    findings: list[CoverageFinding] = []
    scopes: set[tuple[str, str | None]] = set()
    for index, item in enumerate(records):
        pointer = f"/waiver/{index}"
        try:
            record = require_dict(item, field="waiver")
        except BoundaryError:
            findings.append(
                _error(waiver_file, "COV_WAIVER_RECORD_INVALID", pointer, "Entry must be a table.")
            )
            continue
        problems = _entry_findings(record, waiver_file, pointer)
        findings.extend(problems)
        if problems:
            continue
        entry = _entry(record, waiver_file, fingerprint)
        if (entry.point_id, entry.target) in scopes:
            findings.append(
                _error(
                    waiver_file,
                    "COV_WAIVER_BINDING_DUPLICATE",
                    pointer,
                    "Two entries have the same point id and Target scope.",
                )
            )
        scopes.add((entry.point_id, entry.target))
        entries.append(entry)
    return entries, findings


def parse_waiver_entries(
    raw: bytes, waiver_file: str
) -> tuple[tuple[WaiverEntry, ...], tuple[CoverageFinding, ...]]:
    """Parse one waiver file into its entries, or into every file-level error."""
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return (), (_error(waiver_file, "COV_WAIVER_FILE_MALFORMED", "", str(exc)),)
    schema_finding = _schema_finding(document, waiver_file)
    if schema_finding is not None:
        return (), (schema_finding,)
    findings: list[CoverageFinding] = []
    if set(document) - {"schema", "waiver"}:
        findings.append(
            _error(
                waiver_file,
                "COV_WAIVER_FILE_FIELDS_INVALID",
                "",
                "Only schema and [[waiver]] are allowed.",
            )
        )
    try:
        records = require_list(document.get("waiver", []), field="waiver")
    except BoundaryError:
        records = []
        findings.append(
            _error(
                waiver_file,
                "COV_WAIVER_RECORD_INVALID",
                "/waiver",
                "waiver must be an array of tables.",
            )
        )
    entries, record_findings = _parse_records(records, waiver_file, content_digest(raw))
    findings.extend(record_findings)
    return (() if findings else tuple(entries)), tuple(findings)
