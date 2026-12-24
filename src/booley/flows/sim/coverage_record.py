"""Immutable, validated Coverage Record document model.

The codec is deliberately independent of filesystems, simulation orchestration,
policy evaluation, and Verilator's native coverage format.  Its input is an
already-read manifest mapping (Coverage Points live in ``coverage.sqlite``) and
its output is one immutable per-Target Coverage Record.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal, NewType, TypeAlias, TypedDict, cast

from booley.core.boundary import (
    BoundaryError,
    as_str,
    require_dict,
    require_finite_number,
    require_int,
    require_list,
    require_sha256_digest,
    require_str,
    require_str_value,
)
from booley.core.timefmt import parse_timestamp, rfc3339_from_epoch
from booley.flows.sim.coverage_json import (
    POINT_ID_JSON,
    FrozenJson,
    coverage_mapping_document,
    freeze_coverage_mapping,
)
from booley.flows.test_runs import declared_inputs_fingerprint

DurableTargetIdentity = NewType("DurableTargetIdentity", str)
CoverageCapabilityStatus: TypeAlias = Literal["reported", "absent", "unsupported"]
SimulationVerdict: TypeAlias = Literal["pass", "fail", "elab_error", "timeout", "inconclusive"]
CoverageRunCollectionState: TypeAlias = Literal["included", "collector_error"]

DOCUMENT_SCHEMA = "booley.coverage-record-document/v1"
SOURCE_ROLLUP_METRICS = ("line", "branch", "expression", "toggle")
_METRIC_SEMANTICS = {
    "line": "One Verilator basic-block point; covered when its count is greater than zero.",
    "branch": "One branch outcome; each outcome is a separate point covered when count is greater than zero.",
    "expression": "One collector-reported expression outcome; each outcome is a separate point covered when count is greater than zero.",
    "toggle": "One direction for one signal bit; 0_to_1 and 1_to_0 are separate points.",
    "cover_property": "One user-authored cover-property point; covered when count is greater than zero.",
}
#: Fingerprint of a run that records no Test Variant: no declared arguments or
#: environment. It is what a run of a document older than the stored Coverage Record had.
NO_DECLARED_INPUTS_FINGERPRINT = declared_inputs_fingerprint((), {})
#: What every run records about its Test Run (storage v5).
RUN_IDENTITY_FIELDS = ("test_run", "variant", "seed", "fingerprint")


@dataclass(frozen=True)
class CoverageTarget:
    """Durable identity and display selector for the Coverage Record's one Target."""

    identity: str
    selector: str


@dataclass(frozen=True)
class CoverageCapability:
    """Collector support fact for one native counter entry type."""

    record_class: str
    status: CoverageCapabilityStatus
    attributes: Mapping[str, FrozenJson]


@dataclass(frozen=True)
class CoverageCollector:
    """Exact collector identity, native format, and reported capabilities."""

    kind: str
    version: Mapping[str, FrozenJson]
    native_format: Mapping[str, FrozenJson]
    capabilities: tuple[CoverageCapability, ...]


@dataclass(frozen=True)
class CoverageRun:
    """Independent simulation and collection truth for one Test Run.

    ``test`` is the bare Test; ``test_run`` is the resolved Test Run name
    (``test[+variant][@seed]``, ADR 0072) and ``fingerprint`` covers the Test
    Variant's declared arguments and environment. Both are always explicit.
    """

    id: str
    test: str
    simulation_verdict: SimulationVerdict
    collection: CoverageRunCollectionState
    raw_artifact: str | None
    attributes: Mapping[str, FrozenJson]
    test_run: str
    fingerprint: str
    #: The Test Variant and seed the Test Run name states; ``None`` when it
    #: has none (no Test Variants declared, an unseeded Target).
    variant: str | None
    seed: int | None


