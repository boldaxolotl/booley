"""Crash-safe storage for one durable Simulation Record.

The store deliberately knows nothing about process execution or Criteria.  It
owns the small append-only protocol which makes resume deterministic: a
manifest is published first, attempts are append-only, and ``result.json`` is
the sole completion marker for a work item.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar, cast

from booley.core.atomic_files import Durability, atomic_replace_bytes
from booley.flows.sim.record_layout import RECORD_DIRECTORY, refuse_older_manifest_path
from booley.flows.sim.record_reports import is_report_link

from .bundle_store import (
    SharedBuildRecovery,
    SimulatorBundleStore,
    attempt_directories,
    create_immutable,
    pre_sim_paths,
    read_record_bytes,
    require_safe_parents,
)
from .codec import (
    MANIFEST_MAX_BYTES,
    RECORD_MAX_BYTES,
    SimulationRecordIntegrityError,
    UnsupportedSimulationRecordFormatError,
    canonical_json_bytes,
    decode_simulation_attempt,
    decode_simulation_record_manifest,
    decode_simulation_result,
    encode_simulation_attempt,
    encode_simulation_record_manifest,
    encode_simulation_result,
    reads_simulation_record_documents,
    refuse_retired_document,
)
from .model import (
    BundleBuildAttempt,
    BundleBuildResult,
    SimulationAttempt,
    SimulationRecordDocument,
    SimulationRecordManifest,
    SimulationResult,
    SimulatorBundle,
    StrictGrade,
    aggregate_grade,
)
from .planning import manifest_digest
from .pre_sim_evidence import PreSimFiring, decode_pre_sim_firing

_T = TypeVar("_T", bound=SimulationRecordDocument)
_SUMMARY_SCHEMA = "booley.simulation-record-summary/v1"


@dataclass(frozen=True, slots=True)
class WorkItemRecovery:
    """Validated durable state for one manifest work item."""

    work_item_id: str
    state: str
    attempt_count: int
    result: SimulationResult | None


@dataclass(frozen=True, slots=True)
class SimulationRecordRecovery:
    """Manifest-ordered recovery classification."""

    items: tuple[WorkItemRecovery, ...]

    @property
    def complete(self) -> tuple[str, ...]:
        return tuple(item.work_item_id for item in self.items if item.state == "complete")

    @property
    def interrupted(self) -> tuple[str, ...]:
        return tuple(item.work_item_id for item in self.items if item.state == "interrupted")

    @property
    def pending(self) -> tuple[str, ...]:
        return tuple(item.work_item_id for item in self.items if item.state == "pending")


def _invocation_of(simulation_record_root: Path) -> Path | None:
    """The invocation directory holding ``<invocation>/targets/<target>/record``, if laid out so."""
    parents = simulation_record_root.parents
    if len(parents) > 2 and parents[1].name == "targets":
        return parents[2]
    return None


class SimulationRecordStore:
    """Append-only authoritative storage rooted at one ``record`` directory."""

    def __init__(self, simulation_record_directory: Path) -> None:
        self.bundle_store = SimulatorBundleStore(simulation_record_directory)
        self.root = self.bundle_store.root

    def _read(self, path: Path, *, limit: int) -> bytes:
        return read_record_bytes(path, limit=limit)

    def _decode_located(self, decode: Callable[[bytes], _T], path: Path, limit: int) -> _T:
        """Read and decode one record; a Booley 0.3.0 refusal names its invocation."""
        raw = self._read(path, limit=limit)
        try:
            return decode(raw)
        except UnsupportedSimulationRecordFormatError as exc:
            raise self._locate(exc) from None

    def _locate(
        self, refusal: UnsupportedSimulationRecordFormatError
    ) -> UnsupportedSimulationRecordFormatError:
        """The refusal naming this Record's invocation directory, when it has one."""
        invocation = _invocation_of(self.root)
        return refusal if invocation is None else refusal.located(invocation)

    @property
    def manifest_path(self) -> Path:
        return self.root / "manifest.json"

    @property
    def summary_path(self) -> Path:
        return self.root / "summary.json"

    def ensure_root(self) -> Path:
        return self.bundle_store.ensure_root()

    def publish_manifest(self, manifest: SimulationRecordManifest) -> str:
        raw = encode_simulation_record_manifest(manifest)
        require_safe_parents(self.manifest_path, self.root)
        create_immutable(self.manifest_path, raw)
        return manifest_digest(manifest)

    def load_manifest(self) -> SimulationRecordManifest:
        require_safe_parents(self.manifest_path, self.root)
        return self._decode_located(
            decode_simulation_record_manifest, self.manifest_path, MANIFEST_MAX_BYTES
        )

    def manifest_sha256(self) -> str:
        return manifest_digest(self.load_manifest())

    @contextmanager
    def mutation_lock(self) -> Iterator[None]:
        """Fail immediately when another scheduler owns this record."""
        with self.bundle_store.mutation_lock():
            yield

    def work_item_directory(self, work_item_id: str) -> Path:
        return self.bundle_store.work_item_directory(work_item_id)

    def allocate_attempt_directory(self, work_item_id: str, attempt_id: str) -> tuple[int, Path]:
        return self.bundle_store.allocate_attempt_directory(work_item_id, attempt_id)

    def allocate_build_attempt_directory(
        self, build_variant_id: str, build_attempt_id: str
    ) -> tuple[int, Path]:
        """Allocate one append-only record-owned shared build attempt."""
        return self.bundle_store.allocate_build_attempt_directory(
            build_variant_id, build_attempt_id
        )

    def publish_attempt(self, directory: Path, attempt: SimulationAttempt) -> Path:
        return self._publish(directory / "attempt.json", attempt, encode_simulation_attempt)

    def publish_build_attempt(self, directory: Path, attempt: BundleBuildAttempt) -> Path:
        return self.bundle_store.publish_build_attempt(directory, attempt)

    def publish_bundle_manifest(self, directory: Path, bundle: SimulatorBundle) -> Path:
        return self.bundle_store.publish_bundle_manifest(directory, bundle)

    def publish_build_result(self, directory: Path, result: BundleBuildResult) -> Path:
        return self.bundle_store.publish_build_result(directory, result)

    def recover_shared_build(
        self, build_variant_id: str, producer_invocation_id: int
    ) -> SharedBuildRecovery | None:
        """Return the one settled build of this invocation, if its records state one."""
        return self.bundle_store.recover_shared_build(build_variant_id, producer_invocation_id)

    def publish_result(self, work_item_id: str, result: SimulationResult) -> Path:
        path = self.work_item_directory(work_item_id) / "result.json"
        return self._publish(path, result, encode_simulation_result)

    def publish_pre_sim_evidence(
        self,
        directory: Path,
        ordinal: int,
        raw: bytes,
        *,
        on_published: Callable[[], None] | None = None,
    ) -> Path:
        """Durably create a contained attempt sidecar without replacing an existing firing."""
        return self.bundle_store.publish_pre_sim_evidence(
            directory, ordinal, raw, on_published=on_published
        )

    def latest_attempt(self, work_item_id: str) -> SimulationAttempt | None:
        """Load the final validated attempt for an interrupted work item."""
        attempts = attempt_directories(self.work_item_directory(work_item_id) / "attempts")
        if not attempts or not (attempts[-1] / "attempt.json").exists():
            return None
        return decode_simulation_attempt(
            self._read(attempts[-1] / "attempt.json", limit=RECORD_MAX_BYTES)
        )

    def interrupted_attempts(
        self, recovery: SimulationRecordRecovery
    ) -> dict[str, Mapping[str, object]]:
        """The latest attempt document of each interrupted work item."""
        return {
            work_item_id: attempt.document
            for work_item_id in recovery.interrupted
            if (attempt := self.latest_attempt(work_item_id)) is not None
        }

    def read_attempt(self, directory: Path) -> SimulationAttempt:
        """Read one immutable contained attempt through the storage boundary."""
        return decode_simulation_attempt(
            self._read(directory / "attempt.json", limit=RECORD_MAX_BYTES)
        )

    def pre_sim_references(self, directory: Path) -> list[dict[str, object]]:
        """Read contained immutable sidecars in their ordinal order."""
        return self.bundle_store.pre_sim_references(directory)

    @reads_simulation_record_documents
    def _attempt_firings(self, directory: Path, terminal: bool) -> tuple[PreSimFiring, ...]:
        """Parse one attempt's sidecars."""
        if not (directory / "attempt.json").exists():
            return ()
        firings: list[PreSimFiring] = []
        for ordinal, path in enumerate(pre_sim_paths(directory), start=1):
            raw = self._read(path, limit=MANIFEST_MAX_BYTES)
            firing = PreSimFiring(self.manifest_path, path, decode_pre_sim_firing(raw), terminal)
            if firing.document["ordinal"] != ordinal or path.name != f"{ordinal:04d}.json":
                raise SimulationRecordIntegrityError("Pre-Sim Commands ordinal disagrees")
            firings.append(firing)
        return tuple(firings)

    def _simulation_record_firings(
        self, manifest: SimulationRecordManifest, recovery: SimulationRecordRecovery
    ) -> tuple[PreSimFiring, ...]:
        """Read every retained attempt's firings, marking those the scan found terminal."""
        items = cast(tuple[Mapping[str, object], ...], manifest.document["work_items"])
        firings: list[PreSimFiring] = []
        for item, recovered in zip(items, recovery.items, strict=True):
            work_item_dir = self.bundle_store.work_item_directory(cast(str, item["work_item_id"]))
            directories = attempt_directories(work_item_dir / "attempts")
            for directory in directories:
                # The scan proved a result binds the final attempt, so only it is terminal.
                terminal = recovered.result is not None and directory == directories[-1]
                firings.extend(self._attempt_firings(directory, terminal))
        return tuple(firings)

    def _publish(self, path: Path, value: _T, encoder: Callable[[_T], bytes]) -> Path:
        require_safe_parents(path, self.root)
        create_immutable(path, encoder(value))
        return path

    def scan(
        self, manifest: SimulationRecordManifest | None = None, manifest_sha256: str | None = None
    ) -> SimulationRecordRecovery:
        """Recover work item state without reading Pre-Sim sidecars.

        ``manifest_sha256`` is the authenticated digest of the passed ``manifest``;
        callers that already hold it supply it instead of recomputing it.
        """
        manifest = manifest or self.load_manifest()
        manifest_sha256 = manifest_sha256 or manifest_digest(manifest)
        expected_workload = cast(Mapping[str, str], manifest.document["fingerprints"])[
            "workload_sha256"
        ]
        items = cast(tuple[Mapping[str, object], ...], manifest.document["work_items"])
        recovered = tuple(
            self._scan_item(item, manifest_sha256, expected_workload) for item in items
        )
        return SimulationRecordRecovery(recovered)

    def _scan_item(
        self, work_item: Mapping[str, object], manifest_sha256: str, workload_sha256: str
    ) -> WorkItemRecovery:
        work_item_id = cast(str, work_item["work_item_id"])
        directory = self.bundle_store.work_item_directory(work_item_id)
        attempts_root = directory / "attempts"
        attempts = attempt_directories(attempts_root)
        decoded_attempts: list[SimulationAttempt] = []
        for ordinal, attempt_directory in enumerate(attempts, start=1):
            self._refuse_previous_snapshot(attempt_directory)
            attempt_path = attempt_directory / "attempt.json"
            if not attempt_path.exists() and not is_report_link(attempt_path):
                continue
            attempt = self.read_attempt(attempt_directory)
            document = attempt.document
            if (
                document["work_item_id"] != work_item_id
                or document["attempt_ordinal"] != ordinal
                or document["manifest_sha256"] != manifest_sha256
                or document["workload_sha256"] != workload_sha256
            ):
                raise SimulationRecordIntegrityError(
                    f"attempt identity disagrees for {work_item_id} ordinal {ordinal}"
                )
            _require_attempt_directory_name(attempt_directory, attempt)
            decoded_attempts.append(attempt)
        result_path = directory / "result.json"
        if result_path.exists() or is_report_link(result_path):
            result = self._scan_result(
                result_path,
                work_item_id,
                manifest_sha256,
                workload_sha256,
                attempts,
                decoded_attempts,
            )
            return WorkItemRecovery(work_item_id, "complete", len(attempts), result)
        state = "interrupted" if attempts else "pending"
        return WorkItemRecovery(work_item_id, state, len(attempts), None)

    def _refuse_previous_snapshot(self, attempt_directory: Path) -> None:
        """Refuse an attempt that holds an older Booley's executable snapshot."""
        path = attempt_directory / "snapshot" / "snapshot.json"
        if path.exists() or is_report_link(path):
            self._decode_located(refuse_retired_document, path, MANIFEST_MAX_BYTES)

    def _scan_result(
        self,
        path: Path,
        work_item_id: str,
        manifest_sha256: str,
        workload_sha256: str,
        attempts: tuple[Path, ...],
        decoded_attempts: list[SimulationAttempt],
    ) -> SimulationResult:
        result = self._decode_located(decode_simulation_result, path, RECORD_MAX_BYTES)
        document = result.document
        if (
            document["work_item_id"] != work_item_id
            or document["manifest_sha256"] != manifest_sha256
            or document["workload_sha256"] != workload_sha256
        ):
            raise SimulationRecordIntegrityError(f"result identity disagrees for {work_item_id}")
        if not decoded_attempts or decoded_attempts[-1].document["attempt_ordinal"] != len(
            attempts
        ):
            raise SimulationRecordIntegrityError("result has no published attempt")
        final_attempt = decoded_attempts[-1].document
        if (
            document["attempt_id"] != final_attempt["attempt_id"]
            or document["attempt_ordinal"] != final_attempt["attempt_ordinal"]
        ):
            raise SimulationRecordIntegrityError(
                "result does not bind the final published attempt"
            )
        return result

    def publish_summary(
        self,
        manifest: SimulationRecordManifest,
        manifest_sha256: str,
        *,
        complete: bool,
        aggregate_grade_value: str,
        completed: Sequence[str],
        interrupted: Sequence[str],
        pending: Sequence[str],
    ) -> Mapping[str, object]:
        """Atomically write ``summary.json`` from already-recovered state without scanning."""
        document: dict[str, object] = {
            "$schema": _SUMMARY_SCHEMA,
            "simulation_record_id": manifest.document["simulation_record_id"],
            "manifest_sha256": manifest_sha256,
            "workload_sha256": cast(Mapping[str, str], manifest.document["fingerprints"])[
                "workload_sha256"
            ],
            "complete": complete,
            "aggregate_grade": aggregate_grade_value,
            "completed": list(completed),
            "interrupted": list(interrupted),
            "pending": list(pending),
        }
        raw = canonical_json_bytes(document)
        if len(raw) > MANIFEST_MAX_BYTES:
            raise SimulationRecordIntegrityError("summary exceeds size ceiling")
        require_safe_parents(self.summary_path, self.root)
        atomic_replace_bytes(self.summary_path, raw, durability=Durability.NONE)
        return cast(Mapping[str, object], json.loads(raw))

    def regenerate_summary(
        self, manifest: SimulationRecordManifest | None = None, manifest_sha256: str | None = None
    ) -> Mapping[str, object]:
        """Regenerate the projection; ``manifest_sha256`` is the digest of the passed manifest."""
        manifest = manifest or self.load_manifest()
        manifest_sha256 = manifest_sha256 or manifest_digest(manifest)
        recovery = self.scan(manifest, manifest_sha256)
        grades = tuple(
            cast(str, item.result.document["grade"])
            for item in recovery.items
            if item.result is not None
        )
        valid_grades = {grade.value for grade in StrictGrade}
        if not all(isinstance(grade, str) and grade in valid_grades for grade in grades):
            raise SimulationRecordIntegrityError("Simulation Result grade is invalid")
        complete = not recovery.pending and not recovery.interrupted
        return self.publish_summary(
            manifest,
            manifest_sha256,
            complete=complete,
            aggregate_grade_value=aggregate_grade(grades, complete=complete),
            completed=recovery.complete,
            interrupted=recovery.interrupted,
            pending=recovery.pending,
        )


