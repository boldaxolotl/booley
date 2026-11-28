"""Transactional loading and matching of project-wide approved coverage waivers."""

from __future__ import annotations

import tomllib
from collections.abc import Collection, Container, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast

from booley.config.coverage_waiver_inputs import (
    APPROVAL_DOCUMENT_FIELDS,
    APPROVAL_RECORD_FIELDS,
    PROOF_KINDS,
    REQUIRED_APPROVAL_RECORD_FIELDS,
    CoverageWaiverConfig,
    approval_record_has_required_strings,
    is_safe_relative_posix,
    is_sha256,
    proof_references,
)
from booley.core.boundary import BoundaryError, as_str, require_dict, require_list, require_str
from booley.flows.sim.coverage_json import (
    WAIVER_SET_JSON,
    FrozenJson,
    content_digest,
    freeze_coverage_mapping,
)
from booley.flows.sim.coverage_record import (
    CoverageFinding,
    CoveragePoint,
    CoverageRecord,
    DurableTargetIdentity,
    decode_coverage_point_id,
)
from booley.flows.sim.coverage_waiver_entries import (
    WaiverEntry,
    parse_waiver_entries,
    source_lines_sha256,
)
from booley.flows.sim.coverage_waiver_files import (
    SecureFile,
    SecureFileScan,
    SecurePathError,
    SecurePathProblem,
    SecureTree,
)
from booley.runtime.timefmt import parse_timestamp, rfc3339_from_epoch

_SET_SCHEMA = "booley.approved-waiver-set/v1"
_ENTRY_SET_SCHEMA = "booley.waiver-entry-set/v1"
WAIVER_DIRECTORY_ABSENT_CODE = "COV_WAIVER_DIRECTORY_ABSENT"
WAIVER_ENTRY_STALE_CODE = "COV_WAIVER_ENTRY_STALE"


@dataclass(frozen=True)
class CoverageRepositoryRoots:
    """Repository roots supplied by coverage orchestration."""

    rtl_repository: Path
    project_data_repository: Path


class CoverageWaiverValidationError(ValueError):
    """All stable findings produced while loading one invalid waiver set."""

    def __init__(self, findings: tuple[CoverageFinding, ...]) -> None:
        self.findings = findings
        super().__init__(f"approved waiver set is invalid ({len(findings)} findings)")


def _error(code: str, pointer: str, message: str) -> CoverageFinding:
    return CoverageFinding(severity="error", code=code, pointer=pointer, message=message)


@dataclass(frozen=True)
class ApprovedWaiver:
    """One validated exact point exclusion.

    A per-point entry has no id, and no Target when it applies in every Target.
    """

    target: DurableTargetIdentity | None
    point_id: str
    reason: str
    waiver_id: str | None
    waiver_file: str
    waiver_fingerprint: str
    provenance: Mapping[str, FrozenJson]
    source: str


@dataclass(frozen=True)
class ApprovedWaiverMatch:
    """The waivers to apply, the findings that block, and the warnings about stale entries."""

    waivers: tuple[ApprovedWaiver, ...]
    findings: tuple[CoverageFinding, ...]
    warnings: tuple[CoverageFinding, ...] = ()


@dataclass(frozen=True)
class ApprovedWaiverSet:
    """Immutable project-wide approved waiver input."""

    configuration: Mapping[str, FrozenJson]
    digest: str
    waivers: tuple[ApprovedWaiver, ...]
    advisories: tuple[CoverageFinding, ...] = ()

    def match(self, coverage_record: CoverageRecord) -> ApprovedWaiverMatch:
        """Resolve applicable exact matches transactionally for one Coverage Record."""
        return _match_coverage_record(self.waivers, coverage_record)


@dataclass(frozen=True)
class WaiverEntrySet:
    """Immutable project-wide per-point waiver entries and the RTL bytes they mirror."""

    configuration: Mapping[str, FrozenJson]
    digest: str
    entries: tuple[WaiverEntry, ...]
    sources: Mapping[str, bytes | None]
    advisories: tuple[CoverageFinding, ...] = ()

    def match(self, coverage_record: CoverageRecord) -> ApprovedWaiverMatch:
        """Apply every current entry; warn about each stale one and ignore it."""
        return _match_entries(self, coverage_record)


WaiverSet = ApprovedWaiverSet | WaiverEntrySet


WaivablePointProblem = Literal["missing", "ambiguous", "source", "ineligible"]


