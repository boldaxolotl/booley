"""Versioned ``simulation.json`` checkpoint schema, recovery decoder, and atomic writer."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from booley.core import boundary
from booley.core.atomic_files import Durability, atomic_replace_bytes
from booley.flows.sim import faults
from booley.flows.sim.mode import SimulationMode
from booley.flows.sim.record_files import read_json_object
from booley.flows.sim.record_reports import report_link_ancestor

from .artifact_reference import build_artifact_reference, encode_artifact_reference
from .codec import (
    MANIFEST_MAX_BYTES,
    MANIFEST_SCHEMA,
    OlderBooleyRecordError,
    SimulationRecordIntegrityError,
    canonical_json_bytes,
    decode_simulation_record_manifest,
    raise_if_retired,
)
from .model import SimulationAttempt, SimulationRecordManifest, SimulationResult
from .planning import manifest_digest
from .projection import SIMULATION_CHECKPOINT_SCHEMA, SIMULATION_PROJECTION_SCHEMA

CHECKPOINT_MAX_BYTES = 64 * 1024 * 1024  # 16 MiB manifest + 1,000 results + 4,000 observations
_MAX_INLINE_EVIDENCE_BYTES = 4 * 1024
_MAX_INLINE_DIAGNOSTICS_BYTES = 4 * 1024
_REQUIRED_EVIDENCE_KINDS = frozenset({"live_run_log", "trace", "coverage_record_manifest"})
_TRACE_WARNING_CODE = "trace_conversion"
_ELAB_ONLY_MODES = frozenset(
    {SimulationMode.ELAB_ONLY.value, SimulationMode.ELAB_ONLY_STANDALONE.value}
)
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CheckpointWorkItemRecovery:
    work_item_id: str
    state: str
    attempt_count: int
    active_attempt: Mapping[str, object] | None = None
    result: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class CheckpointRecovery:
    simulation_record_id: str
    manifest_sha256: str
    checkout_root: str
    complete: bool
    coverage_reference: Mapping[str, object] | None
    items: tuple[CheckpointWorkItemRecovery, ...]
    document: Mapping[str, object]

    @property
    def completed(self) -> tuple[str, ...]:
        return tuple(i.work_item_id for i in self.items if i.state == "complete")

    @property
    def interrupted(self) -> tuple[str, ...]:
        return tuple(i.work_item_id for i in self.items if i.state == "interrupted")

    @property
    def pending(self) -> tuple[str, ...]:
        return tuple(i.work_item_id for i in self.items if i.state == "pending")

    @property
    def interrupted_attempts(self) -> dict[str, Mapping[str, object]]:
        return {
            i.work_item_id: {"simulation_record_id": self.simulation_record_id, **i.active_attempt}
            for i in self.items
            if i.state == "interrupted" and i.active_attempt is not None
        }


def _thaw(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(k): _thaw(v) for k, v in value.items()}
    return [_thaw(v) for v in value] if isinstance(value, tuple | list) else value


_ATTEMPT_DOC_KEYS = (
    "attempt_id",
    "attempt_ordinal",
    "producer_invocation_id",
    "child_execution_id",
    "run_directory",
    "started_at",
)


def _attempt_doc(attempt: SimulationAttempt | Mapping[str, object]) -> dict[str, object]:
    d = attempt.document if isinstance(attempt, SimulationAttempt) else attempt
    return {k: _thaw(d[k]) for k in _ATTEMPT_DOC_KEYS}


def _is_required_evidence(item: object) -> bool:
    return (
        isinstance(item, Mapping) and boundary.as_str(item.get("kind")) in _REQUIRED_EVIDENCE_KINDS
    )


def _is_required_diagnostic(item: object) -> bool:
    return isinstance(item, Mapping) and item.get("code") == _TRACE_WARNING_CODE


def _bound_result_list(
    out: dict[str, object],
    key: str,
    max_bytes: int,
    *,
    is_required: Callable[[object], bool],
    drop_kind: str | None = None,
) -> None:
    items = out.get(key)
    if not isinstance(items, list) or len(canonical_json_bytes(items)) <= max_bytes:
        return
    required_indices = {i for i, item in enumerate(items) if is_required(item)}
    kept_indices = set(required_indices)
    used = 2 + sum(len(canonical_json_bytes(items[i])) for i in required_indices)
    for i, item in enumerate(items):
        if i in required_indices:
            continue
        if drop_kind is not None and isinstance(item, Mapping) and item.get("kind") == drop_kind:
            continue
        item_size = len(canonical_json_bytes(item))
        if used + item_size > max_bytes:
            break
        kept_indices.add(i)
        used += item_size
    kept = [item for i, item in enumerate(items) if i in kept_indices]
    out[key] = kept
    if (omitted := len(items) - len(kept)) > 0:
        out[f"{key}_omitted"] = omitted


def _result_doc(result: SimulationResult | Mapping[str, object]) -> dict[str, object]:
    d = result.document if isinstance(result, SimulationResult) else result
    out = cast(dict[str, object], _thaw(d))
    for k in ("$schema", "simulation_record_id", "manifest_sha256", "workload_sha256"):
        out.pop(k, None)
    for k in ("work_item_id", "build_result", "bundle_verification", "runtime_inputs"):
        out.pop(k, None)
    _bound_result_list(
        out,
        "evidence",
        _MAX_INLINE_EVIDENCE_BYTES,
        is_required=_is_required_evidence,
        drop_kind="declared_output",
    )
    _bound_result_list(
        out, "diagnostics", _MAX_INLINE_DIAGNOSTICS_BYTES, is_required=_is_required_diagnostic
    )
    return out


def _build_payload(manifest: SimulationRecordManifest, checkout_root: Path) -> dict[str, object]:
    p = cast(dict[str, object], _thaw(manifest.document))
    base = {"state": "pending", "attempt_count": 0, "active_attempt": None, "result": None}
    p["$schema"] = SIMULATION_CHECKPOINT_SCHEMA
    p["manifest_sha256"] = manifest_digest(manifest)
    p["checkout_root"] = str(checkout_root.resolve())
    p["work_items"] = [it | base for it in cast(list[dict[str, object]], p["work_items"])]
    p["coverage_reference"] = None
    return p


_VALID_ITEM_STATES = frozenset({"pending", "running", "complete"})


def _optional_mapping(value: object, *, field: str) -> Mapping[str, object] | None:
    return None if value is None else boundary.require_dict(value, field=field)


def _decode_item(raw: object) -> CheckpointWorkItemRecovery:
    it = boundary.require_dict(raw, field="checkpoint work item")
    wid = boundary.require_str_value(it.get("work_item_id"), field="work_item_id")
    raw_st = boundary.require_str_value(it.get("state"), field="state")
    if raw_st not in _VALID_ITEM_STATES:
        raise SimulationRecordIntegrityError(f"invalid checkpoint work item state {raw_st!r}")
    n = boundary.require_int(it.get("attempt_count"), field="attempt_count")
    if n < 0:
        raise SimulationRecordIntegrityError("checkpoint attempt_count must be >= 0")
    act = _optional_mapping(it.get("active_attempt"), field="active_attempt")
    if act is not None:
        missing = [k for k in _ATTEMPT_DOC_KEYS if k not in act]
        if missing:
            raise SimulationRecordIntegrityError(
                f"checkpoint active_attempt missing required field {missing[0]!r}"
            )
    res = _optional_mapping(it.get("result"), field="result")
    if raw_st == "complete" and res is None:
        raise SimulationRecordIntegrityError(
            "complete checkpoint work item requires result object"
        )
    st = "complete" if raw_st == "complete" else "pending"
    if st == "pending" and (raw_st == "running" or n > 0):
        st = "interrupted"
    return CheckpointWorkItemRecovery(wid, st, n, act, res)


_CHECKPOINT_ENVELOPE_KEYS = frozenset({"manifest_sha256", "checkout_root", "coverage_reference"})
_CHECKPOINT_ITEM_KEYS = frozenset({"state", "attempt_count", "active_attempt", "result"})


def decode_simulation_checkpoint(document: Mapping[str, object]) -> CheckpointRecovery:
    """Decode a ``simulation.json`` envelope containing a versioned checkpoint."""
    rstr = boundary.require_str_value
    try:
        env = boundary.require_dict(document, field="simulation.json")
        raise_if_retired(env)
        raw_cp = env.get("checkpoint")
        if raw_cp is None:
            raise SimulationRecordIntegrityError(
                "simulation.json has no versioned checkpoint and cannot be resumed; start a fresh run"
            )
        cp = boundary.require_dict(raw_cp, field="checkpoint")
        if cp.get("$schema") != SIMULATION_CHECKPOINT_SCHEMA:
            raise SimulationRecordIntegrityError("unsupported simulation checkpoint schema")
        complete = boundary.require_bool_value(env.get("complete"), field="complete")
        raw_items = boundary.require_list(cp.get("work_items"), field="work_items")
        return CheckpointRecovery(
            rstr(cp.get("simulation_record_id"), field="simulation_record_id"),
            rstr(cp.get("manifest_sha256"), field="manifest_sha256"),
            rstr(cp.get("checkout_root"), field="checkout_root"),
            complete,
            _optional_mapping(cp.get("coverage_reference"), field="coverage_reference"),
            tuple(_decode_item(i) for i in raw_items),
            cp,
        )
    except boundary.BoundaryError as exc:
        raise SimulationRecordIntegrityError(str(exc)) from exc


def checkpoint_manifest(recovery: CheckpointRecovery) -> SimulationRecordManifest:
    """Reconstruct and verify the canonical manifest stored in *recovery*."""
    doc = {k: _thaw(v) for k, v in recovery.document.items() if k not in _CHECKPOINT_ENVELOPE_KEYS}
    doc["$schema"] = MANIFEST_SCHEMA
    raw_items = doc.get("work_items")
    if not isinstance(raw_items, list):
        raise SimulationRecordIntegrityError("checkpoint work_items must be a list")
    doc["work_items"] = [
        {k: v for k, v in item.items() if k not in _CHECKPOINT_ITEM_KEYS}
        if isinstance(item, Mapping)
        else item
        for item in raw_items
    ]
    manifest = decode_simulation_record_manifest(canonical_json_bytes(doc))
    if manifest_digest(manifest) != recovery.manifest_sha256:
        raise SimulationRecordIntegrityError(
            "simulation.json checkpoint manifest digest disagrees"
        )
    return manifest


def recover_simulation_checkpoint(path: Path) -> CheckpointRecovery:
    return decode_simulation_checkpoint(
        read_json_object(path, limit=CHECKPOINT_MAX_BYTES, error=SimulationRecordIntegrityError)
    )


def probe_simulation_checkpoint(
    path: Path, *, allow_elab_only: bool = True
) -> CheckpointRecovery | None:
    """Decode *path* strictly, returning ``None`` for absent, complete v4, or Elaboration Check files."""
    if report_link_ancestor(path) is not None:
        raise SimulationRecordIntegrityError(
            f"simulation.json path must not contain links: {path}"
        )
    if not path.exists():
        return None
    env = read_json_object(path, limit=CHECKPOINT_MAX_BYTES, error=SimulationRecordIntegrityError)
    raise_if_retired(env)
    if "checkpoint" not in env:
        if env.get("$schema") == SIMULATION_PROJECTION_SCHEMA and env.get("complete") is True:
            return None
        if (
            allow_elab_only
            and "$schema" not in env
            and env.get("flow") == "sim"
            and boundary.as_str(env.get("mode")) in _ELAB_ONLY_MODES
        ):
            return None
    return decode_simulation_checkpoint(env)


def _read_simulation_envelope(path: Path) -> dict[str, object] | None:
    if not path.exists():
        return None
    try:
        return read_json_object(
            path, limit=CHECKPOINT_MAX_BYTES, error=SimulationRecordIntegrityError
        )
    except SimulationRecordIntegrityError as exc:
        if not isinstance(exc.__cause__, FileNotFoundError):
            _LOGGER.warning("Ignoring unreadable simulation.json checkpoint at %s: %s", path, exc)
        return None


def _extract_checkpoint_payload(
    doc: Mapping[str, object] | None,
    path: Path,
    *,
    simulation_record_id: str,
    manifest_sha256: str,
) -> dict[str, object] | None:
    if doc is None or "checkpoint" not in doc:
        return None
    try:
        rec = decode_simulation_checkpoint(doc)
    except (SimulationRecordIntegrityError, OlderBooleyRecordError) as exc:
        _LOGGER.warning("Ignoring invalid simulation.json checkpoint at %s: %s", path, exc)
        return None
    if rec.simulation_record_id != simulation_record_id or rec.manifest_sha256 != manifest_sha256:
        _LOGGER.warning(
            "Ignoring mismatched simulation.json checkpoint at %s (record=%s expected=%s)",
            path,
            rec.simulation_record_id,
            simulation_record_id,
        )
        return None
    return cast(dict[str, object], _thaw(rec.document))


def read_existing_checkpoint_payload(
    path: Path, *, simulation_record_id: str, manifest_sha256: str
) -> dict[str, object] | None:
    return _extract_checkpoint_payload(
        _read_simulation_envelope(path),
        path,
        simulation_record_id=simulation_record_id,
        manifest_sha256=manifest_sha256,
    )


def _reconcile_items(
    items: list[dict[str, object]], recovery_items: Sequence[CheckpointWorkItemRecovery]
) -> bool:
    by_id = {cast(str, it["work_item_id"]): it for it in items}
    changed = False
    for r in recovery_items:
        e = by_id.get(r.work_item_id)
        if e is None or (e["state"] == "complete" and isinstance(e.get("result"), Mapping)):
            continue
        cnt = max(cast(int, e["attempt_count"]), r.attempt_count)
        if r.state == "complete" and r.result is not None:
            e.update(state="complete", attempt_count=cnt, active_attempt=None)
            e["result"] = _result_doc(r.result)
            changed = True
        elif r.state == "interrupted":
            act = None if r.active_attempt is None else _attempt_doc(r.active_attempt)
            if (e["state"], e["attempt_count"], e.get("active_attempt")) != ("running", cnt, act):
                e.update(state="running", attempt_count=cnt, active_attempt=act)
                changed = True
    return changed


class SimulationCheckpointWriter:
    """One synchronized atomic writer for a Target's ``simulation.json`` checkpoints."""

    def __init__(self, path: Path, envelope: dict[str, object], *, needs_sync: bool) -> None:
        self._path, self._envelope = path, envelope
        self._lock, self.needs_sync = threading.Lock(), needs_sync
        cp = cast(dict[str, object], envelope["checkpoint"])
        self._items = cast(list[dict[str, object]], cp["work_items"])
        self._index_by_id = {cast(str, it["work_item_id"]): i for i, it in enumerate(self._items)}

    @classmethod
    def open(
        cls,
        target_dir: Path,
        manifest: SimulationRecordManifest,
        *,
        manifest_path: Path,
        checkout_root: Path,
        recovery_items: Sequence[CheckpointWorkItemRecovery] = (),
    ) -> SimulationCheckpointWriter:
        path = target_dir / "simulation.json"
        rid = cast(str, manifest.document["simulation_record_id"])
        existing_env = _read_simulation_envelope(path)
        existing = _extract_checkpoint_payload(
            existing_env, path, simulation_record_id=rid, manifest_sha256=manifest_digest(manifest)
        )
        cp = existing if existing is not None else _build_payload(manifest, checkout_root)
        items = cast(list[dict[str, object]], cp["work_items"])
        reconciled = _reconcile_items(items, recovery_items)
        complete_on_disk = (
            existing_env is not None
            and existing_env.get("complete") is True
            and all(it["state"] == "complete" for it in items)
        )
        needs_sync = False if complete_on_disk else (existing is None or reconciled)
        t = cast(Mapping[str, str], manifest.document["target"])
        ref = build_artifact_reference(
            manifest_path,
            base_name="origin_target",
            base=target_dir,
            kind="simulation_record_manifest",
            owner=rid,
            maximum=MANIFEST_MAX_BYTES,
        )
        env: dict[str, object] = {
            "$schema": SIMULATION_PROJECTION_SCHEMA,
            "flow": "sim",
            "mode": "simulate",
            "target": t["selector"],
            "target_identity": f"{t['vlnv']}#{t['name']}",
            "passed": False,
            "inconclusive": True,
            "tests": [],
            "test_runs": [],
            "simulation_record_id": rid,
            "simulation_record_manifest": encode_artifact_reference(ref),
            "complete": False,
            "checkpoint": cp,
        }
        return cls(path, env, needs_sync=needs_sync)

    def publish_initial(self) -> None:
        with self._lock:
            self._envelope["complete"] = False
            self._write_locked()
            self.needs_sync = False
            faults.fault_point("after:simulation_checkpoint")

    def record_active_attempt(self, attempt: SimulationAttempt) -> None:
        d = attempt.document
        self._update_item(
            cast(str, d["work_item_id"]),
            cast(int, d["attempt_ordinal"]),
            {"state": "running", "active_attempt": _attempt_doc(attempt)},
        )

    def record_result(self, work_item_id: str, result: SimulationResult) -> None:
        self._update_item(
            work_item_id,
            cast(int, result.document["attempt_ordinal"]),
            {"state": "complete", "active_attempt": None, "result": _result_doc(result)},
        )

    def has_active_attempt(self, work_item_id: str, attempt_id: str) -> bool:
        with self._lock:
            idx = self._index_by_id.get(work_item_id)
            act = None if idx is None else boundary.as_dict(self._items[idx].get("active_attempt"))
            return act is not None and act.get("attempt_id") == attempt_id

    def _update_item(self, work_item_id: str, ordinal: int, patch: Mapping[str, object]) -> None:
        with self._lock:
            if (idx := self._index_by_id.get(work_item_id)) is None:
                raise SimulationRecordIntegrityError(f"unknown work item {work_item_id!r}")
            prev = dict(self._items[idx])
            self._items[idx].update(
                patch, attempt_count=max(cast(int, prev["attempt_count"]), ordinal)
            )
            self._envelope["complete"] = False
            try:
                self._write_locked()
            except BaseException:
                self._items[idx] = prev
                raise
            faults.fault_point("after:simulation_checkpoint")

    def _write_locked(self) -> None:
        raw = canonical_json_bytes(self._envelope)
        if len(raw) > CHECKPOINT_MAX_BYTES:
            raise SimulationRecordIntegrityError("Simulation checkpoint exceeds byte ceiling")
        faults.fault_point("before:simulation_checkpoint")
        atomic_replace_bytes(self._path, raw, durability=Durability.NONE)
