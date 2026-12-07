"""Manifest-independent Simulator Bundle and attempt storage.

This module owns durable storage for Simulator Bundle builds, shared-build
recovery, explicit record-root creation, record mutation locking, staged temp
cleanup, Pre-Sim Commands sidecars, and manifest-free work-item and attempt
directory allocation.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar, cast

from booley.core.atomic_files import Durability, atomic_replace_bytes
from booley.core.directories import make_directories
from booley.core.file_lock import nonblocking_file_lock
from booley.flows.artifact_durability import discard_published_staging, discard_staged_files
from booley.flows.sim.record_files import read_bounded, read_json_object
from booley.flows.sim.record_reports import is_report_link

from .codec import (
    MANIFEST_MAX_BYTES,
    RECORD_MAX_BYTES,
    SimulationRecordIntegrityError,
    decode_bundle_build_attempt,
    decode_bundle_build_result,
    decode_simulator_bundle,
    encode_bundle_build_attempt,
    encode_bundle_build_result,
    encode_simulator_bundle,
    reads_simulation_record_documents,
    validate_relative_path,
)
from .model import BundleBuildAttempt, BundleBuildResult, SimulationRecordDocument, SimulatorBundle
from .pre_sim_evidence import pre_sim_reference

_BUNDLE_MANIFEST_PATH = "evidence/bundle.json"

_T = TypeVar("_T", bound=SimulationRecordDocument)
_HEX16 = re.compile(r"[0-9a-f]{16}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_WORK_ITEM_ORDINAL = re.compile(r"[0-9]{4}")
_STAGED_TMP = re.compile(r"\..+\.[0-9a-f]{16}\.tmp")


@dataclass(frozen=True, slots=True)
class SharedBuildRecovery:
    """One settled shared build of an invocation, as its records state it."""

    directory: Path
    attempt: BundleBuildAttempt
    result: BundleBuildResult
    bundle: SimulatorBundle | None
    build_execution: Mapping[str, object] | None


def require_safe_parents(path: Path, root: Path) -> None:
    """Ensure *path* stays within *root* and crosses no symlink or report link."""
    absolute = path.absolute()
    root_absolute = root.absolute()
    if ".." in absolute.parts or ".." in root_absolute.parts:
        raise SimulationRecordIntegrityError(f"record path escapes store: {path}")
    try:
        Path(os.path.normcase(absolute)).relative_to(Path(os.path.normcase(root_absolute)))
    except ValueError as exc:
        raise SimulationRecordIntegrityError(f"record path escapes store: {path}") from exc
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current /= component
        if is_report_link(current):
            raise SimulationRecordIntegrityError(f"record path contains a link: {current}")


def create_immutable(path: Path, raw: bytes) -> None:
    """Atomically create *path* without replacing an existing entry."""
    if os.path.lexists(path):
        raise FileExistsError(path)
    atomic_replace_bytes(path, raw, durability=Durability.NONE)


def _discard_staged_temp_files(root: Path, *, summary_dir: Path | None = None) -> None:
    """Remove leftover staged temporary files under *root*."""
    summary_parent = root if summary_dir is None else summary_dir
    for staged in root.rglob(".*.tmp"):
        if staged.is_symlink() or not staged.is_file():
            continue
        if _STAGED_TMP.fullmatch(staged.name) is None and not (
            staged.parent == summary_parent and staged.name.startswith(".summary.json.")
        ):
            continue
        if os.name == "nt":
            with suppress(OSError):
                staged.chmod(stat.S_IWRITE)
        staged.unlink(missing_ok=True)


def read_record_bytes(path: Path, *, limit: int) -> bytes:
    """Discard any staged temp twin of *path* and read bounded bytes."""
    discard_published_staging(path)
    return read_bounded(path, limit=limit, error=SimulationRecordIntegrityError)


def attempt_directories(root: Path) -> tuple[Path, ...]:
    """Enumerate and validate sequential numbered attempt directories under *root*."""
    if is_report_link(root):
        raise SimulationRecordIntegrityError(f"invalid attempts directory: {root}")
    if not root.exists():
        return ()
    if not root.is_dir():
        raise SimulationRecordIntegrityError(f"invalid attempts directory: {root}")
    children = sorted(root.iterdir(), key=lambda item: item.name)
    for ordinal, child in enumerate(children, start=1):
        prefix = f"{ordinal:04d}-"
        if not child.name.startswith(prefix) or is_report_link(child) or not child.is_dir():
            raise SimulationRecordIntegrityError(f"invalid attempt directory: {child}")
    return tuple(children)


def pre_sim_paths(directory: Path) -> list[Path]:
    """Return sorted Pre-Sim Commands sidecar paths under *directory*."""
    root = directory / "pre-sim"
    if is_report_link(root) or (root.exists() and not root.is_dir()):
        raise SimulationRecordIntegrityError("invalid Pre-Sim Commands evidence directory")
    paths = sorted(root.glob("*.json"))
    if len(paths) > 4096:
        raise SimulationRecordIntegrityError("too many Pre-Sim Commands firings")
    return paths


def _variant_digest(build_variant_id: str) -> str:
    prefix, separator, digest = build_variant_id.partition(":")
    if prefix != "variant" or separator != ":" or _HEX64.fullmatch(digest) is None:
        raise SimulationRecordIntegrityError("invalid shared build variant identity")
    return digest


def _work_item_directory_name(work_item_id: str) -> str:
    if not isinstance(work_item_id, str):
        raise SimulationRecordIntegrityError(f"invalid work item identity {work_item_id!r}")
    prefix, sep1, rest = work_item_id.partition(":")
    ordinal_text, sep2, digest = rest.partition(":")
    if (
        prefix != "item"
        or sep1 != ":"
        or sep2 != ":"
        or _WORK_ITEM_ORDINAL.fullmatch(ordinal_text) is None
    ):
        raise SimulationRecordIntegrityError(f"invalid work item identity {work_item_id!r}")
    name = f"{int(ordinal_text) + 1:04d}-{digest}"
    if "/" in name or "\\" in name:
        raise SimulationRecordIntegrityError(
            f"work-item directory name {name!r} is not one contained path component"
        )
    if _HEX16.fullmatch(digest) is None:
        raise SimulationRecordIntegrityError(f"invalid work item identity {work_item_id!r}")
    return name


def _load_build_execution(directory: Path, result: Mapping[str, object]) -> Mapping[str, object]:
    references = cast(tuple[Mapping[str, object], ...], result["evidence"])
    (match,) = [item for item in references if item["kind"] == "simulation_build_execution"]
    relative = validate_relative_path(match["path"])
    path = directory / relative
    require_safe_parents(path, directory)
    discard_published_staging(path)
    document = read_json_object(path, limit=RECORD_MAX_BYTES, error=SimulationRecordIntegrityError)
    if document.get("$schema") != "booley.simulation-build-execution/v1":
        raise SimulationRecordIntegrityError("build execution evidence schema disagrees")
    return document


class SimulatorBundleStore:
    """Manifest-free storage for Simulator Bundles, attempt directories, and Pre-Sim sidecars."""

    def __init__(self, simulation_record_directory: Path) -> None:
        self.root = simulation_record_directory.absolute()

    def ensure_root(self) -> Path:
        """Create the record root directory after checking link-traversal safety."""
        require_safe_parents(self.root, self.root)
        if self.root.exists() and not self.root.is_dir():
            raise SimulationRecordIntegrityError(f"record root is not a directory: {self.root}")
        make_directories(self.root)
        return self.root

    @contextmanager
    def mutation_lock(self) -> Iterator[None]:
        """Fail immediately when another scheduler owns this record.

        Holding it, discard the staged files a killed publication left in the
        record and its Target directory: only the lock holder writes there.
        """
        require_safe_parents(self.root, self.root)
        if not self.root.is_dir():
            raise SimulationRecordIntegrityError("Simulation Record directory disappeared")
        path = self.root / ".lock"
        require_safe_parents(path, self.root)
        with path.open("a+", encoding="utf-8") as stream, nonblocking_file_lock(stream):
            discard_staged_files(self.root.parent)
            _discard_staged_temp_files(self.root.parent, summary_dir=self.root)
            yield

    def work_item_directory(self, work_item_id: str) -> Path:
        """Derive the work-item directory purely from *work_item_id* without disk I/O."""
        return self.root / "work-items" / _work_item_directory_name(work_item_id)

    def _allocate_numbered_directory(
        self, attempts: Path, entry_id: str, *, ceiling_message: str
    ) -> tuple[int, Path]:
        if (
            not isinstance(entry_id, str)
            or not entry_id
            or entry_id != entry_id.strip()
            or "/" in entry_id
            or "\\" in entry_id
            or "\x00" in entry_id
        ):
            raise SimulationRecordIntegrityError(f"invalid attempt identity {entry_id!r}")
        require_safe_parents(attempts, self.root)
        make_directories(attempts)
        existing = attempt_directories(attempts)
        ordinal = len(existing) + 1
        if ordinal > 9_999:
            raise SimulationRecordIntegrityError(ceiling_message)
        name = f"{ordinal:04d}-{entry_id}"
        validate_relative_path(name)
        path = attempts / name
        require_safe_parents(path, self.root)
        path.mkdir(mode=0o700)
        return ordinal, path

    def allocate_attempt_directory(self, work_item_id: str, attempt_id: str) -> tuple[int, Path]:
        """Allocate one append-only work-item attempt directory."""
        attempts = self.work_item_directory(work_item_id) / "attempts"
        return self._allocate_numbered_directory(
            attempts, attempt_id, ceiling_message="work-item attempt ceiling exceeded"
        )

    def allocate_build_attempt_directory(
        self, build_variant_id: str, build_attempt_id: str
    ) -> tuple[int, Path]:
        """Allocate one append-only record-owned shared build attempt."""
        digest = _variant_digest(build_variant_id)
        attempts = self.root / "build-variants" / digest / "attempts"
        return self._allocate_numbered_directory(
            attempts, build_attempt_id, ceiling_message="shared build attempt ceiling exceeded"
        )

    def _publish(self, path: Path, value: _T, encoder: Callable[[_T], bytes]) -> Path:
        require_safe_parents(path, self.root)
        create_immutable(path, encoder(value))
        return path

    def publish_build_attempt(self, directory: Path, attempt: BundleBuildAttempt) -> Path:
        """Publish ``build-attempt.json`` immutably under *directory*."""
        return self._publish(
            directory / "build-attempt.json", attempt, encode_bundle_build_attempt
        )

    def publish_bundle_manifest(self, directory: Path, bundle: SimulatorBundle) -> Path:
        """Publish ``evidence/bundle.json`` immutably under *directory*."""
        return self._publish(directory / _BUNDLE_MANIFEST_PATH, bundle, encode_simulator_bundle)

    def publish_build_result(self, directory: Path, result: BundleBuildResult) -> Path:
        """Publish ``build-result.json`` immutably under *directory*."""
        return self._publish(directory / "build-result.json", result, encode_bundle_build_result)

    @reads_simulation_record_documents
    def recover_shared_build(
        self, build_variant_id: str, producer_invocation_id: int
    ) -> SharedBuildRecovery | None:
        """Return the one settled build of this invocation, if its records state one."""
        digest = _variant_digest(build_variant_id)
        attempts_root = self.root / "build-variants" / digest / "attempts"
        require_safe_parents(attempts_root, self.root)
        attempts = attempt_directories(attempts_root)
        recovered: list[SharedBuildRecovery] = []
        for directory in attempts:
            candidate = self._recover_shared_attempt(directory, producer_invocation_id)
            if candidate is not None:
                recovered.append(candidate)
        if len(recovered) > 1:
            raise SimulationRecordIntegrityError(
                "multiple settled shared builds exist for one variant/invocation"
            )
        return recovered[0] if recovered else None

    def _recover_shared_attempt(
        self, directory: Path, invocation_id: int
    ) -> SharedBuildRecovery | None:
        attempt_path = directory / "build-attempt.json"
        if not attempt_path.exists() and not is_report_link(attempt_path):
            return None
        attempt = decode_bundle_build_attempt(
            read_record_bytes(attempt_path, limit=RECORD_MAX_BYTES)
        )
        result_path = directory / "build-result.json"
        if not result_path.exists() and not is_report_link(result_path):
            return None
        result = decode_bundle_build_result(read_record_bytes(result_path, limit=RECORD_MAX_BYTES))
        if attempt.document["producer_invocation_id"] != invocation_id:
            return None
        state = result.document["state"]
        if state == "infrastructure_error":
            return None
        if state == "design_failure":
            return SharedBuildRecovery(directory, attempt, result, None, None)
        if state != "ready":
            raise SimulationRecordIntegrityError(f"unexpected shared build state {state!r}")
        return SharedBuildRecovery(
            directory,
            attempt,
            result,
            self._load_shared_bundle(directory, result),
            _load_build_execution(directory, result.document),
        )

    def _load_shared_bundle(self, directory: Path, result: BundleBuildResult) -> SimulatorBundle:
        binding = cast(Mapping[str, object], result.document["bundle"])
        relative = validate_relative_path(binding["manifest_path"])
        path = directory / relative
        require_safe_parents(path, directory)
        return decode_simulator_bundle(read_record_bytes(path, limit=MANIFEST_MAX_BYTES))

    def publish_pre_sim_evidence(
        self,
        directory: Path,
        ordinal: int,
        raw: bytes,
        *,
        on_published: Callable[[], None] | None = None,
    ) -> Path:
        """Durably create a contained attempt sidecar without replacing an existing firing."""
        path = directory / "pre-sim" / f"{ordinal:04d}.json"
        require_safe_parents(path, self.root)
        if len(raw) > MANIFEST_MAX_BYTES:
            raise SimulationRecordIntegrityError("Pre-Sim Commands evidence exceeds byte limit")
        create_immutable(path, raw)
        if on_published is not None:
            on_published()
        return path

    def pre_sim_references(self, directory: Path) -> list[dict[str, object]]:
        """Read contained immutable sidecars in their ordinal order."""
        require_safe_parents(directory, self.root)
        return [
            pre_sim_reference(
                path,
                read_record_bytes(path, limit=MANIFEST_MAX_BYTES),
                directory.name.split("-", 1)[1],
            )
            for path in pre_sim_paths(directory)
        ]


__all__ = [
    "SharedBuildRecovery",
    "SimulatorBundleStore",
    "attempt_directories",
    "create_immutable",
    "pre_sim_paths",
    "read_record_bytes",
    "require_safe_parents",
]