def waivable_point_problem(
    matches: Sequence[CoveragePoint], sources: Container[str]
) -> WaivablePointProblem | None:
    """Why the points sharing one requested id cannot be waived, or None.

    *matches* are the Coverage Record points with the requested id. *sources* is the
    accepted RTL sources: one named source for an approval, the Coverage
    Record's whole RTL closure for Coverage Analysis.
    """
    if not matches:
        return "missing"
    if len(matches) > 1:
        return "ambiguous"
    point = matches[0]
    if point.identity.source not in sources:
        return "source"
    if point.disposition.get("kind") != "eligible":
        return "ineligible"
    return None


def _config_findings(config: CoverageWaiverConfig) -> tuple[CoverageFinding, ...]:
    findings: list[CoverageFinding] = []
    if config.anchor not in {"rtl_repository", "project_data_repository"}:
        findings.append(
            _error(
                "COV_WAIVER_ANCHOR_INVALID",
                "/anchor",
                "Anchor must name exactly one supplied repository root.",
            )
        )
    if not is_safe_relative_posix(config.directory):
        findings.append(
            _error(
                "COV_WAIVER_DIRECTORY_UNSAFE",
                "/directory",
                "Directory must be a normalized relative POSIX path without dot segments.",
            )
        )
    return tuple(findings)


def _configured_directory_finding(error: SecurePathError) -> CoverageFinding:
    codes = {
        "missing": "COV_WAIVER_DIRECTORY_MISSING",
        "symlink": "COV_WAIVER_DIRECTORY_SYMLINK",
        "invalid": "COV_WAIVER_DIRECTORY_INVALID",
        "unreadable": "COV_WAIVER_DIRECTORY_UNREADABLE",
    }
    messages = {
        "missing": "Configured approved-waiver directory does not exist.",
        "symlink": "No configured directory component may be a symlink.",
        "invalid": "Configured approved-waiver path must be a directory.",
        "unreadable": "Configured approved-waiver directory is not readable.",
    }
    return _error(codes[error.kind], "/directory", messages[error.kind])


def _read_evidence(
    tree: SecureTree, relative: str, pointer: str, *, label: str
) -> tuple[bytes | None, CoverageFinding | None]:
    try:
        return tree.read_file(relative), None
    except SecurePathError as error:
        code = f"COV_WAIVER_{label}_{error.kind.upper()}"
        noun = "RTL source" if label == "SOURCE" else "Approved proof artifact"
        return None, _error(code, pointer, f"{noun} is {error.kind}.")


def _scan_problem_finding(problem: SecurePathProblem) -> CoverageFinding:
    pointer = f"/files/{problem.relative_path}"
    if problem.kind == "symlink":
        code = (
            "COV_WAIVER_DIRECTORY_SYMLINK"
            if problem.entry_kind == "directory"
            else "COV_WAIVER_FILE_SYMLINK"
        )
        return _error(code, pointer, "Symlinks are forbidden.")
    if problem.entry_kind == "directory":
        code = "COV_WAIVER_DIRECTORY_UNREADABLE"
        return _error(code, pointer, "Approval directory is not safely readable.")
    code = "COV_WAIVER_FILE_INVALID" if problem.kind == "invalid" else "COV_WAIVER_FILE_UNREADABLE"
    return _error(code, pointer, "Approval file is not a safely readable regular file.")


def _point_source(point_id: object) -> str | None:
    identity = decode_coverage_point_id(point_id)
    if identity is None:
        return None
    location = require_dict(identity.get("location"), field="location")
    return require_str(location, "source")


def _timestamp_is_canonical(value: object) -> bool:
    text = as_str(value)
    if text is None:
        return False
    try:
        parsed = parse_timestamp(text)
    except ValueError:
        return False
    return rfc3339_from_epoch(parsed.timestamp()) == text


def _proof_findings(proof: object, pointer: str) -> list[CoverageFinding]:
    try:
        document = require_dict(proof, field="proof")
        kind = require_str(document, "kind")
        reference = require_str(document, "reference")
        fingerprint = require_str(document, "sha256")
    except BoundaryError:
        return [_error("COV_WAIVER_PROOF_INVALID", pointer, "Proof must be a table.")]
    if set(document) != {"kind", "reference", "sha256"}:
        return [_error("COV_WAIVER_PROOF_INVALID", pointer, "Proof fields are closed.")]
    valid = kind in PROOF_KINDS and bool(reference) and is_sha256(fingerprint)
    return [] if valid else [_error("COV_WAIVER_PROOF_INVALID", pointer, "Invalid proof.")]


