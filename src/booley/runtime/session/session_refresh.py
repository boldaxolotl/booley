"""Roll-forward Sandbox Image reconciliation and Sandbox replacement.

Refresh converges the Project's Sandbox Images, validates Sandbox startup, reissues the
Sandbox spec, then replaces the headless Sandbox. It keeps no journal and never restores
the previous Sandbox: a failed step names itself and what is left running, and running
`booley session refresh` again finishes the work from whatever state the failure left
behind.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Protocol, TypeVar

from booley.eda.provisioning.licensing.flexnet_docker import RelayDockerError
from booley.runtime import host_docker as idk
from booley.runtime import sandbox_spec
from booley.runtime.images import DockerCapacityError
from booley.runtime.lifecycle_lock import host_lifecycle_lock
from booley.runtime.session import (
    _session_ops,
    issuance_invalidation,
    license_relay,
    sandbox_up,
    session_argv,
    session_issuance,
)
from booley.runtime.session import session_runtime as sr

_T = TypeVar("_T")
_UNCHANGED = "The running Sandbox is unchanged."
_RERUN = "Run `booley session refresh` again once the cause is fixed."


@dataclass(frozen=True, slots=True)
class RefreshImage:
    """Immutable Sandbox Image facts the replacement Sandbox must match."""

    selected_id: str
    wheel_source_fingerprint: str | None
    wheel_sha256: str | None
    graph_changed: bool


@dataclass(frozen=True, slots=True)
class RefreshResult:
    """Verified outcome, identified by immutable container IDs."""

    image: RefreshImage
    outcome: Literal["kept", "created", "replaced"]
    previous_container_id: str | None
    container_id: str

    @property
    def message(self) -> str:
        if self.outcome == "kept":
            return "kept: already current"
        if self.outcome == "created":
            return f"created {self.container_id}"
        return f"replaced {self.previous_container_id} → {self.container_id}"


class RuntimeImageOperations(Protocol):
    """Image and spec operations composed by the Project Initialization caller."""

    def inspect(self, project_root: Path) -> None: ...

    def converge(self, project_root: Path, *, verbose: bool) -> RefreshImage: ...

    def prepare_spec(
        self, project_root: Path, image: RefreshImage
    ) -> sandbox_spec.SandboxSpec: ...

    # Valid only after ``prepare_spec``: it answers for the spec that call previewed.
    def spec_is_current(self, project_root: Path) -> bool: ...

    def reissue(self, project_root: Path) -> None: ...

    def finalize(self, project_root: Path) -> None: ...


def _step(name: str, state: str | Callable[[], str], call: Callable[[], _T]) -> _T:
    """Run one refresh step; a failure names the step and what the Sandbox looks like now.

    ``state`` may be a callable so it describes the Docker state after the failure.
    ``KeyboardInterrupt`` is not caught: a rerun converges from wherever it stopped.
    """
    try:
        return call()
    except DockerCapacityError:
        raise  # a capacity refusal changes nothing; the CLI reports it as `image-capacity`
    except (RuntimeError, OSError) as exc:
        detail = state() if callable(state) else state
        raise sr.SessionError(
            f"session refresh failed while {name}: {exc}. {detail} {_RERUN}"
        ) from exc


def _state_after(project: Path, describe: Callable[[sr.Sandbox | None, str], str]) -> str:
    """Describe the Project's Sandboxes after a failure; a failed lookup says so."""
    try:
        return describe(
            sr.resolve_running_sandbox(project), sandbox_spec.session_container_name(project)
        )
    except sr.SessionError as exc:
        return f"The Sandbox state could not be read: {exc}."


def _replacement_state(project: Path) -> str:
    """State after a failure between reissuing the spec and removing the old Sandbox."""

    def describe(running: sr.Sandbox | None, canonical: str) -> str:
        prefix = "The Sandbox spec was reissued; "
        if running is not None and running.name != canonical:
            return f"{prefix}Sandbox {running.name!r} is running and was not touched."
        if running is not None:
            return f"{prefix}the previous Sandbox {canonical!r} is still running."
        if idk.container_exists(canonical):
            return f"{prefix}container {canonical!r} was left in place."
        return f"{prefix}no Sandbox is running."

    return _state_after(project, describe)


def _invalidation_state(project: Path) -> str:
    """State after pending EDA Grant cleanup failed; that cleanup may remove Sandboxes."""

    def describe(running: sr.Sandbox | None, _canonical: str) -> str:
        if running is None:
            return "No Sandbox is running; pending EDA Grant cleanup may have removed it."
        return f"Sandbox {running.name!r} is running."

    return _state_after(project, describe)


