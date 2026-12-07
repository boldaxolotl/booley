"""Read canonical Coverage Record identity and verify optional source snapshots."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast, runtime_checkable

from booley.core.boundary import BoundaryError, require_dict
from booley.core.sandbox_layout import canonical_project_alias_path
from booley.flows.sim.coverage_json import FrozenJson, freeze_coverage_mapping
from booley.flows.sim.coverage_record import CoveragePoint, CoverageTarget
from booley.flows.sim.coverage_record_store import LoadedCoverageRecord
from booley.flows.sim.coverage_reference import (
    MAX_REFERENCE_BYTES,
    REFERENCE_SCHEMA,
    ResolvedCoverageQuery,
    open_coverage_record_reference_query,
)
from booley.flows.sim.coverage_reference_owner import (
    AuthenticatedCoverageOwner,
    authenticate_coverage_record_owner,
)
from booley.flows.sim.coverage_waiver_entries import point_source_lines_sha256
from booley.flows.sim.record import (
    SimulationProjection,
    SimulationRecordManifestView,
    decode_simulation_projection,
    resolve_artifact_reference,
)
from booley.flows.sim.record.codec import (
    UnsupportedSimulationRecordFormatError,
    raise_if_retired_schema,
)
from booley.flows.sim.record_reports import report_link_ancestor, target_report_directory

if TYPE_CHECKING:
    from booley.flows.sim.coverage_point_query import CoverageRecordMetadata
    from booley.flows.sim.coverage_sqlite import SqliteCoveragePointQuery


class CoverageAnalysisError(ValueError):
    """Coverage Record evidence cannot support advisory Coverage Analysis."""


@runtime_checkable
class CoverageSourceMetadata(Protocol):
    """Coverage Record metadata needed to load or verify a Target's source closure."""

    @property
    def target(self) -> CoverageTarget: ...
    @property
    def fingerprints(self) -> Mapping[str, FrozenJson]: ...
    @property
    def source_closure(self) -> Mapping[str, FrozenJson]: ...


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


def _open_validated_target_query(path: Path) -> SqliteCoveragePointQuery:
    from booley.flows.sim.coverage_sqlite import open_coverage_sqlite_query

    _safe_path(path)
    if path.name != "coverage.json" or path.parent.parent.name != "targets":
        raise CoverageAnalysisError("Supply the exact canonical Target coverage.json path")
    invocation = path.parent.parent.parent
    if invocation.parent.name != "sim" or not invocation.name.isdecimal():
        raise CoverageAnalysisError(
            "Coverage Record must belong to one numbered Simulation invocation"
        )
    schema = require_dict(json.loads(path.read_text(encoding="utf-8"))).get("$schema")
    try:
        raise_if_retired_schema(schema)
    except UnsupportedSimulationRecordFormatError as exc:
        raise exc.located(invocation) from None
    resolved = open_coverage_record_reference_query(path) if schema == REFERENCE_SCHEMA else None
    query = resolved.query if resolved is not None else open_coverage_sqlite_query(path)
    try:
        meta = query.metadata
        if str(meta.invocation["id"]) != invocation.name or path.parent != target_report_directory(
            invocation, meta.target.selector
        ):
            raise CoverageAnalysisError("Coverage Record identity disagrees with its exact path")
        projection = _projection(
            path.parent / "simulation.json", meta, coverage_expected=resolved is not None
        )
        if resolved is not None:
            authenticated = authenticate_coverage_record_owner(resolved)
            _reference_projection(path, projection, resolved, authenticated)
    except BaseException:
        query.close()
        raise
    return query


def open_coverage_record_query(path: Path) -> SqliteCoveragePointQuery:
    """Require an exact canonical path and open its validated ``coverage.sqlite`` query."""
    try:
        canonical = canonical_project_alias_path(path.absolute())
        return _open_validated_target_query(canonical)
    except UnsupportedSimulationRecordFormatError as exc:
        raise CoverageAnalysisError(str(exc)) from exc
    except (OSError, ValueError, BoundaryError) as exc:
        raise CoverageAnalysisError(
            f"Cannot analyze Coverage Record at {path}: {exc}. Use an exact retained, completed Coverage Record; fully pruned invocations cannot be analyzed."
        ) from exc


def read_coverage_record(path: Path) -> LoadedCoverageRecord:
    """Require an exact canonical path and hydrate its matching completed Coverage Record."""
    from booley.flows.sim.coverage_sqlite import hydrate_coverage_sqlite_record

    with open_coverage_record_query(path) as query:
        return hydrate_coverage_sqlite_record(query)


def _safe_path(path: Path) -> None:
    if ".." in path.parts or report_link_ancestor(path) is not None:
        raise CoverageAnalysisError(
            "Coverage Record and source paths must not contain links or traversal"
        )
    if not path.is_file():
        raise CoverageAnalysisError(f"Expected a retained regular file: {path}")