def _proof_evidence_finding(
    tree: SecureTree, approval_directory: str, record: Mapping[str, object], pointer: str
) -> CoverageFinding | None:
    proof = record.get("proof")
    if record.get("reason") != "unreachable" or _proof_findings(proof, pointer):
        return None
    document = require_dict(proof, field="proof")
    reference = require_str(document, "reference")
    relative = reference.split("#", 1)[0]
    if not is_safe_relative_posix(relative) or relative.endswith(".toml"):
        return _error(
            "COV_WAIVER_PROOF_INVALID", pointer, "Proof reference must be a safe non-TOML path."
        )
    resolved = f"{approval_directory}/{relative}"
    raw, finding = _read_evidence(tree, resolved, pointer, label="PROOF")
    if finding is not None:
        return finding
    assert raw is not None
    if document["sha256"] != content_digest(raw):
        return _error("COV_WAIVER_PROOF_STALE", f"{pointer}/sha256", "Proof bytes changed.")
    return None


def _record_shape_findings(
    record: Mapping[str, object], pointer: str, known_targets: frozenset[str]
) -> list[CoverageFinding]:
    findings: list[CoverageFinding] = []
    unknown = set(record) - APPROVAL_RECORD_FIELDS
    missing = REQUIRED_APPROVAL_RECORD_FIELDS - set(record)
    empty = not approval_record_has_required_strings(record)
    if unknown or missing or empty:
        findings.append(
            _error(
                "COV_WAIVER_RECORD_INCOMPLETE", pointer, "Approval fields are closed and required."
            )
        )
    target = as_str(record.get("target"))
    if target is not None and target not in known_targets:
        findings.append(
            _error("COV_WAIVER_TARGET_UNKNOWN", f"{pointer}/target", "Unknown Target.")
        )
    return findings


def _record_binding_findings(
    record: Mapping[str, object], pointer: str, source: str
) -> list[CoverageFinding]:
    point_source = _point_source(record.get("point_id"))
    if point_source is None:
        return [
            _error(
                "COV_WAIVER_BINDING_NOT_EXACT",
                f"{pointer}/point_id",
                "Exact cp1 point id required.",
            )
        ]
    if point_source != source:
        return [
            _error(
                "COV_WAIVER_POINT_SOURCE_MISMATCH",
                f"{pointer}/point_id",
                "Point source differs from approval source.",
            )
        ]
    return []


def _record_reason_findings(record: Mapping[str, object], pointer: str) -> list[CoverageFinding]:
    reason = record.get("reason")
    proof = record.get("proof")
    if reason not in {"excluded", "unreachable"}:
        return [
            _error(
                "COV_WAIVER_REASON_INVALID",
                f"{pointer}/reason",
                "Reason must be excluded or unreachable.",
            )
        ]
    if reason == "unreachable" and proof is None:
        return [
            _error(
                "COV_WAIVER_PROOF_REQUIRED",
                f"{pointer}/proof",
                "Unreachable approval requires proof.",
            )
        ]
    if reason == "excluded" and proof is not None:
        return [
            _error(
                "COV_WAIVER_PROOF_UNEXPECTED",
                f"{pointer}/proof",
                "Excluded approval cannot carry proof.",
            )
        ]
    return _proof_findings(proof, f"{pointer}/proof") if proof is not None else []


def _record_findings(
    record: object, pointer: str, source: str, known_targets: frozenset[str]
) -> list[CoverageFinding]:
    try:
        document = require_dict(record, field="approval")
    except BoundaryError:
        return [_error("COV_WAIVER_RECORD_INVALID", pointer, "Approval must be a table.")]
    findings = _record_shape_findings(document, pointer, known_targets)
    findings.extend(_record_binding_findings(document, pointer, source))
    if not _timestamp_is_canonical(document.get("approved_at")):
        findings.append(
            _error(
                "COV_WAIVER_APPROVED_AT_INVALID",
                f"{pointer}/approved_at",
                "Canonical UTC RFC 3339 required.",
            )
        )
    findings.extend(_record_reason_findings(document, pointer))
    return findings


def _approval_from_document(
    document: Mapping[str, object], *, source: str, waiver_file: str, waiver_fingerprint: str
) -> ApprovedWaiver:
    provenance = {
        "justification": document["justification"],
        "approved_by": document["approved_by"],
        "approved_at": document["approved_at"],
        "approval_ref": document["approval_ref"],
    }
    if "proof" in document:
        provenance["proof"] = document["proof"]
    return ApprovedWaiver(
        target=DurableTargetIdentity(str(document["target"])),
        point_id=str(document["point_id"]),
        reason=str(document["reason"]),
        waiver_id=str(document["id"]),
        waiver_file=waiver_file,
        waiver_fingerprint=waiver_fingerprint,
        provenance=freeze_coverage_mapping(provenance),
        source=source,
    )


