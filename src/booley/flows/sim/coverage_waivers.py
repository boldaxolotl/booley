"""Transactional loading and matching of project-wide per-point coverage waivers."""

from __future__ import annotations

from collections.abc import Collection, Container, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast

from booley.config.coverage_waiver_inputs import CoverageWaiverConfig, is_safe_relative_posix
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
)
from booley.flows.sim.coverage_waiver_entries import (
    WaiverEntry,
    parse_waiver_entries,
    source_lines_sha256,
)
from booley.flows.sim.coverage_waiver_files import (
    SecureFileScan,
    SecurePathError,
    SecurePathProblem,
    SecureTree,
)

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

    A per-point entry has no Target when it applies in every Target.
    """

    target: DurableTargetIdentity | None
    point_id: str
    reason: str
    waiver_file: str
    waiver_fingerprint: str
    provenance: Mapping[str, FrozenJson]
    source: str


@dataclass(frozen=True)
class ApprovedWaiverMatch:
    """The waivers to apply and the warnings about stale entries."""

    waivers: tuple[ApprovedWaiver, ...]
    warnings: tuple[CoverageFinding, ...] = ()


@dataclass(frozen=True)
class WaiverEntrySet:
    """Immutable project-wide per-point waiver entries and the RTL bytes they mirror."""

    configuration: Mapping[str, FrozenJson]
    digest: str
    entries: tuple[WaiverEntry, ...] = ()
    sources: Mapping[str, bytes | None] = field(default_factory=lambda: MappingProxyType({}))
    advisories: tuple[CoverageFinding, ...] = ()

    def match(self, coverage_record: CoverageRecord) -> ApprovedWaiverMatch:
        """Apply every current entry; warn about each stale one and ignore it."""
        return _match_entries(self, coverage_record)


WaiverSet = WaiverEntrySet

WaivablePointProblem = Literal["missing", "ambiguous", "source", "ineligible"]


def waivable_point_problem(
    matches: Sequence[CoveragePoint], sources: Container[str]
) -> WaivablePointProblem | None:
    """Why the points sharing one requested id cannot be waived, or None.

    *matches* are the Coverage Record points with the requested id. *sources* is the
    accepted RTL sources: one named source for a waiver entry, or the Coverage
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
        "missing": "Configured waiver directory does not exist.",
        "symlink": "No configured directory component may be a symlink.",
        "invalid": "Configured waiver path must be a directory.",
        "unreadable": "Configured waiver directory is not readable.",
    }
    return _error(codes[error.kind], "/directory", messages[error.kind])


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
        return _error(code, pointer, "Waiver directory is not safely readable.")
    code = "COV_WAIVER_FILE_INVALID" if problem.kind == "invalid" else "COV_WAIVER_FILE_UNREADABLE"
    return _error(code, pointer, "Waiver file is not a safely readable regular file.")


def _load_enabled_set(
    config: CoverageWaiverConfig,
    roots: CoverageRepositoryRoots,
    known_targets: Collection[DurableTargetIdentity],
) -> WaiverEntrySet:
    waiver_root = getattr(roots, config.anchor)
    try:
        with SecureTree(waiver_root) as waiver_tree, SecureTree(roots.rtl_repository) as rtl_tree:
            try:
                scan = waiver_tree.scan_files(config.directory)
            except SecurePathError as error:
                if error.kind != "missing":
                    raise
                return _absent_directory_set(config)
            return _load_entry_set(config, scan, rtl_tree, known_targets)
    except SecurePathError as error:
        raise CoverageWaiverValidationError((_configured_directory_finding(error),)) from error


def _absent_directory_set(config: CoverageWaiverConfig) -> WaiverEntrySet:
    configuration = {"anchor": config.anchor, "directory": config.directory}
    projection = {"schema": _ENTRY_SET_SCHEMA, "config": configuration, "files": []}
    note = CoverageFinding(
        "info",
        WAIVER_DIRECTORY_ABSENT_CODE,
        "/directory",
        f"No waivers found: waiver directory {config.directory} ({config.anchor}) does not exist.",
    )
    return WaiverEntrySet(
        configuration=freeze_coverage_mapping(configuration),
        digest=content_digest(WAIVER_SET_JSON.encode(projection)),
        advisories=(note,),
    )


def _stale_entry(entry: WaiverEntry, target: str, why: str) -> CoverageFinding:
    return CoverageFinding(
        "warning",
        WAIVER_ENTRY_STALE_CODE,
        f"/approved_waivers/{entry.waiver_file}#{entry.point_id}",
        f"stale coverage waiver in {entry.waiver_file}: point {entry.point_id}, "
        f"Target {target}: {why}.",
    )


def _parse_entry_files(scan: SecureFileScan) -> list[tuple[str, bytes, tuple[WaiverEntry, ...]]]:
    """Every ``.toml`` file's path, bytes and entries; other files are not parsed."""
    findings: list[CoverageFinding] = []
    for problem in scan.problems:
        if problem.entry_kind == "directory" or problem.relative_path.endswith(".toml"):
            finding = _scan_problem_finding(problem)
            findings.append(
                replace(finding, message=f"{problem.relative_path}: {finding.message}")
            )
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
        "files": [{"path": path, "file_sha256": content_digest(raw)} for path, raw, _ in parsed],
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
    """Discover lexical waiver policy inputs without following filesystem links."""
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
) -> WaiverEntrySet:
    """Load the immutable project-wide waiver set."""
    if config is None:
        projection = {"schema": _SET_SCHEMA, "config": {"enabled": False}, "files": []}
        return WaiverEntrySet(
            configuration=MappingProxyType({"enabled": False}),
            digest=content_digest(WAIVER_SET_JSON.encode(projection)),
        )
    findings = _config_findings(config)
    if findings:
        raise CoverageWaiverValidationError(findings)
    return _load_enabled_set(config, roots, known_targets)


def _normalized(coverage_record: CoverageRecord) -> bool:
    return coverage_record.normalization.get("status") in {
        "complete",
        "complete_with_unknown_records",
    }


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
        waiver_file=entry.waiver_file,
        waiver_fingerprint=entry.waiver_fingerprint,
        provenance=freeze_coverage_mapping(provenance),
        source=entry.source,
    )


def _match_entries(
    entry_set: WaiverEntrySet, coverage_record: CoverageRecord
) -> ApprovedWaiverMatch:
    if not _normalized(coverage_record):
        return ApprovedWaiverMatch(waivers=())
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
    return ApprovedWaiverMatch(tuple(waivers.values()), tuple(warnings))