def _start_state(project: Path) -> str:
    """State after a failure while starting the new Sandbox."""

    def describe(running: sr.Sandbox | None, canonical: str) -> str:
        if running is not None and running.name != canonical:
            return f"Sandbox {running.name!r} is running and was not touched."
        if idk.container_exists(canonical):
            return (
                f"An unverified Sandbox container {canonical!r} was left in place; "
                "the next refresh verifies or replaces it."
            )
        return "No Sandbox is running."

    return _state_after(project, describe)


def _verified_headless_container(workspace: Path, image: RefreshImage) -> str | None:
    """Return the running canonical Sandbox's ID when it already matches *image*; else None.

    Read-only. It compares the container with the issued PrivateStore SandboxSpec.
    Forwarded gateway variables must be exported and match (fail closed); optional
    credentials are checked when exported. A licensed Sandbox also needs its relay
    running as issued.
    """
    from booley.runtime.session import session_issuance as runtime_spec

    try:
        issued = runtime_spec.validate_issued(workspace)
        profile = sr.requested_issued_license(workspace, issued.issuance)
    except runtime_spec.RuntimeSpecError:
        return None
    selected = sr.resolve_running_sandbox(workspace)
    if selected is None or selected.name != sandbox_spec.session_container_name(workspace):
        return None
    if not sr.container_matches_issuance(
        selected.container_id, issued.issuance, spec=issued.spec, expected_id=selected.container_id
    ):
        return None
    try:
        if profile is not None:
            license_relay.validate(
                license_relay.resources(workspace),
                selected.name,
                profile,
                runtime_spec.labels(issued.issuance),
                issued.issuance.relay_image_id or "",
            )
        sr.verify_refreshed_session(
            workspace,
            image.selected_id,
            expected_wheel_source_fingerprint=image.wheel_source_fingerprint,
            expected_wheel_sha256=image.wheel_sha256,
        )
    except (sr.SessionError, RelayDockerError):
        return None
    return selected.container_id


def _require_only_canonical_sandbox(workspace: Path) -> sr.Sandbox | None:
    """Refuse while a running Sandbox other than the canonical headless one serves the Project.

    Refresh replaces the shared per-Project relay, which that other Sandbox would lose.
    Return the running canonical Sandbox, or ``None`` when none runs.
    """
    selected = sr.resolve_running_sandbox(workspace)
    if selected is not None and selected.name != sandbox_spec.session_container_name(workspace):
        raise sr.SessionError(
            f"Sandbox {selected.name!r} is running and is not this Project's canonical "
            "headless Sandbox; stop it before refreshing"
        )
    return selected


def _check_refresh_start(workspace: Path) -> sandbox_up.UpRequest:
    """Prove the reissued spec can start a Sandbox here, before the old one is removed."""
    request = sandbox_up.prepare_up_request(workspace)
    sandbox_up.require_current_spec(workspace, request.spec, request.issuance)
    return request


def _remove_refresh_predecessor(workspace: Path) -> str | None:
    """Stop and remove this Project's headless Sandbox; return its container ID, or None."""
    return sandbox_up.remove_headless_container(workspace)


def _start_refreshed_sandbox(
    workspace: Path, request: sandbox_up.UpRequest, image: RefreshImage
) -> str:
    """Start and verify the replacement Sandbox; return its immutable container ID."""
    running = sr.resolve_running_sandbox(workspace)
    if running is not None:
        raise sr.SessionError(f"Sandbox {running.name!r} started before the replacement")
    sandbox_up.run_up_transaction(
        workspace,
        request,
        rebuild=False,
        expected_image_id=image.selected_id,
        expected_wheel_source_fingerprint=image.wheel_source_fingerprint,
        expected_wheel_sha256=image.wheel_sha256,
    )
    return sr.refresh_container_id(workspace)


_UI_PROBE_FAILED = (
    "cannot determine whether the running Sandbox uses --no-ui; "
    "the in-Sandbox UI probe failed — retry, or stop it with `booley session down` first"
)


def _predecessor_ui_enabled(project: Path, running: sr.Sandbox | None) -> bool:
    """Whether the replacement Sandbox should run with UI enabled."""
    if running is None:
        return True
    state = sr.ui_state(project)
    if state is None:
        return True
    if state.relay_error is not None:
        raise sr.SessionError(state.relay_error)
    if state.ui_off:
        return False
    if state.relay is None and state.t3 == "unknown":
        raise sr.SessionError(_UI_PROBE_FAILED)
    return True


def _start_t3_relay(project: Path, container: str) -> None:
    from booley.runtime.session import t3_relay

    t3_relay.start(project, container)