def _document_shape_findings(
    document: Mapping[str, object], pointer: str
) -> list[CoverageFinding]:
    findings: list[CoverageFinding] = []
    if document.get("schema") != "booley.coverage-waivers/v1":
        findings.append(
            _error(
                "COV_WAIVER_SCHEMA_UNSUPPORTED",
                f"{pointer}/schema",
                "Expected booley.coverage-waivers/v1.",
            )
        )
    if set(document) != APPROVAL_DOCUMENT_FIELDS:
        findings.append(
            _error(
                "COV_WAIVER_FILE_FIELDS_INVALID",
                pointer,
                "Approval-file fields are closed and required.",
            )
        )
    if not is_safe_relative_posix(document.get("source")):
        findings.append(
            _error("COV_WAIVER_SOURCE_UNSAFE", f"{pointer}/source", "Unsafe RTL source path.")
        )
    if not is_sha256(document.get("source_sha256")):
        findings.append(
            _error(
                "COV_WAIVER_SOURCE_FINGERPRINT_INVALID",
                f"{pointer}/source_sha256",
                "Source fingerprint must be lowercase SHA-256.",
            )
        )
    try:
        approvals = require_list(document.get("approval"), field="approval")
    except BoundaryError:
        approvals = []
    if not approvals:
        findings.append(
            _error(
                "COV_WAIVER_APPROVALS_INVALID",
                f"{pointer}/approval",
                "Approval must be a non-empty array of tables.",
            )
        )
    return findings


def _load_approval_file(
    raw: bytes, document: Mapping[str, object], relative_path: str
) -> tuple[dict[str, object], list[ApprovedWaiver]]:
    source = require_str(document, "source")
    source_fingerprint = require_str(document, "source_sha256")
    file_fingerprint = content_digest(raw)
    raw_approvals = require_list(document.get("approval"), field="approval")
    approvals_as_mappings = [require_dict(item, field="approval") for item in raw_approvals]
    approval_documents = sorted(
        approvals_as_mappings,
        key=lambda item: (str(item["target"]), str(item["point_id"]), str(item["id"])),
    )
    approvals = [
        _approval_from_document(
            approval, source=source, waiver_file=relative_path, waiver_fingerprint=file_fingerprint
        )
        for approval in approval_documents
    ]
    projection = {
        "path": relative_path,
        "file_sha256": file_fingerprint,
        "source": source,
        "source_sha256": source_fingerprint,
        "approvals": [dict(approval) for approval in approval_documents],
    }
    return projection, approvals


def _read_approval_document(
    raw: bytes, pointer: str
) -> tuple[bytes | None, Mapping[str, object] | None, tuple[CoverageFinding, ...]]:
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return None, None, (_error("COV_WAIVER_FILE_MALFORMED", pointer, str(exc)),)
    schema = as_str(document.get("schema"))
    if "waiver_candidate" in document or (schema is not None and "candidate" in schema):
        return (
            None,
            None,
            (
                _error(
                    "COV_WAIVER_CANDIDATE_FORBIDDEN",
                    f"{pointer}/schema",
                    "Coverage Analyst candidate content cannot be approved implicitly.",
                ),
            ),
        )
    return raw, document, ()


def _source_file_findings(
    document: Mapping[str, object], relative: str, pointer: str, rtl_tree: SecureTree
) -> list[CoverageFinding]:
    source = require_str(document, "source")
    findings: list[CoverageFinding] = []
    if relative != f"{source}.toml":
        findings.append(
            _error(
                "COV_WAIVER_SOURCE_FILE_MISMATCH",
                f"{pointer}/source",
                "Approval file path must mirror its RTL source and append .toml.",
            )
        )
    source_raw, source_finding = _read_evidence(
        rtl_tree, source, f"{pointer}/source", label="SOURCE"
    )
    if source_finding is not None:
        findings.append(source_finding)
    elif source_raw is not None and document.get("source_sha256") != content_digest(source_raw):
        findings.append(
            _error(
                "COV_WAIVER_SOURCE_STALE",
                f"{pointer}/source_sha256",
                "RTL source bytes no longer match the approved fingerprint.",
            )
        )
    return findings