@dataclass(frozen=True)
class CoverageArtifact:
    """One report-root-relative native or hook artifact reference."""

    id: str
    kind: str
    path: str
    sha256: str
    bytes: int
    state: str
    owner_run: str | None
    attributes: Mapping[str, FrozenJson]


@dataclass(frozen=True)
class CoverageFinding:
    """Stable structured validation or collection finding."""

    severity: str
    code: str
    pointer: str
    message: str


@dataclass(frozen=True)
class CoveragePointIdentity:
    """Lossless most-specific identity for one native measurement point."""

    metric: str
    location: Mapping[str, FrozenJson]
    hierarchy: str
    subject: Mapping[str, FrozenJson]
    collector: Mapping[str, FrozenJson]

    @property
    def source(self) -> str:
        """Return the validated source path named by this identity."""
        return str(self.location["source"])


@dataclass(frozen=True)
class CoveragePoint:
    """One normalized observation with sparse positive per-run incidence."""

    id: str
    identity: CoveragePointIdentity
    hits_by_run: Mapping[str, int]
    disposition: Mapping[str, FrozenJson]


@dataclass(frozen=True)
class CoverageRollup:
    """Stored deterministic summary recomputed from Coverage Points."""

    metric: str
    semantics: str
    total_points: int
    eligible_points: int
    covered_points: int
    waived_points: int
    percent: float | None


@dataclass(frozen=True)
class CoverageSourceRollup:
    """Deterministic summaries for one normalized source file."""

    source: str
    rollups: tuple[CoverageRollup, ...]


@dataclass(frozen=True)
class CoverageRecord:
    """One indivisible normalized Coverage Record for one Target invocation."""

    coverage_record_id: str
    invocation: Mapping[str, FrozenJson]
    target: CoverageTarget
    collector: CoverageCollector
    build: Mapping[str, FrozenJson]
    coverage_window: Mapping[str, FrozenJson]
    fingerprints: Mapping[str, FrozenJson]
    source_closure: Mapping[str, FrozenJson]
    declared_tests: tuple[str, ...]
    selected_tests: tuple[str, ...]
    runs: tuple[CoverageRun, ...]
    artifacts: tuple[CoverageArtifact, ...]
    normalization: Mapping[str, FrozenJson]
    points: tuple[CoveragePoint, ...]
    rollups: tuple[CoverageRollup, ...]
    collection: Mapping[str, FrozenJson]
    findings: tuple[CoverageFinding, ...]
    evaluation: Mapping[str, FrozenJson]


def encode_coverage_point_id(identity: object) -> str:
    """Return the ``cp1:`` Coverage Point id that encodes one canonical identity."""
    payload = base64.urlsafe_b64encode(POINT_ID_JSON.encode(identity)).decode("ascii").rstrip("=")
    return f"cp1:{payload}"


def _valid_point_position(position: object) -> bool:
    try:
        document = require_dict(position, field="position")
        line = require_int(document.get("line"), field="line")
        column = require_int(document.get("column"), field="column")
    except BoundaryError:
        return False
    return set(document) == {"line", "column"} and line > 0 and column > 0


def decode_coverage_point_id(point_id: object) -> Mapping[str, object] | None:
    """Return one complete canonical cp1 identity, or ``None`` when malformed."""
    text = as_str(point_id)
    if text is None or re.fullmatch(r"cp1:[A-Za-z0-9_-]+", text) is None:
        return None
    payload = text.removeprefix("cp1:")
    try:
        raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        identity = require_dict(json.loads(raw), field="point identity")
        metric = require_str(identity, "metric")
        location = require_dict(identity.get("location"), field="location")
        hierarchy = require_str(identity, "hierarchy")
        subject = require_dict(identity.get("subject"), field="subject")
        collector = require_dict(identity.get("collector"), field="collector")
        source = require_str(location, "source")
        require_str(collector, "record_type")
        require_str(collector, "native_key")
    except (BoundaryError, binascii.Error, UnicodeDecodeError, json.JSONDecodeError):
        return None
    complete = (
        set(identity) == {"metric", "location", "hierarchy", "subject", "collector"}
        and set(location) == {"source", "start", "end"}
        and _valid_point_position(location.get("start"))
        and _valid_point_position(location.get("end"))
        and bool(metric and hierarchy and source and subject)
        and text == encode_coverage_point_id(identity)
    )
    return identity if complete else None


