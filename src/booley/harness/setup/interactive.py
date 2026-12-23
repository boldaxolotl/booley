"""Plan and apply Sandbox Project Initialization reconciliation."""

from __future__ import annotations

import shutil
from dataclasses import dataclass

from booley.runtime import session
from booley.runtime.git import add_git_excludes, git_excludes_pending

# The Booley Directory is not among them: durable Project content stays trackable.
EXCLUDE_NAMES = (".claude",)


@dataclass(frozen=True, slots=True)
class InteractiveInitPlan:
    """One shared desired-versus-actual Sandbox decision."""

    request: session.IssuanceRequest
    preview: session.IssuancePreview
    exclusions_pending: bool = False
    relay_cleanup_pending: bool = False
    runtime_cleanup_pending: bool = False
    refresh_name: str | None = None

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

    issuance: session.Issuance
    mounts: session.SandboxMounts
    issued: bool
    relay_removed: bool
    runtime_reconciled: bool
    exclusions_changed: bool
    refresh_name: str | None = None

    @property
    def changed(self) -> bool:
        return any(
            (self.issued, self.relay_removed, self.runtime_reconciled, self.exclusions_changed)
        )


def inspect(request: session.IssuanceRequest) -> InteractiveInitPlan:
    """Prepare desired state and compare every managed Sandbox output."""
    preview = session.preview_issuance(request)
    licensed = preview.prospective_issuance.license_profile is not None
    desired_issuance = preview.issued or preview.prospective_issuance
    runtime = session.plan_stopped_headless_runtime_reconciliation(
        request.project_root, desired_issuance
    )
    # A running Sandbox may still use its relay; `session refresh` removes it.
    relay_pending = bool(
        not licensed
        and runtime.refresh_name is None
        and shutil.which("docker")
        and session.license_relay_exists(request.project_root)
    )
    return InteractiveInitPlan(
        request=request,
        preview=preview,
        exclusions_pending=git_excludes_pending(request.project_root, EXCLUDE_NAMES),
        relay_cleanup_pending=relay_pending,
        runtime_cleanup_pending=runtime.pending,
        refresh_name=runtime.refresh_name,
    )


def apply(plan: InteractiveInitPlan, *, force: bool = False) -> InteractiveInitChanges:
    """Apply one prepared plan, issuing the spec of the inputs at issue time."""
    issued = plan.preview.issued is None or force
    issuance = plan.preview.issued
    mounts = plan.preview.mounts
    if issued:
        outcome = session.issue(plan.request, force=force)
        issuance, mounts = outcome.issuance, outcome.mounts
    assert issuance is not None
    # A running Sandbox may still use its relay; `session refresh` removes it.
    refresh_name = session.plan_stopped_headless_runtime_reconciliation(
        plan.request.project_root, issuance
    ).refresh_name
    relay_removed = bool(
        issuance.license_profile is None
        and refresh_name is None
        and shutil.which("docker")
        and session.remove_license_relay(plan.request.project_root)
    )
    runtime = session.reconcile_stopped_headless_runtime(plan.request.project_root, issuance)
    exclusions_changed = add_git_excludes(plan.request.project_root, EXCLUDE_NAMES)
    return InteractiveInitChanges(
        issuance=issuance,
        mounts=mounts,
        issued=issued,
        relay_removed=relay_removed,
        runtime_reconciled=runtime.pending,
        refresh_name=runtime.refresh_name,
        exclusions_changed=exclusions_changed,
    )