def _approval_record_findings(
    document: Mapping[str, object],
    pointer: str,
    known_targets: frozenset[str],
    approval_tree: SecureTree,
    approval_directory: str,
) -> list[CoverageFinding]:
    source = require_str(document, "source")
    approvals = require_list(document.get("approval"), field="approval")
    findings: list[CoverageFinding] = []
    for index, record in enumerate(approvals):
        record_pointer = f"{pointer}/approval/{index}"
        findings.extend(_record_findings(record, record_pointer, source, known_targets))
        try:
            record_document = require_dict(record, field="approval")
        except BoundaryError:
            continue
        proof = _proof_evidence_finding(
            approval_tree, approval_directory, record_document, f"{record_pointer}/proof"
        )
        if proof is not None:
            findings.append(proof)
    return findings


def _approval_file_findings(
    document: Mapping[str, object],
    relative: str,
    pointer: str,
    rtl_tree: SecureTree,
    known_targets: frozenset[str],
    approval_tree: SecureTree,
    approval_directory: str,
) -> tuple[CoverageFinding, ...]:
    findings = _document_shape_findings(document, pointer)
    if not is_safe_relative_posix(relative):
        findings.append(_error("COV_WAIVER_PATH_UNSAFE", pointer, "Unsafe approval-file path."))
    source = as_str(document.get("source"))
    if source is not None and is_safe_relative_posix(source):
        findings.extend(_source_file_findings(document, relative, pointer, rtl_tree))
        try:
            require_list(document.get("approval"), field="approval")
        except BoundaryError:
            pass
        else:
            findings.extend(
                _approval_record_findings(
                    document, pointer, known_targets, approval_tree, approval_directory
                )
            )
    return tuple(findings)


def _try_load_approval_file(
    file: SecureFile,
    rtl_tree: SecureTree,
    known_targets: frozenset[str],
    approval_tree: SecureTree,
    approval_directory: str,
) -> tuple[
    tuple[dict[str, object], list[ApprovedWaiver]] | None,
    tuple[CoverageFinding, ...],
    str | None,
    tuple[str, ...],
]:
    relative = file.relative_path
    pointer = f"/files/{relative}"
    raw, document, read_findings = _read_approval_document(file.raw, pointer)
    if document is None or raw is None:
        return None, read_findings, None, ()
    findings = _approval_file_findings(
        document, relative, pointer, rtl_tree, known_targets, approval_tree, approval_directory
    )
    source = as_str(document.get("source"))
    referenced_proofs = proof_references(document)
    if findings:
        return None, tuple(findings), source, referenced_proofs
    assert source is not None
    return _load_approval_file(raw, document, relative), (), source, referenced_proofs


def _duplicate_source_findings(claims: list[tuple[str, str]]) -> tuple[CoverageFinding, ...]:
    seen: set[str] = set()
    findings: list[CoverageFinding] = []
    for source, relative in claims:
        if source in seen:
            findings.append(
                _error(
                    "COV_WAIVER_SOURCE_DUPLICATE",
                    f"/files/{relative}/source",
                    "More than one approval file claims the same RTL source.",
                )
            )
        seen.add(source)
    return tuple(findings)


def _duplicate_findings(
    loaded: list[tuple[dict[str, object], list[ApprovedWaiver]]],
) -> tuple[CoverageFinding, ...]:
    findings: list[CoverageFinding] = []
    waivers = [waiver for _, items in loaded for waiver in items]
    seen_ids: set[tuple[str, str | None]] = set()
    for waiver in waivers:
        key = (waiver.waiver_file, waiver.waiver_id)
        if key in seen_ids:
            findings.append(
                _error(
                    "COV_WAIVER_ID_DUPLICATE",
                    f"/files/{waiver.waiver_file}",
                    "Approval id must be unique within its file.",
                )
            )
        seen_ids.add(key)
    seen_bindings: set[tuple[str, str]] = set()
    for waiver in waivers:
        key = (str(waiver.target), waiver.point_id)
        if key in seen_bindings:
            findings.append(
                _error(
                    "COV_WAIVER_BINDING_DUPLICATE",
                    f"/files/{waiver.waiver_file}",
                    "Target-and-point approval binding must be project-wide unique.",
                )
            )
        seen_bindings.add(key)
    return tuple(findings)


def _load_enabled_set(
    config: CoverageWaiverConfig,
    roots: CoverageRepositoryRoots,
    known_targets: Collection[DurableTargetIdentity],
) -> WaiverSet:
    approval_root = getattr(roots, config.anchor)
    try:
        with (
            SecureTree(approval_root) as approval_tree,
            SecureTree(roots.rtl_repository) as rtl_tree,
        ):
            try:
                scan = approval_tree.scan_files(config.directory)
            except SecurePathError as error:
                if error.kind != "missing":
                    raise
                return _absent_directory_set(config)
            if config.per_point_entries:
                return _load_entry_set(config, scan, rtl_tree, known_targets)
            return _load_scanned_set(config, scan, approval_tree, rtl_tree, known_targets)
    except SecurePathError as error:
        raise CoverageWaiverValidationError((_configured_directory_finding(error),)) from error