def _ensure_kept_t3_relay(project: Path) -> None:
    state = sr.ui_state(project)
    if state is None or state.ui_off:
        return
    if state.relay_error is not None:
        raise sr.SessionError(state.relay_error)
    if state.relay is None and state.t3 == "unknown":
        raise sr.SessionError(_UI_PROBE_FAILED)
    name = sandbox_spec.session_container_name(project)
    _session_ops.start_t3_ui_hook(name)
    if state.relay is None or not state.relay.running:
        _start_t3_relay(project, name)


def _replace_sandbox(
    project: Path, before_stop: Callable[[sr.Sandbox], None] | None
) -> tuple[sandbox_up.UpRequest, str | None]:
    """Remove the old headless Sandbox once the reissued spec is proven startable."""
    running = _require_only_canonical_sandbox(project)
    request = _check_refresh_start(project)
    if not _predecessor_ui_enabled(project, running):
        request = replace(request, ui=False)
    if running is not None and before_stop is not None:
        before_stop(running)
    return request, _remove_refresh_predecessor(project)


def _complete_invalidations() -> None:
    issuance_invalidation.recover_all_locked()


def refresh(
    project_root: Path,
    images: RuntimeImageOperations,
    *,
    verbose: bool = False,
    before_stop: Callable[[sr.Sandbox], None] | None = None,
) -> RefreshResult:
    """Converge the selected image, then replace the headless Sandbox or keep a current one.

    ``before_stop`` is called before a running Sandbox is stopped for replacement.
    """
    project = project_root.resolve(strict=True)
    try:
        session_issuance.reject_external_booley_dir(project)
    except session_issuance.RuntimeSpecError as exc:
        raise sr.SessionError(str(exc)) from exc
    with host_lifecycle_lock("session refresh"):
        # A withdrawn stamp is what refresh repairs, so it completes pending invalidations
        # and continues instead of asking for a rerun.
        _step(
            "completing pending EDA Grant invalidations",
            lambda: _invalidation_state(project),
            _complete_invalidations,
        )
        sr.refuse_devcontainers_containers(project)
        images.inspect(project)
        image = _step(
            "reconciling Sandbox Images",
            _UNCHANGED,
            lambda: images.converge(project, verbose=verbose),
        )
        preview_spec = _step(
            "preparing the Sandbox spec", _UNCHANGED, lambda: images.prepare_spec(project, image)
        )
        current = _step(
            "checking the running Sandbox",
            _UNCHANGED,
            lambda: _current_container(project, image, images),
        )
        if current is not None:
            _step("starting the T3 Code relay", _UNCHANGED, lambda: _ensure_kept_t3_relay(project))
            _step("reconciling Project files", _UNCHANGED, lambda: images.finalize(project))
            return RefreshResult(image, "kept", current, current)
        _step(
            "validating Sandbox startup",
            _UNCHANGED,
            lambda: session_argv.docker_run_argv_from_spec(
                preview_spec, sandbox_spec.session_container_name(project)
            ),
        )
        _step("reissuing the Sandbox spec", _UNCHANGED, lambda: images.reissue(project))
        return _replace_and_start(project, image, images, before_stop)


def _replace_and_start(
    project: Path,
    image: RefreshImage,
    images: RuntimeImageOperations,
    before_stop: Callable[[sr.Sandbox], None] | None,
) -> RefreshResult:
    """Remove the previous Sandbox and relay, then start, verify and finalize the new one."""
    request, previous = _step(
        "removing the previous Sandbox",
        lambda: _replacement_state(project),
        lambda: _replace_sandbox(project, before_stop),
    )
    _step(
        "removing the license relay",
        "No Sandbox is running.",
        lambda: license_relay.remove(license_relay.resources(project)),
    )
    container_id = _step(
        "starting the new Sandbox",
        lambda: _start_state(project),
        lambda: _start_refreshed_sandbox(project, request, image),
    )
    running = f"The new Sandbox {container_id} is running."
    if request.ui:
        _step(
            "starting the T3 Code relay", running, lambda: _start_t3_relay(project, request.name)
        )
    _step("reconciling Project files", running, lambda: images.finalize(project))
    return RefreshResult(image, "replaced" if previous else "created", previous, container_id)


def _current_container(
    project: Path, image: RefreshImage, images: RuntimeImageOperations
) -> str | None:
    """The running Sandbox's ID when nothing needs replacing; mutates nothing."""
    if image.graph_changed or not images.spec_is_current(project):
        return None
    return _verified_headless_container(project, image)


def finalize_project(project: Path) -> None:
    """Reconcile the ancillary Git excludes; safe to repeat."""
    from booley.runtime.git import add_git_excludes

    add_git_excludes(project, (".claude",))