def _decode_capability(document: Mapping[str, object]) -> CoverageCapability:
    attributes = {
        key: value for key, value in document.items() if key not in {"record_class", "status"}
    }
    return CoverageCapability(
        record_class=str(document["record_class"]),
        status=cast(CoverageCapabilityStatus, str(document["status"])),
        attributes=freeze_coverage_mapping(attributes),
    )


def _decode_run(document: Mapping[str, object]) -> CoverageRun:
    known = {
        "id",
        "test",
        "simulation_verdict",
        "collection",
        "raw_artifact",
        *RUN_IDENTITY_FIELDS,
    }
    return CoverageRun(
        id=str(document["id"]),
        test=str(document["test"]),
        simulation_verdict=cast(SimulationVerdict, str(document["simulation_verdict"])),
        collection=cast(CoverageRunCollectionState, str(document["collection"])),
        raw_artifact=(str(document["raw_artifact"]) if "raw_artifact" in document else None),
        attributes=freeze_coverage_mapping(
            {key: value for key, value in document.items() if key not in known}
        ),
        **_decode_run_identity(document),
    )


class _RunIdentity(TypedDict):
    test_run: str
    variant: str | None
    seed: int | None
    fingerprint: str


def _decode_run_identity(document: Mapping[str, object]) -> _RunIdentity:
    """A run's Test Run name, Test Variant, seed and fingerprint, exactly as recorded.

    Nothing is coerced here: a member of the wrong type raises.
    """
    variant, seed = document["variant"], document["seed"]
    return {
        "test_run": require_str_value(document["test_run"], field="test_run"),
        "variant": None if variant is None else require_str_value(variant, field="variant"),
        "seed": None if seed is None else require_int(seed, field="seed"),
        "fingerprint": require_sha256_digest(document["fingerprint"], field="fingerprint"),
    }


def _decode_artifact(document: Mapping[str, object]) -> CoverageArtifact:
    known = {"id", "kind", "path", "sha256", "bytes", "state", "owner_run"}
    return CoverageArtifact(
        id=str(document["id"]),
        kind=str(document["kind"]),
        path=str(document["path"]),
        sha256=str(document["sha256"]),
        bytes=require_int(document["bytes"], field="bytes"),
        state=str(document["state"]),
        owner_run=str(document["owner_run"]) if "owner_run" in document else None,
        attributes=freeze_coverage_mapping(
            {key: value for key, value in document.items() if key not in known}
        ),
    )


def _decode_finding(document: Mapping[str, object]) -> CoverageFinding:
    return CoverageFinding(
        severity=str(document["severity"]),
        code=str(document["code"]),
        pointer=str(document["pointer"]),
        message=str(document["message"]),
    )


def _decode_collector(document: Mapping[str, object]) -> CoverageCollector:
    capabilities = require_list(document["capabilities"], field="capabilities")
    return CoverageCollector(
        kind=str(document["kind"]),
        version=freeze_coverage_mapping(document["version"]),
        native_format=freeze_coverage_mapping(document["native_format"]),
        capabilities=tuple(
            _decode_capability(require_dict(item, field="capability")) for item in capabilities
        ),
    )


def _decode_invocation(document: Mapping[str, object]) -> Mapping[str, FrozenJson]:
    invocation = dict(document)
    started_at = str(invocation["started_at"])
    invocation["started_at"] = rfc3339_from_epoch(parse_timestamp(started_at).timestamp())
    return freeze_coverage_mapping(invocation)


