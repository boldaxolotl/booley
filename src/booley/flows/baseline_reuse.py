"""Reuse a matching stored Measurement Run for ``--baseline`` in implementation Flows.

Follows ADR 0092's trust model: a stored ``COMPLETED`` full Measurement Run for
the baseline commit's ``MeasurementKey`` is eligible when ``--no-cache`` is off,
no CLI Flow override is set, the ``ToolchainFingerprint`` matches, and every
requested Target has a valid, non-errored implementation baseline payload matching
the current Flow checks (including ``synth``'s resolved Liberty library). Any
mismatch, missing entry, Stealth Mode checkout, or unreadable store falls back
cleanly to a fresh baseline commit export.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generic, TypeVar

from booley.core.booley_dir import BooleyPaths
from booley.evidence.measurement_runs import (
    MeasurementStoreError,
    RulesNotVersionedError,
    collect_toolchain_fingerprint,
    latest_completed_measurement_run,
    resolve_measurement_key,
    toolchain_matches,
)
from booley.fusesoc.stealth_cores import stealth_cores_enabled
from booley.runtime.execution_identity import IdentityError
from booley.runtime.pinned_history import FileCommitError

from .baseline_worktree import (
    BaselineWorktreeError,
    PairedProjectBaseline,
    git_short_sha,
    resolve_baseline_commit,
    resolve_paired_booley_commit,
)
from .implementation_comparison import TargetPairPlan
from .implementation_report import validate_implementation_baseline
from .request import FlowRequest

logger = logging.getLogger(__name__)

MetricsT = TypeVar("MetricsT")

_COMPLETED_GRADES = frozenset({"pass", "warn", "fail"})
_NON_OVERRIDE_FIELDS = frozenset({f.name for f in dataclasses.fields(FlowRequest)}) | frozenset(
    {"baseline", "no_cache"}
)


@dataclass(frozen=True)
class ReusedBaseline(Generic[MetricsT]):
    """Reconstructed baseline metrics from one stored Measurement Run."""

    run_id: str
    full_sha: str
    short_sha: str
    metrics_by_candidate: Mapping[str, MetricsT]

    def planning_disclosure(self) -> str:
        """One-line planning disclosure naming the reused Measurement Run."""
        return f"baseline: {self.short_sha} (reused from Measurement Run {self.run_id})"


def _has_cli_overrides(request: object, request_type: type[FlowRequest]) -> bool:
    """Return True if *request* sets any Flow-specific option away from its default."""
    for field in dataclasses.fields(request_type):
        if field.name in _NON_OVERRIDE_FIELDS:
            continue
        default = field.default if field.default is not dataclasses.MISSING else None
        if getattr(request, field.name, default) != default:
            return True
    return False


def _main_booley_dir(project_root: Path) -> Path | None:
    try:
        return BooleyPaths.for_checkout(project_root).common_dir
    except (OSError, RuntimeError, ValueError):
        return None


def _stored_baseline_payload(
    document: Mapping[str, Any], identity: str, flow: str
) -> dict[str, Any] | None:
    """Return the validated, non-errored baseline payload for *(identity, flow)*, or None."""
    tables = document.get("tables")
    table = (
        next(
            (
                entry
                for entry in tables
                if isinstance(entry, Mapping)
                and (entry.get("identity"), entry.get("flow")) == (identity, flow)
            ),
            None,
        )
        if isinstance(tables, list)
        else None
    )
    if table is None:
        return None
    results = table.get("results")
    raw = table.get("implementation_baseline")
    if raw is None or (
        isinstance(results, list)
        and any(
            isinstance(r, Mapping) and r.get("verdict") in ("error", "not_evaluated")
            for r in results
        )
    ):
        return None
    try:
        payload = validate_implementation_baseline(raw, expected_flow=flow)
    except ValueError:
        return None
    status = payload["status"]
    if status.get("grade") not in _COMPLETED_GRADES or status.get("infra_error"):
        return None
    return payload


def _reconstruct_all_targets(
    document: Mapping[str, Any],
    pairs: Sequence[TargetPairPlan],
    *,
    flow: str,
    reconstruct_metrics: Callable[[Mapping[str, Any]], MetricsT | None],
    payload_matches: Callable[[Mapping[str, Any], TargetPairPlan], bool],
) -> dict[str, MetricsT] | None:
    metrics_by_candidate: dict[str, MetricsT] = {}
    for plan in pairs:
        payload = _stored_baseline_payload(document, plan.baseline.identity, flow)
        if payload is None or not payload_matches(payload, plan):
            return None
        metrics = reconstruct_metrics(payload)
        if metrics is None:
            return None
        metrics_by_candidate[plan.candidate.selector] = metrics
    return metrics_by_candidate


def _lookup_matching_run(
    project_root: Path,
    baseline_ref: str,
    paired_project: PairedProjectBaseline | None,
    flow_tools: Collection[str],
) -> tuple[str, str, Mapping[str, Any]] | None:
    try:
        full_sha = resolve_baseline_commit(project_root, baseline_ref)
        booley_commit = resolve_paired_booley_commit(
            project_root, paired_project or PairedProjectBaseline.standalone(), announce=False
        )
        keyed = resolve_measurement_key(project_root, full_sha, booley_commit=booley_commit)
        main_booley_dir = _main_booley_dir(project_root)
        if main_booley_dir is None:
            return None
        stored = latest_completed_measurement_run(main_booley_dir, keyed.key)
        current_toolchain = collect_toolchain_fingerprint() if stored is not None else None
    except (
        BaselineWorktreeError,
        RulesNotVersionedError,
        FileCommitError,
        ValueError,
        MeasurementStoreError,
        IdentityError,
    ):
        logger.debug("stored baseline lookup fell back to fresh run", exc_info=True)
        return None
    if stored is None or current_toolchain is None:
        return None
    if not toolchain_matches(stored.document, current_toolchain, required_tools=flow_tools):
        return None
    return stored.run_id, full_sha, stored.document


def resolve_reused_baseline(
    *,
    flow: str,
    project_root: Path,
    baseline_ref: str,
    request: object,
    request_type: type[FlowRequest],
    pairs: Sequence[TargetPairPlan],
    paired_project: PairedProjectBaseline | None,
    flow_tools: Collection[str],
    reconstruct_metrics: Callable[[Mapping[str, Any]], MetricsT | None],
    payload_matches: Callable[[Mapping[str, Any], TargetPairPlan], bool],
) -> ReusedBaseline[MetricsT] | None:
    """Return a matching stored Measurement Run baseline, or ``None`` to run fresh."""
    if (
        not pairs
        or getattr(request, "no_cache", False)
        or _has_cli_overrides(request, request_type)
        or stealth_cores_enabled(project_root)
    ):
        return None
    found = _lookup_matching_run(project_root, baseline_ref, paired_project, flow_tools)
    if found is None:
        return None
    run_id, full_sha, document = found
    metrics_by_candidate = _reconstruct_all_targets(
        document,
        pairs,
        flow=flow,
        reconstruct_metrics=reconstruct_metrics,
        payload_matches=payload_matches,
    )
    if metrics_by_candidate is None:
        return None
    return ReusedBaseline(
        run_id=run_id,
        full_sha=full_sha,
        short_sha=git_short_sha(full_sha, project_root),
        metrics_by_candidate=metrics_by_candidate,
    )