def _absent_directory_set(config: CoverageWaiverConfig) -> ApprovedWaiverSet:
    note = CoverageFinding(
        "info",
        WAIVER_DIRECTORY_ABSENT_CODE,
        "/directory",
        f"No approvals found: waiver directory {config.directory} ({config.anchor}) "
        "does not exist.",
    )
    return replace(_approved_waiver_set(config, []), advisories=(note,))


def _classify_scanned_files(
    scan: SecureFileScan,
) -> tuple[tuple[SecureFile, ...], tuple[SecureFile, ...]]:
    approval_files = tuple(file for file in scan.files if file.relative_path.endswith(".toml"))
    proof_artifacts = tuple(
        file for file in scan.files if not file.relative_path.endswith(".toml")
    )
    return approval_files, proof_artifacts


def _unreferenced_artifact_findings(
    proof_artifacts: tuple[SecureFile, ...], proof_references: set[str]
) -> tuple[CoverageFinding, ...]:
    return tuple(
        _error(
            "COV_WAIVER_FILE_UNREFERENCED",
            f"/files/{file.relative_path}",
            "Non-TOML file is not referenced by a valid proof.",
        )
        for file in proof_artifacts
        if file.relative_path not in proof_references
    )


def _approved_waiver_set(
    config: CoverageWaiverConfig, loaded: list[tuple[dict[str, object], list[ApprovedWaiver]]]
) -> ApprovedWaiverSet:
    waivers = tuple(
        sorted(
            (waiver for _, file_waivers in loaded for waiver in file_waivers),
            key=lambda item: (str(item.target), item.point_id, str(item.waiver_id)),
        )
    )
    configuration = {"anchor": config.anchor, "directory": config.directory}
    projection = {
        "schema": _SET_SCHEMA,
        "config": configuration,
        "files": [item[0] for item in loaded],
    }
    return ApprovedWaiverSet(
        configuration=freeze_coverage_mapping(configuration),
        digest=content_digest(WAIVER_SET_JSON.encode(projection)),
        waivers=waivers,
    )


def _load_scanned_set(
    config: CoverageWaiverConfig,
    scan: SecureFileScan,
    approval_tree: SecureTree,
    rtl_tree: SecureTree,
    known_targets: Collection[DurableTargetIdentity],
) -> ApprovedWaiverSet:
    scan_findings = tuple(_scan_problem_finding(problem) for problem in scan.problems)
    if scan_findings:
        raise CoverageWaiverValidationError(scan_findings)
    loaded: list[tuple[dict[str, object], list[ApprovedWaiver]]] = []
    parse_findings: list[CoverageFinding] = []
    claims: list[tuple[str, str]] = []
    proof_references: set[str] = set()
    known = frozenset(str(target) for target in known_targets)
    approval_files, proof_artifacts = _classify_scanned_files(scan)
    for file in approval_files:
        result, file_findings, source, references = _try_load_approval_file(
            file, rtl_tree, known, approval_tree, config.directory
        )
        parse_findings.extend(file_findings)
        proof_references.update(references)
        if source is not None:
            claims.append((source, file.relative_path))
        if result is not None:
            loaded.append(result)
    parse_findings.extend(_duplicate_source_findings(claims))
    parse_findings.extend(_unreferenced_artifact_findings(proof_artifacts, proof_references))
    if parse_findings:
        raise CoverageWaiverValidationError(tuple(parse_findings))
    duplicate_findings = _duplicate_findings(loaded)
    if duplicate_findings:
        raise CoverageWaiverValidationError(duplicate_findings)
    return _approved_waiver_set(config, loaded)


def _stale_entry(entry: WaiverEntry, target: str, why: str) -> CoverageFinding:
    return CoverageFinding(
        "warning",
        WAIVER_ENTRY_STALE_CODE,
        f"/approved_waivers/{entry.waiver_file}#{entry.point_id}",
        f"stale coverage waiver in {entry.waiver_file}: point {entry.point_id}, "
        f"Target {target}: {why}.",
    )


def _entry_scan_finding(problem: SecurePathProblem) -> CoverageFinding:
    finding = _scan_problem_finding(problem)
    return replace(finding, message=f"{problem.relative_path}: {finding.message}")