def _decode_rollup(document: Mapping[str, object]) -> CoverageRollup:
    percent = document["percent"]
    return CoverageRollup(
        metric=str(document["metric"]),
        semantics=str(document["semantics"]),
        total_points=require_int(document["total_points"], field="total_points"),
        eligible_points=require_int(document["eligible_points"], field="eligible_points"),
        covered_points=require_int(document["covered_points"], field="covered_points"),
        waived_points=require_int(document["waived_points"], field="waived_points"),
        percent=None if percent is None else require_finite_number(percent, field="percent"),
    )


def _members(document: Mapping[str, object], key: str, *members: str) -> dict[str, object]:
    """The object at *key*, with every member that later readers index present."""
    section: dict[str, object] = require_dict(document.get(key), field=key)
    for member in members:
        if member not in section:
            raise BoundaryError(f"{key}.{member} is missing")
    return section


def decode_manifest(manifest: Mapping[str, object]) -> CoverageRecord:
    """Decode a manifest the same Booley wrote into a Coverage Record without points.

    This is a structured parse, not a re-proof: the members that later readers index must be
    present and have their container type, and the stored rollups and evaluation are
    taken as written. A missing or mistyped member raises ``ValueError`` (``BoundaryError``),
    ``KeyError`` or ``TypeError``; the caller words the refusal.
    """
    invocation = _members(manifest, "invocation", "id", "started_at")
    target = _members(manifest, "target", "identity", "selector")
    collector = _members(manifest, "collector", "capabilities")
    tests = _members(manifest, "tests", "declared", "selected", "runs")
    collection = _members(manifest, "collection", "status", "diagnostics")
    evaluation = _members(manifest, "evaluation", "status", "diagnostics", "metrics", "thresholds")
    _members(manifest, "normalization", "status", "unrecognized_records")
    _members(manifest, "source_closure", "rtl", "testbench")
    runs = require_list(tests["runs"], field="tests.runs")
    return CoverageRecord(
        coverage_record_id=str(manifest["coverage_record_id"]),
        invocation=_decode_invocation(invocation),
        target=CoverageTarget(identity=str(target["identity"]), selector=str(target["selector"])),
        collector=_decode_collector(collector),
        build=freeze_coverage_mapping(manifest["build"]),
        coverage_window=freeze_coverage_mapping(manifest["coverage_window"]),
        fingerprints=freeze_coverage_mapping(manifest["fingerprints"]),
        source_closure=freeze_coverage_mapping(manifest["source_closure"]),
        declared_tests=tuple(
            str(item) for item in require_list(tests["declared"], field="tests.declared")
        ),
        selected_tests=tuple(
            str(item) for item in require_list(tests["selected"], field="tests.selected")
        ),
        runs=tuple(_decode_run(require_dict(item, field="run")) for item in runs),
        artifacts=tuple(
            _decode_artifact(require_dict(item, field="artifact"))
            for item in require_list(manifest.get("artifacts"), field="artifacts")
        ),
        normalization=freeze_coverage_mapping(manifest["normalization"]),
        points=(),
        rollups=tuple(
            _decode_rollup(require_dict(item, field="rollup"))
            for item in require_list(manifest.get("rollups"), field="rollups")
        ),
        collection=freeze_coverage_mapping(collection),
        findings=tuple(
            _decode_finding(require_dict(item, field="finding"))
            for item in require_list(manifest.get("findings"), field="findings")
        ),
        evaluation=freeze_coverage_mapping(evaluation),
    )


def _encode_capability(capability: CoverageCapability) -> dict[str, object]:
    return {
        "record_class": capability.record_class,
        "status": capability.status,
        **coverage_mapping_document(capability.attributes),
    }


def _encode_run(run: CoverageRun) -> dict[str, object]:
    document: dict[str, object] = {
        "id": run.id,
        "test": run.test,
        "test_run": run.test_run,
        "variant": run.variant,
        "seed": run.seed,
        "fingerprint": run.fingerprint,
        "simulation_verdict": run.simulation_verdict,
        "collection": run.collection,
    }
    if run.raw_artifact is not None:
        document["raw_artifact"] = run.raw_artifact
    document.update(coverage_mapping_document(run.attributes))
    return document


