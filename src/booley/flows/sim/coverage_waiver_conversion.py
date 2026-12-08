"""One-time conversion of approval-record waiver files to per-point entries (ADR 0097).

Everything is read and checked before the caller writes anything. An approval is
carried only when its file's recorded whole-file digest matches the RTL file.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from booley.config.coverage_waiver_inputs import (
    CoverageWaiverConfig,
    is_safe_relative_posix,
    is_sha256,
)
from booley.core.atomic_files import atomic_replace_bytes
from booley.core.boundary import BoundaryError, as_str, require_dict, require_str
from booley.core.sharing_retry import unlink_file
from booley.flows.sim.coverage_json import content_digest
from booley.flows.sim.coverage_waiver_entries import (
    ENTRY_SCHEMA,
    point_id_lines,
    source_lines_sha256,
    toml_string,
)
from booley.flows.sim.coverage_waiver_files import (
    SecureFile,
    SecureFileScan,
    SecurePathError,
    SecureTree,
)
from booley.flows.sim.coverage_waivers import CoverageRepositoryRoots


@dataclass(frozen=True)
class DroppedEntry:
    """One approval that was not carried, with what a person needs to author it again."""

    waiver_id: str
    point_id: str
    target: str
    reason: str
    justification: str
    why: str


@dataclass(frozen=True)
class ConvertedFile:
    """What replaces one approval-record file; ``content`` None deletes it."""

    path: str
    content: bytes | None
    carried: int
    dropped: tuple[DroppedEntry, ...]


@dataclass(frozen=True)
class WaiverConversion:
    """Every change to the waiver directory, with paths relative to it."""

    directory: Path
    files: tuple[ConvertedFile, ...]
    proof_files: tuple[str, ...]


class WaiverConversionError(ValueError):
    """Why nothing may be converted."""

    def __init__(self, problems: tuple[str, ...]) -> None:
        self.problems = problems
        super().__init__("; ".join(problems))


@dataclass(frozen=True)
class _ApprovalFile:
    path: str
    source: str
    source_sha256: str
    records: tuple[Mapping[str, object], ...]


_APPROVAL_DOCUMENT_FIELDS = frozenset({"schema", "source", "source_sha256", "approval"})
_APPROVAL_RECORD_FIELDS = frozenset(
    {
        "id",
        "target",
        "point_id",
        "reason",
        "justification",
        "approved_by",
        "approved_at",
        "approval_ref",
        "proof",
    }
)
_REQUIRED_APPROVAL_RECORD_FIELDS = _APPROVAL_RECORD_FIELDS - {"proof"}


def _approval_records(document: Mapping[str, object]) -> list[object] | None:
    """The approvals of a well-shaped approval-record document, or None."""
    if document.get("schema") != "booley.coverage-waivers/v1":
        return None
    if set(document) != _APPROVAL_DOCUMENT_FIELDS:
        return None
    if not is_safe_relative_posix(document.get("source")):
        return None
    if not is_sha256(document.get("source_sha256")):
        return None
    approvals = document.get("approval")
    if not isinstance(approvals, list) or not approvals:
        return None
    return approvals


def _record_problem(record: Mapping[str, object]) -> str | None:
    unknown = sorted(set(record) - _APPROVAL_RECORD_FIELDS)
    if unknown:
        return f"has unknown fields: {', '.join(unknown)}"
    incomplete = sorted(f for f in _REQUIRED_APPROVAL_RECORD_FIELDS if not as_str(record.get(f)))
    if incomplete:
        return f"needs a non-empty string for: {', '.join(incomplete)}"
    if record["reason"] not in ("excluded", "unreachable"):
        return "reason must be excluded or unreachable"
    return None


def _checked_records(
    path: str, approvals: list[object]
) -> tuple[list[Mapping[str, object]], list[str]]:
    records: list[Mapping[str, object]] = []
    problems: list[str] = []
    scopes: set[tuple[object, object]] = set()
    for index, item in enumerate(approvals):
        try:
            record = require_dict(item, field="approval")
        except BoundaryError:
            problems.append(f"{path}: approval {index} must be a table")
            continue
        problem = _record_problem(record)
        if problem is None:
            scope = (record["point_id"], record["target"])
            if scope in scopes:
                problem = "repeats the point id and Target of an earlier approval"
            scopes.add(scope)
        if problem is not None:
            problems.append(f"{path}: approval {index} {problem}")
        records.append(record)
    return records, problems


def _read_approval_file(file: SecureFile) -> tuple[_ApprovalFile | None, list[str]]:
    """The approval records of one ``.toml`` file; None without problems when already v2."""
    path = file.relative_path
    try:
        document = tomllib.loads(file.raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return None, [f"{path}: not valid TOML: {exc}"]
    if as_str(document.get("schema")) == ENTRY_SCHEMA:
        return None, []
    approvals = _approval_records(document)
    if approvals is None:
        return None, [f"{path}: not a v2 or well-shaped approval-record waiver file"]
    source = require_str(document, "source")
    if path != f"{source}.toml":
        return None, [f"{path}: path does not mirror its source {source}"]
    records, problems = _checked_records(path, approvals)
    digest = require_str(document, "source_sha256")
    return _ApprovalFile(path, source, digest, tuple(records)), problems


def _scan(config: CoverageWaiverConfig, anchor: Path) -> SecureFileScan:
    try:
        with SecureTree(anchor) as tree:
            scan = tree.scan_files(config.directory)
    except SecurePathError as exc:
        message = f"waiver directory {config.directory} ({config.anchor}) is {exc.kind}"
        raise WaiverConversionError((message,)) from exc
    problems = tuple(
        f"{problem.relative_path}: {problem.kind}"
        for problem in scan.problems
        if problem.entry_kind == "directory" or problem.relative_path.endswith(".toml")
    )
    if problems:
        raise WaiverConversionError(problems)
    return scan


def _dropped(record: Mapping[str, object], why: str) -> DroppedEntry:
    return DroppedEntry(
        waiver_id=str(record["id"]),
        point_id=str(record["point_id"]),
        target=str(record["target"]),
        reason=str(record["reason"]),
        justification=str(record["justification"]),
        why=why,
    )


def _entry_table(record: Mapping[str, object], source: str, rtl: bytes) -> str:
    """The v2 table of one record, or raise ValueError saying why it cannot be carried."""
    lines = point_id_lines(record["point_id"])
    if lines is None:
        raise ValueError("point id cannot be decoded")
    point_source, first, last = lines
    if point_source != source:
        raise ValueError("point belongs to another RTL file")
    digest = source_lines_sha256(rtl, first, last)
    if digest is None:
        raise ValueError("point lines are past the end of the RTL file")
    values = {name: str(record[name]) for name in ("point_id", "target", "reason")}
    values |= {"justification": str(record["justification"]), "source_lines_sha256": digest}
    body = "".join(f"{key} = {toml_string(value)}\n" for key, value in values.items())
    return f"\n[[waiver]]\n{body}"


def _convert_file(approval_file: _ApprovalFile, rtl_tree: SecureTree) -> ConvertedFile:
    path, records = approval_file.path, approval_file.records

    def drop_all(why: str) -> ConvertedFile:
        return ConvertedFile(path, None, 0, tuple(_dropped(record, why) for record in records))

    try:
        rtl = rtl_tree.read_file(approval_file.source)
    except SecurePathError as exc:
        return drop_all(f"RTL file is {exc.kind}")
    if content_digest(rtl) != approval_file.source_sha256:
        return drop_all("RTL file changed since approval")
    tables: list[str] = []
    dropped: list[DroppedEntry] = []
    for record in records:
        try:
            tables.append(_entry_table(record, approval_file.source, rtl))
        except ValueError as exc:
            dropped.append(_dropped(record, str(exc)))
    document = f"schema = {toml_string(ENTRY_SCHEMA)}\n" + "".join(tables)
    content = document.encode("utf-8") if tables else None
    return ConvertedFile(path, content, len(tables), tuple(dropped))


def plan_waiver_conversion(
    config: CoverageWaiverConfig, roots: CoverageRepositoryRoots
) -> WaiverConversion:
    """Read the waiver directory and decide every change, writing nothing.

    Raises WaiverConversionError naming every problem of the directory and its files.
    """
    anchor: Path = getattr(roots, config.anchor)
    scan = _scan(config, anchor)
    approval_files: list[_ApprovalFile] = []
    proof_files: list[str] = []
    problems: list[str] = []
    for file in scan.files:
        if not file.relative_path.endswith(".toml"):
            proof_files.append(file.relative_path)
            continue
        approval_file, file_problems = _read_approval_file(file)
        problems.extend(file_problems)
        if approval_file is not None:
            approval_files.append(approval_file)
    if problems:
        raise WaiverConversionError(tuple(problems))
    with SecureTree(roots.rtl_repository) as rtl_tree:
        files = tuple(_convert_file(item, rtl_tree) for item in approval_files)
    return WaiverConversion(anchor / config.directory, files, tuple(proof_files))


def write_converted_file(directory: Path, converted: ConvertedFile) -> None:
    """Replace or delete one approval-record file in a single step."""
    path = directory / converted.path
    if converted.content is None:
        unlink_file(path)
    else:
        atomic_replace_bytes(path, converted.content, keep_mode=True)
