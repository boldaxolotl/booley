"""Plan and apply Sandbox Project Initialization reconciliation."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from booley.commit_policy import stealth_enabled
from booley.core.booley_layout import BOOLEY_DIR_NAME
from booley.runtime import license_relay, session_issuance, session_runtime
from booley.runtime.git import add_git_excludes, git_excludes_pending


def exclude_names(root: Path) -> tuple[str, ...]:
    """Fresh non-Stealth Projects keep durable Project content trackable."""
    names = (".devcontainer", ".claude")
    return (*names, BOOLEY_DIR_NAME) if stealth_enabled(root) else names


@dataclass(frozen=True, slots=True)
class InteractiveInitPlan:
    """One shared desired-versus-actual Sandbox decision."""

    request: session_issuance.IssuanceRequest
    preview: session_issuance.IssuancePreview
    exclusions_pending: bool = False
    relay_cleanup_pending: bool = False
    runtime_cleanup_pending: bool = False

    @property
    def pending_details(self) -> tuple[str, ...]:
        """Human-readable actions ordinary initialization would apply."""
        details: list[str] = []
        if self.preview.issued is None:
            details.append(f"Sandbox specification/issuance ({self.preview.mismatch})")
        if self.exclusions_pending:
            details.append("Git exclusions")
        if self.relay_cleanup_pending:
            details.append("orphaned license relay")
        if self.runtime_cleanup_pending:
            details.append("stopped Sandbox resources")
        return tuple(details)


@dataclass(frozen=True, slots=True)
class InteractiveInitChanges:
    """Effects produced while applying an :class:`InteractiveInitPlan`."""

    issuance: session_issuance.Issuance
    mounts: session_issuance.SandboxMounts
    issued: bool
    relay_removed: bool
    runtime_reconciled: bool
    exclusions_changed: bool

    @property
    def changed(self) -> bool:
        return any(
            (self.issued, self.relay_removed, self.runtime_reconciled, self.exclusions_changed)
        )


def inspect(request: session_issuance.IssuanceRequest) -> InteractiveInitPlan:
    """Prepare desired state and compare every managed Sandbox output."""
    preview = session_issuance.preview_issuance(request)
    licensed = preview.prospective_issuance.license_profile is not None
    relay_pending = bool(
        not licensed
        and shutil.which("docker")
        and license_relay.exists(license_relay.resources(request.project_root))
    )
    desired_issuance = preview.issued or preview.prospective_issuance
    runtime_pending = session_runtime.plan_stopped_headless_runtime_reconciliation(
        request.project_root, desired_issuance
    ).pending
    return InteractiveInitPlan(
        request=request,
        preview=preview,
        exclusions_pending=git_excludes_pending(
            request.project_root, exclude_names(request.project_root)
        ),
        relay_cleanup_pending=relay_pending,
        runtime_cleanup_pending=runtime_pending,
    )


def apply(plan: InteractiveInitPlan, *, force: bool = False) -> InteractiveInitChanges:
    """Apply one prepared plan, issuing the spec of the inputs at issue time."""
    issued = plan.preview.issued is None or force
    issuance = plan.preview.issued
    mounts = plan.preview.mounts
    if issued:
        outcome = session_issuance.issue(plan.request, force=force)
        issuance, mounts = outcome.issuance, outcome.mounts
    assert issuance is not None
    relay_removed = bool(
        issuance.license_profile is None
        and shutil.which("docker")
        and license_relay.remove(license_relay.resources(plan.request.project_root))
    )
    runtime_reconciled = session_runtime.reconcile_stopped_headless_runtime(
        plan.request.project_root, issuance
    )
    exclusions_changed = add_git_excludes(
        plan.request.project_root, exclude_names(plan.request.project_root)
    )
    return InteractiveInitChanges(
        issuance=issuance,
        mounts=mounts,
        issued=issued,
        relay_removed=relay_removed,
        runtime_reconciled=runtime_reconciled,
        exclusions_changed=exclusions_changed,
    )