def _encode_artifact(artifact: CoverageArtifact) -> dict[str, object]:
    document: dict[str, object] = {"id": artifact.id, "kind": artifact.kind}
    if artifact.owner_run is not None:
        document["owner_run"] = artifact.owner_run
    document.update(
        {
            "path": artifact.path,
            "sha256": artifact.sha256,
            "bytes": artifact.bytes,
            "state": artifact.state,
        }
    )
    document.update(coverage_mapping_document(artifact.attributes))
    return document


def _encode_point(point: CoveragePoint) -> dict[str, object]:
    return {
        "id": point.id,
        "identity": {
            "metric": point.identity.metric,
            "location": coverage_mapping_document(point.identity.location),
            "hierarchy": point.identity.hierarchy,
            "subject": coverage_mapping_document(point.identity.subject),
            "collector": coverage_mapping_document(point.identity.collector),
        },
        "hits_by_run": dict(point.hits_by_run),
        "disposition": coverage_mapping_document(point.disposition),
    }


def encode_coverage_point(point: CoveragePoint) -> dict[str, object]:
    """Encode one normalized Coverage Point for durable point storage."""
    return _encode_point(point)


def _encode_rollup(rollup: CoverageRollup) -> dict[str, object]:
    return {
        "metric": rollup.metric,
        "semantics": rollup.semantics,
        "total_points": rollup.total_points,
        "eligible_points": rollup.eligible_points,
        "covered_points": rollup.covered_points,
        "waived_points": rollup.waived_points,
        "percent": rollup.percent,
    }


def encode_coverage_record(coverage_record: CoverageRecord) -> dict[str, object]:
    """Encode *coverage_record* as a fresh canonical V1 JSON object."""
    return {
        "$schema": DOCUMENT_SCHEMA,
        "coverage_record_id": coverage_record.coverage_record_id,
        "invocation": coverage_mapping_document(coverage_record.invocation),
        "target": {
            "identity": coverage_record.target.identity,
            "selector": coverage_record.target.selector,
        },
        "collector": {
            "kind": coverage_record.collector.kind,
            "version": coverage_mapping_document(coverage_record.collector.version),
            "native_format": coverage_mapping_document(coverage_record.collector.native_format),
            "capabilities": [
                _encode_capability(capability)
                for capability in coverage_record.collector.capabilities
            ],
        },
        "build": coverage_mapping_document(coverage_record.build),
        "coverage_window": coverage_mapping_document(coverage_record.coverage_window),
        "fingerprints": coverage_mapping_document(coverage_record.fingerprints),
        "source_closure": coverage_mapping_document(coverage_record.source_closure),
        "tests": {
            "declared": list(coverage_record.declared_tests),
            "selected": list(coverage_record.selected_tests),
            "runs": [_encode_run(run) for run in coverage_record.runs],
        },
        "artifacts": [_encode_artifact(artifact) for artifact in coverage_record.artifacts],
        "normalization": coverage_mapping_document(coverage_record.normalization),
        "points": [_encode_point(point) for point in coverage_record.points],
        "rollups": [_encode_rollup(rollup) for rollup in coverage_record.rollups],
        "collection": coverage_mapping_document(coverage_record.collection),
        "findings": [_encode_finding(finding) for finding in coverage_record.findings],
        "evaluation": coverage_mapping_document(coverage_record.evaluation),
    }


def _encode_finding(finding: CoverageFinding) -> dict[str, object]:
    return {
        "severity": finding.severity,
        "code": finding.code,
        "pointer": finding.pointer,
        "message": finding.message,
    }


