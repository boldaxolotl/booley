"""Public facade for Booley's Sandbox session lifecycle subsystem.

Exposes four cohesive surfaces:

1. Issuance, invalidation, keepers, and per-Project Docker resources.
2. Session startup, refresh, admission, reconciliation, and attachment.
3. Attachment argv, UI relay, and in-Sandbox registration/UI control.
4. Runtime, interactive Git, retained resource, UI, and HTTP inspection.

All external production callers import from ``booley.runtime.session`` rather
than its internal submodules.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from booley.runtime.session import (
    devcontainer,
    image_keepers,
    incontainer_setup,
    issuance_invalidation,
    license_relay,
    session_admission,
    session_issuance,
    session_refresh,
    session_runtime,
)
from booley.runtime.session._relay_types import RelayStart
from booley.runtime.session.image_keepers import orphan_stamp_roots
from booley.runtime.session.incontainer_setup import (
    PAIRING_TTL,
    HttpServerInspectionRequest,
    agent_home,
    apply_claude_post_signin,
    drop_codex_gateway,
    hide_gateway_from_claude,
    pair_t3_ui,
    start_incontainer_ui,
    t3_ui_state,
    trust_keys,
)
from booley.runtime.session.inspection import (
    InteractiveGitRequest,
    RuntimeInspectionRequest,
    inspect_interactive_git,
    inspect_retained_resources,
    inspect_runtime,
)
from booley.runtime.session.issuance_invalidation import (
    InvalidationError,
    invalidate,
    journal_store,
)
from booley.runtime.session.project_resources import own_tag_snapshot, record_superseded_images
from booley.runtime.session.session_admission import (
    AdmissionError,
    Sandbox,
    devcontainers_finding,
    recreate_remedy,
)
from booley.runtime.session.session_argv import exec_argv
from booley.runtime.session.session_issuance import (
    SANDBOX_IMAGE_ID_ENV,
    Issuance,
    IssuancePreview,
    IssuanceRequest,
    IssuedSandboxSpec,
    RuntimeSpecError,
    SandboxMounts,
    devcontainer_tracked,
    reject_external_booley_dir,
    stamp_store,
    validate_auth_reseed_storage,
    validate_issued,
)
from booley.runtime.session.session_refresh import RefreshImage, RefreshResult, finalize_project
from booley.runtime.session.session_runtime import (
    PairingLink,
    create_pairing_link,
    enter,
    pairing_link,
    recovery_pending,
    sandbox_entry_remedy,
    stale_image_advice,
    status,
    ui_status,
    validate,
)
from booley.runtime.session.t3_inspection import (
    inspect_install,
    inspect_preview_browser,
    inspect_ui,
    inspect_ui_in_sandbox,
)
from booley.runtime.session_errors import (
    RecoveryPendingError,
    SandboxEntrySkippedError,
    SessionError,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from booley.audit.diagnostic_results import DiagnosticReport
    from booley.core import docker_cli
    from booley.projects.image_keepers import (
        KeeperRelease,
        Leftover,
        PruneResult,
        PurgeResult,
        StampPrune,
    )
    from booley.runtime.session.session_issuance import IssuedSandbox
    from booley.runtime.session.session_refresh import RuntimeImageOperations
    from booley.runtime.session.session_runtime import (
        DownResult,
        EnsureResult,
        StoppedHeadlessRuntimePlan,
    )


class _KeeperOperations:
    """Facade object delegating host keeper operations to :mod:`image_keepers`."""

    def forget_project(
        self, project: Path, *, purge: bool = False
    ) -> tuple[Path, KeeperRelease, PurgeResult | None]:
        return image_keepers.forget_project(project, purge=purge)

    def project_leftovers(self, project: Path) -> tuple[Leftover, ...]:
        return image_keepers.project_leftovers(project)

    def prune_keepers(self, confirm: str | None = None) -> PruneResult:
        return image_keepers.prune_keepers(confirm)

    def prune_stamps(self, roots: tuple[str, ...]) -> StampPrune:
        return image_keepers.prune_stamps(roots)


keeper_operations = _KeeperOperations()


def preview_issuance(request: IssuanceRequest) -> IssuancePreview:
    """Preview Sandbox Issuance for *request* without writing host state."""
    return session_issuance.preview_issuance(request)


def issue(
    request: IssuanceRequest, *, force: bool = False, expected: IssuancePreview | None = None
) -> IssuedSandbox:
    """Issue a Sandbox spec for *request*."""
    if expected is None:
        return session_issuance.issue(request, force=force)
    return session_issuance.issue(request, force=force, expected=expected)


def authorized_project_data_source(project_root: Path) -> Path:
    """Return the authorized host Booley Directory source for *project_root*."""
    return session_issuance.authorized_project_data_source(project_root)


def prepare_invalidation(project_root: str) -> None:
    """Record a pending Sandbox Issuance invalidation before mutating host state."""
    issuance_invalidation.prepare(project_root)


def recover_project_locked(project_root: str) -> bool:
    """Recover one Project's pending invalidation while the host lifecycle lock is held."""
    return issuance_invalidation.recover_project_locked(project_root)