def collect_pre_sim_firings(*manifest_paths: Path) -> tuple[PreSimFiring, ...]:
    """Read each named record's Pre-Sim firings; the only entry that does.

    Deduplicates by full firing identity ``(campaign_id, work_item_id,
    attempt_id, ordinal)``.  Each distinct manifest path is scanned once, in the
    order given.
    """
    firings = {}
    for path in dict.fromkeys(Path(path).absolute() for path in manifest_paths):
        refuse_older_manifest_path(path)
        if path.name != "manifest.json" or path.parent.name != RECORD_DIRECTORY:
            raise SimulationRecordIntegrityError("expected exact Simulation Record manifest path")
        store = SimulationRecordStore(path.parent)
        manifest = store.load_manifest()
        recovery = store.scan(manifest, manifest_digest(manifest))
        for firing in store._simulation_record_firings(manifest, recovery):
            firings[firing.key] = firing
    return tuple(firings.values())


def _require_attempt_directory_name(directory: Path, attempt: SimulationAttempt) -> None:
    """Refuse an attempt stored under a directory its own ordinal and id do not name."""
    document = attempt.document
    if directory.name != f"{document['attempt_ordinal']:04d}-{document['attempt_id']}":
        raise SimulationRecordIntegrityError("hook attempt directory owner disagrees")


__all__ = [
    "SharedBuildRecovery",
    "SimulationRecordRecovery",
    "SimulationRecordStore",
    "WorkItemRecovery",
]