def encode_run_evidence(
    run: CoverageRun, artifacts: Sequence[CoverageArtifact], findings: Sequence[CoverageFinding]
) -> dict[str, object]:
    """Encode one run, its artifacts and findings in the Coverage Record's own formats."""
    return {
        "run": _encode_run(run),
        "artifacts": [_encode_artifact(artifact) for artifact in artifacts],
        "findings": [_encode_finding(finding) for finding in findings],
    }


def decode_run_evidence(
    document: Mapping[str, object],
) -> tuple[CoverageRun, tuple[CoverageArtifact, ...], tuple[CoverageFinding, ...]]:
    """Decode what :func:`encode_run_evidence` wrote; a malformed member raises an error."""
    artifacts = cast(Sequence[Mapping[str, object]], document["artifacts"])
    findings = cast(Sequence[Mapping[str, object]], document["findings"])
    return (
        _decode_run(cast(Mapping[str, object], document["run"])),
        tuple(_decode_artifact(item) for item in artifacts),
        tuple(_decode_finding(item) for item in findings),
    )


def derive_coverage_rollups(points: Iterable[CoveragePoint]) -> tuple[CoverageRollup, ...]:
    """Derive canonical per-metric summaries: the one rollup function.

    One row per metric that has points, in canonical metric order.
    """
    by_metric: dict[str, list[CoveragePoint]] = {}
    for point in points:
        by_metric.setdefault(point.identity.metric, []).append(point)
    rollups: list[CoverageRollup] = []
    for metric, semantics in _METRIC_SEMANTICS.items():
        matching = by_metric.get(metric)
        if not matching:
            continue
        eligible = [point for point in matching if point.disposition.get("kind") == "eligible"]
        waived = [point for point in matching if point.disposition.get("kind") == "waived"]
        covered = [point for point in eligible if sum(point.hits_by_run.values()) > 0]
        percent = round(len(covered) * 100 / len(eligible), 2) if eligible else None
        rollups.append(
            CoverageRollup(
                metric, semantics, len(matching), len(eligible), len(covered), len(waived), percent
            )
        )
    return tuple(rollups)


def apply_point_dispositions(
    coverage_record: CoverageRecord, dispositions: Mapping[str, Mapping[str, object]]
) -> CoverageRecord:
    """Return *coverage_record* with the named points' dispositions and the rollups they imply.

    *dispositions* maps Coverage Point id to its new disposition; other points
    are unchanged. Rollups exist only for complete, compatible collection, so a
    Coverage Record with none keeps none and a Coverage Record with rollups gets exactly the
    derivation of its new points. Rows are always canonical: one per metric with
    points, with the canonical semantics text.
    """
    points = tuple(
        replace(point, disposition=freeze_coverage_mapping(dispositions[point.id]))
        if point.id in dispositions
        else point
        for point in coverage_record.points
    )
    rollups = derive_coverage_rollups(points) if coverage_record.rollups else ()
    return replace(coverage_record, points=points, rollups=rollups)


def coverage_metric_semantics(metric: str) -> str:
    """Return the canonical persisted description for one coverage metric."""
    return _METRIC_SEMANTICS[metric]


def derive_coverage_source_rollups(
    points: Iterable[CoveragePoint],
) -> tuple[CoverageSourceRollup, ...]:
    """Derive canonical source-file summaries without using hierarchy."""
    points_by_source: dict[str, list[CoveragePoint]] = {}
    for point in points:
        points_by_source.setdefault(point.identity.source, []).append(point)
    summaries: list[CoverageSourceRollup] = []
    for source in sorted(points_by_source):
        derived = {item.metric: item for item in derive_coverage_rollups(points_by_source[source])}
        rollups = tuple(
            derived.get(metric)
            or CoverageRollup(metric, _METRIC_SEMANTICS[metric], 0, 0, 0, 0, None)
            for metric in SOURCE_ROLLUP_METRICS
        )
        summaries.append(CoverageSourceRollup(source, rollups))
    return tuple(summaries)