def shared_recovery_blocks_command(*, read_only: bool) -> bool:
    """Report whether pending invalidation recovery blocks a command."""
    return issuance_invalidation.shared_recovery_blocks_command(read_only=read_only)


def ensure(
    workspace: Path,
    *,
    rebuild: bool = False,
    ui: bool = True,
    before_stop: Callable[[Sandbox], None] | None = None,
) -> EnsureResult:
    """Ensure the Project's Sandbox is running and reconciled."""
    return session_runtime.ensure(workspace, rebuild=rebuild, ui=ui, before_stop=before_stop)


def down(
    workspace: Path, *, before_stop: Callable[[Sandbox | None], None] | None = None
) -> DownResult:
    """Stop one Session while excluding other host mutations."""
    return session_runtime.down(workspace, before_stop=before_stop)


def sessions_on_stale_image(workspace: Path, image: str) -> list[str]:
    """Running Sandbox containers for *workspace* not on *image*'s current ID."""
    return session_runtime.sessions_on_stale_image(workspace, image)


def up_without_recovery(workspace: Path) -> str:
    """Start the Project's Sandbox, refusing instead of completing pending recovery."""
    return session_runtime.up_without_recovery(workspace)


def resolve_running_sandbox(workspace: Path) -> Sandbox | None:
    """Resolve the running Sandbox container for *workspace*, if any."""
    return session_runtime.resolve_running_sandbox(workspace)


def session_container_name(workspace: Path) -> str:
    """Return the deterministic Sandbox container name for *workspace*."""
    return devcontainer.session_container_name(workspace)


def sandbox_remedy(workspace: Path, *, checkout: Path | None = None) -> str:
    """Return the documented host workflow that recreates the Project's Sandbox."""
    return session_runtime.sandbox_remedy(workspace, checkout=checkout)


def plan_stopped_headless_runtime_reconciliation(
    workspace: Path, issuance: Issuance
) -> StoppedHeadlessRuntimePlan:
    """Plan stopped headless runtime reconciliation for *workspace*."""
    return session_runtime.plan_stopped_headless_runtime_reconciliation(workspace, issuance)


def reconcile_stopped_headless_runtime(workspace: Path, issuance: Issuance) -> bool:
    """Reconcile a stopped headless Sandbox container with *issuance*."""
    return session_runtime.reconcile_stopped_headless_runtime(workspace, issuance)


def refresh(
    project_root: Path,
    images: RuntimeImageOperations,
    *,
    verbose: bool = False,
    before_stop: Callable[[Sandbox], None] | None = None,
) -> RefreshResult:
    """Refresh *project_root*'s Sandbox in place."""
    return session_refresh.refresh(project_root, images, verbose=verbose, before_stop=before_stop)


def running_sandboxes(*, run: docker_cli.Runner | None = None) -> tuple[Sandbox, ...]:
    """Return every running Booley Sandbox on the host."""
    if run is None:
        return session_admission.running_sandboxes()
    return session_admission.running_sandboxes(run=run)