def _projection(
    path: Path, coverage_record: CoverageRecordMetadata, *, coverage_expected: bool
) -> SimulationProjection:
    _safe_path(path)
    try:
        projection = decode_simulation_projection(
            require_dict(json.loads(path.read_text(encoding="utf-8"))),
            coverage_expected=coverage_expected,
        )
    except UnsupportedSimulationRecordFormatError as exc:
        raise exc.located(path.parents[2]) from None
    expected = {
        "flow": "sim",
        "target": coverage_record.target.selector,
        "target_identity": coverage_record.target.identity,
        "collection": coverage_record.collection["status"],
        "evaluation": coverage_record.evaluation["status"],
    }
    if projection.document.get("complete") is not True or any(
        projection.document.get(key) != value for key, value in expected.items()
    ):
        raise CoverageAnalysisError(
            "Coverage Record lacks a matching completed Simulation projection"
        )
    return projection


def _reference_projection(
    public_path: Path,
    projection: SimulationProjection,
    resolved: ResolvedCoverageQuery,
    authenticated: AuthenticatedCoverageOwner,
) -> None:
    """Authenticate a Simulation projection through the completed sibling ``simulation.json``."""
    document = projection.document
    owner = str(resolved.reference.document["simulation_record_id"])
    if document.get("simulation_record_id") != owner:
        raise CoverageAnalysisError("Simulation Record projection owner disagrees")
    coverage_artifact = resolve_artifact_reference(
        document.get("coverage_record"),
        bases={"origin_target": public_path.parent},
        expected_kind="coverage_record_reference",
        expected_owner=owner,
        maximum=MAX_REFERENCE_BYTES,
    )
    if coverage_artifact.path != public_path:
        raise CoverageAnalysisError("Simulation Record projection pointers disagree")
    reference = resolved.reference.document
    view = SimulationRecordManifestView(authenticated.manifest)
    meta = resolved.query.metadata
    if (
        view.simulation_record_id != reference["simulation_record_id"]
        or authenticated.recovery.manifest_sha256 != reference["simulation_manifest_sha256"]
        or view.target.selector != meta.target.selector
        or view.target.identity != meta.target.identity
        or authenticated.recovery.coverage_reference != document.get("coverage_record")
    ):
        raise CoverageAnalysisError("Simulation Record manifest disagrees with reference")


def coverage_sources(
    coverage_record: CoverageSourceMetadata, project_root: Path
) -> CoverageSourceClosure | None:
    """Return the complete verified closure, or report-only on any mismatch."""
    from booley.flows.sim.coverage_json import content_digest
    from booley.flows.sim.coverage_provenance import coverage_digest
    from booley.targets.catalog import TargetCatalog
    from booley.targets.domain import FuseSocError

    try:
        catalog = TargetCatalog.build(project_root)
        handle = catalog.select(coverage_record.target.identity)
        _safe_path(handle.core_file)
        fingerprint = coverage_digest(
            {"core": handle.core_file.read_text(), "identity": handle.identity}
        )
        if fingerprint != coverage_record.fingerprints["target_definition"]:
            return None
        inspection = catalog.inspect(handle)
        expected = {"rtl": [], "testbench": []}
        files = {}
        root = project_root.resolve()
        for item in sorted(inspection.inputs, key=lambda item: item.path):
            path = project_root / item.path
            if path.suffix.lower() in {".fst", ".vcd"}:
                return None
            _safe_path(path)
            if not path.resolve().is_relative_to(root):
                return None
            category = "testbench" if "tb" in item.tags else "rtl"
            data = path.read_bytes()
            digest = content_digest(data)
            name = Path(item.path).as_posix()
            expected[category].append({"path": name, "sha256": digest})
            files[name] = {"category": category, "sha256": digest, "text": data.decode("utf-8")}
        for category in ("rtl", "testbench"):
            if (
                coverage_digest(expected[category])
                != coverage_record.fingerprints[category + "_sources"]
                or tuple(expected[category]) != coverage_record.source_closure[category]
            ):
                return None
        return CoverageSourceClosure(handle.identity, freeze_coverage_mapping(files))
    except (OSError, ValueError, FuseSocError):
        return None


def verified_source_snapshot(
    coverage_record: CoverageSourceMetadata, sources: CoverageSourceClosure | None
) -> CoverageSourceClosure | None:
    """Return a source snapshot only when every Coverage Record-bound digest agrees."""
    from booley.flows.sim.coverage_json import content_digest
    from booley.flows.sim.coverage_provenance import coverage_digest

    if sources is None or sources.target_identity != coverage_record.target.identity:
        return None
    expected = {}
    for category in ("rtl", "testbench"):
        records = cast(tuple[Mapping[str, str], ...], coverage_record.source_closure[category])
        if coverage_digest(records) != coverage_record.fingerprints[category + "_sources"]:
            return None
        for record in records:
            expected[record["path"]] = (category, record["sha256"])
    if set(expected) != set(sources.files):
        return None
    for path, (category, digest) in expected.items():
        item = sources.files[path]
        text = item.get("text") if isinstance(item, Mapping) else None
        if not isinstance(item, Mapping) or not isinstance(text, str):
            return None
        if (
            item.get("category") != category
            or item.get("sha256") != digest
            or content_digest(text.encode("utf-8")) != digest
        ):
            return None
    return CoverageSourceClosure(sources.target_identity, freeze_coverage_mapping(sources.files))