def _parse_entry_files(scan: SecureFileScan) -> list[tuple[str, bytes, tuple[WaiverEntry, ...]]]:
    """Every ``.toml`` file's path, bytes and entries; other files are not parsed."""
    findings = [
        _entry_scan_finding(problem)
        for problem in scan.problems
        if problem.entry_kind == "directory" or problem.relative_path.endswith(".toml")
    ]
    if findings:
        raise CoverageWaiverValidationError(tuple(findings))
    parsed: list[tuple[str, bytes, tuple[WaiverEntry, ...]]] = []
    for file in scan.files:
        if not file.relative_path.endswith(".toml"):
            continue
        entries, file_findings = parse_waiver_entries(file.raw, file.relative_path)
        findings.extend(file_findings)
        parsed.append((file.relative_path, file.raw, entries))
    if findings:
        raise CoverageWaiverValidationError(tuple(findings))
    return parsed


def _read_sources(
    rtl_tree: SecureTree, entries: Sequence[WaiverEntry]
) -> Mapping[str, bytes | None]:
    sources: dict[str, bytes | None] = {}
    for source in sorted({entry.source for entry in entries}):
        try:
            sources[source] = rtl_tree.read_file(source)
        except SecurePathError:
            sources[source] = None
    return MappingProxyType(sources)


def _entry_projection(entry: WaiverEntry) -> dict[str, str | None]:
    return {
        "point_id": entry.point_id,
        "target": entry.target,
        "reason": entry.reason,
        "justification": entry.justification,
        "source_lines_sha256": entry.source_lines_sha256,
    }


def _load_entry_set(
    config: CoverageWaiverConfig,
    scan: SecureFileScan,
    rtl_tree: SecureTree,
    known_targets: Collection[DurableTargetIdentity],
) -> WaiverEntrySet:
    parsed = _parse_entry_files(scan)
    known = frozenset(str(target) for target in known_targets)
    entries: list[WaiverEntry] = []
    advisories: list[CoverageFinding] = []
    for _, _, file_entries in parsed:
        for entry in file_entries:
            if entry.target is None or entry.target in known:
                entries.append(entry)
            else:
                advisories.append(
                    _stale_entry(entry, entry.target, "Target is not a known Target")
                )
    configuration = {"anchor": config.anchor, "directory": config.directory}
    projection = {
        "schema": _ENTRY_SET_SCHEMA,
        "config": configuration,
        "files": [
            {
                "path": path,
                "file_sha256": content_digest(raw),
                "entries": [_entry_projection(entry) for entry in file_entries],
            }
            for path, raw, file_entries in parsed
        ],
    }
    return WaiverEntrySet(
        configuration=freeze_coverage_mapping(configuration),
        digest=content_digest(WAIVER_SET_JSON.encode(projection)),
        entries=tuple(entries),
        sources=_read_sources(rtl_tree, entries),
        advisories=tuple(advisories),
    )


def discover_approved_waiver_inputs(
    config: CoverageWaiverConfig | None, roots: CoverageRepositoryRoots
) -> tuple[Path, ...]:
    """Discover lexical approval policy inputs without following filesystem links."""
    if config is None:
        return ()
    findings = _config_findings(config)
    if findings:
        raise ValueError(findings[0].message)
    anchor = getattr(roots, config.anchor)
    directory = anchor / config.directory
    return (directory,)


def load_approved_waiver_set(
    config: CoverageWaiverConfig | None,
    roots: CoverageRepositoryRoots,
    known_targets: Collection[DurableTargetIdentity],
) -> WaiverSet:
    """Load the immutable project-wide approved waiver set."""
    if config is None:
        projection = {"schema": _SET_SCHEMA, "config": {"enabled": False}, "files": []}
        return ApprovedWaiverSet(
            configuration=MappingProxyType({"enabled": False}),
            digest=content_digest(WAIVER_SET_JSON.encode(projection)),
            waivers=(),
        )
    findings = _config_findings(config)
    if findings:
        raise CoverageWaiverValidationError(findings)
    return _load_enabled_set(config, roots, known_targets)


_MATCH_FINDINGS: Mapping[WaivablePointProblem, tuple[str, str]] = {
    "missing": ("COV_WAIVER_POINT_STALE", "Approval no longer matches a point."),
    "ambiguous": ("COV_WAIVER_MATCH_AMBIGUOUS", "Approval matches multiple points."),
    "source": (
        "COV_WAIVER_POINT_SOURCE_MISMATCH",
        "Matched point belongs to a different RTL source.",
    ),
    "ineligible": (
        "COV_WAIVER_POINT_UNSCORABLE",
        "Only V1-scored eligible RTL points can be waived.",
    ),
}