def devcontainers_containers(
    project_root: Path, *, run: docker_cli.Runner | None = None
) -> tuple[str, ...]:
    """Return Dev Containers container names created for *project_root*."""
    if run is None:
        return session_admission.devcontainers_containers(project_root)
    return session_admission.devcontainers_containers(project_root, run=run)


def license_relay_exists(project_root: Path) -> bool:
    """Return whether any deterministic license relay object exists for *project_root*."""
    return license_relay.exists(license_relay.resources(project_root))


def remove_license_relay(project_root: Path) -> bool:
    """Remove any deterministic license relay objects for *project_root*."""
    return license_relay.remove(license_relay.resources(project_root))


def ensure_http_server(
    *, timeout_seconds: float | None = None, log_path: str | None = None
) -> str:
    """Start the Developer Agent's HTTP MCP server unless one is already serving."""
    if timeout_seconds is None and log_path is None:
        return incontainer_setup.ensure_http_server()
    if timeout_seconds is None:
        assert log_path is not None
        return incontainer_setup.ensure_http_server(log_path=log_path)
    if log_path is None:
        return incontainer_setup.ensure_http_server(timeout_seconds=timeout_seconds)
    return incontainer_setup.ensure_http_server(timeout_seconds=timeout_seconds, log_path=log_path)


def register_incontainer_cli(
    app: str, *, home: Path | None = None, trust_paths: Sequence[str] = ()
) -> str:
    """Write the in-Sandbox client registration for *app*."""
    if home is None:
        return incontainer_setup.register(app, trust_paths=trust_paths)
    return incontainer_setup.register(app, home=home, trust_paths=trust_paths)


def inspect_http_server(request: HttpServerInspectionRequest) -> DiagnosticReport:
    """Inspect the in-Sandbox MCP HTTP server."""
    return incontainer_setup.inspect_http_server(request)


__all__ = [
    "PAIRING_TTL",
    "SANDBOX_IMAGE_ID_ENV",
    "AdmissionError",
    "HttpServerInspectionRequest",
    "InteractiveGitRequest",
    "InvalidationError",
    "Issuance",
    "IssuancePreview",
    "IssuanceRequest",
    "IssuedSandboxSpec",
    "PairingLink",
    "RecoveryPendingError",
    "RefreshImage",
    "RefreshResult",
    "RelayStart",
    "RuntimeInspectionRequest",
    "RuntimeSpecError",
    "Sandbox",
    "SandboxEntrySkippedError",
    "SandboxMounts",
    "SessionError",
    "agent_home",
    "apply_claude_post_signin",
    "authorized_project_data_source",
    "create_pairing_link",
    "devcontainer_tracked",
    "devcontainers_containers",
    "devcontainers_finding",
    "down",
    "drop_codex_gateway",
    "ensure",
    "ensure_http_server",
    "enter",
    "exec_argv",
    "finalize_project",
    "hide_gateway_from_claude",
    "inspect_http_server",
    "inspect_install",
    "inspect_interactive_git",
    "inspect_preview_browser",
    "inspect_retained_resources",
    "inspect_runtime",
    "inspect_ui",
    "inspect_ui_in_sandbox",
    "invalidate",
    "issue",
    "journal_store",
    "keeper_operations",
    "license_relay_exists",
    "orphan_stamp_roots",
    "own_tag_snapshot",
    "pair_t3_ui",
    "pairing_link",
    "plan_stopped_headless_runtime_reconciliation",
    "prepare_invalidation",
    "preview_issuance",
    "reconcile_stopped_headless_runtime",
    "record_superseded_images",
    "recover_project_locked",
    "recovery_pending",
    "recreate_remedy",
    "refresh",
    "register_incontainer_cli",
    "reject_external_booley_dir",
    "remove_license_relay",
    "resolve_running_sandbox",
    "running_sandboxes",
    "sandbox_entry_remedy",
    "sandbox_remedy",
    "session_container_name",
    "sessions_on_stale_image",
    "shared_recovery_blocks_command",
    "stale_image_advice",
    "stamp_store",
    "start_incontainer_ui",
    "status",
    "t3_ui_state",
    "trust_keys",
    "ui_status",
    "up_without_recovery",
    "validate",
    "validate_auth_reseed_storage",
    "validate_issued",
]