def _match_finding(
    waiver: ApprovedWaiver, coverage_record: CoverageRecord
) -> CoverageFinding | None:
    points = [point for point in coverage_record.points if point.id == waiver.point_id]
    problem = waivable_point_problem(points, {waiver.source})
    if problem is None:
        return None
    code, message = _MATCH_FINDINGS[problem]
    return _error(code, f"/approved_waivers/{waiver.waiver_file}#{waiver.waiver_id}", message)


def _normalized(coverage_record: CoverageRecord) -> bool:
    return coverage_record.normalization.get("status") in {
        "complete",
        "complete_with_unknown_records",
    }


def _match_coverage_record(
    waivers: tuple[ApprovedWaiver, ...], coverage_record: CoverageRecord
) -> ApprovedWaiverMatch:
    if not _normalized(coverage_record):
        return ApprovedWaiverMatch(waivers=(), findings=())
    applicable = [item for item in waivers if str(item.target) == coverage_record.target.identity]
    findings = tuple(
        finding
        for item in applicable
        if (finding := _match_finding(item, coverage_record)) is not None
    )
    if findings:
        return ApprovedWaiverMatch(waivers=(), findings=findings)
    return ApprovedWaiverMatch(waivers=tuple(applicable), findings=())


_ENTRY_STALE_REASONS: Mapping[WaivablePointProblem, str] = {
    "missing": "point is not in this Target's Coverage Record",
    "ambiguous": "point id matches more than one point",
    "source": "point belongs to another RTL file",
    "ineligible": "point is not scorable",
}


def _entry_stale_reason(
    entry: WaiverEntry,
    points: Sequence[CoveragePoint],
    raw: bytes | None,
    collected_sha256: str | None,
) -> str | None:
    """Why *entry* must not waive the points with its id, or None when it is current.

    *raw* is the mirrored RTL file as loaded and *collected_sha256* the digest
    the Coverage Record was collected from.
    """
    problem = waivable_point_problem(points, {entry.source})
    if problem is not None:
        return _ENTRY_STALE_REASONS[problem]
    if raw is None or content_digest(raw) != collected_sha256:
        return "RTL source is not available as collected"
    if source_lines_sha256(raw, entry.start_line, entry.end_line) != entry.source_lines_sha256:
        return "source lines changed"
    return None


def _entry_waiver(entry: WaiverEntry) -> ApprovedWaiver:
    provenance = {
        "waiver_file": entry.waiver_file,
        "point_id": entry.point_id,
        "target": entry.target,
        "reason": entry.reason,
        "justification": entry.justification,
    }
    return ApprovedWaiver(
        target=None if entry.target is None else DurableTargetIdentity(entry.target),
        point_id=entry.point_id,
        reason=entry.reason,
        waiver_id=None,
        waiver_file=entry.waiver_file,
        waiver_fingerprint=entry.waiver_fingerprint,
        provenance=freeze_coverage_mapping(provenance),
        source=entry.source,
    )


def _match_entries(
    entry_set: WaiverEntrySet, coverage_record: CoverageRecord
) -> ApprovedWaiverMatch:
    if not _normalized(coverage_record):
        return ApprovedWaiverMatch(waivers=(), findings=())
    identity = coverage_record.target.identity
    points: dict[str, list[CoveragePoint]] = {}
    for point in coverage_record.points:
        points.setdefault(point.id, []).append(point)
    closure = cast(Sequence[Mapping[str, str]], coverage_record.source_closure.get("rtl", ()))
    collected = {item["path"]: item["sha256"] for item in closure}
    waivers: dict[str, ApprovedWaiver] = {}
    warnings: list[CoverageFinding] = []
    applicable = [item for item in entry_set.entries if item.target in (None, identity)]
    # Targeted entries first: the targeted one is the one recorded for a point.
    for entry in sorted(applicable, key=lambda item: item.target is None):
        matches = points.get(entry.point_id, [])
        if not matches and entry.target is None:
            continue
        why = _entry_stale_reason(
            entry, matches, entry_set.sources[entry.source], collected.get(entry.source)
        )
        if why is None:
            waivers.setdefault(entry.point_id, _entry_waiver(entry))
        else:
            warnings.append(_stale_entry(entry, identity, why))
    return ApprovedWaiverMatch(tuple(waivers.values()), (), tuple(warnings))
