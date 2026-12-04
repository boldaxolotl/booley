"""Roll-forward Sandbox Image reconciliation and Sandbox replacement.

Refresh converges the Project's Sandbox Images, reissues the Sandbox spec, then replaces
the headless Sandbox. It keeps no journal and never restores the previous Sandbox: a
failed step names itself and what is left running, and running `booley session refresh`
again finishes the work from whatever state the failure left behind.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, TypeVar

from booley.core import docker_cli
from booley.core.project_identity import project_label_id
from booley.eda.provisioning.licensing.flexnet_docker import RelayDockerError
from booley.runtime import devcontainer as dc
from booley.runtime import host_docker as idk
from booley.runtime import issuance_invalidation, license_relay, session_argv, session_issuance
from booley.runtime import session_runtime as sr
from booley.runtime.docker_capacity import DockerCapacityError
from booley.runtime.lifecycle_lock import host_lifecycle_lock

if TYPE_CHECKING:
    from booley.runtime import sandbox_up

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

    def prepare_spec(self, project_root: Path, image: RefreshImage) -> None: ...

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


def _reject_existing_vscode(project: Path) -> None:
    """Refuse before any change when VS Code owns the Sandbox."""
    vscode = sr.vscode_session_container(project)
    if vscode:
        raise sr.SessionError(
            f"VS Code owns the active Sandbox {vscode!r}; use "
            "'Dev Containers: Rebuild Container' so the editor can replace it safely"
        )


def _reject_vscode_started(project: Path) -> None:
    vscode = sr.vscode_session_container(project)
    if vscode:
        raise sr.SessionError(f"VS Code started Sandbox {vscode!r} during refresh")


def _state_after(project: Path, describe: Callable[[sr.Sandbox | None, str], str]) -> str:
    """Describe the Project's Sandboxes after a failure; a failed lookup says so."""
    try:
        return describe(sr.resolve_running_sandbox(project), sr.session_container_name(project))
    except sr.SessionError as exc:
        return f"The Sandbox state could not be read: {exc}."


def _replacement_state(project: Path) -> str:
    """State after a failure between reissuing the spec and removing the old Sandbox."""

    def describe(running: sr.Sandbox | None, canonical: str) -> str:
        prefix = "The Sandbox spec was reissued; "
        if running is not None and (running.vscode or running.name != canonical):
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
        if running is not None and running.vscode:
            return f"VS Code started Sandbox {running.name!r} during refresh; it was not touched."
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

    Read-only. It compares the container with the issued spec. A credential or gateway
    variable the calling shell does not export is skipped (the container holds its own);
    an exported one must match, as for ``session up``. A licensed Sandbox also needs its
    relay running as issued.
    """
    from booley.runtime import session_issuance as runtime_spec

    try:
        spec = sr.load_spec(workspace)
        issuance = runtime_spec.validate(workspace, spec, dc.devcontainer_path(workspace))
        profile = sr.requested_issued_license(workspace, issuance)
    except runtime_spec.RuntimeSpecError:
        return None
    selected = sr.resolve_running_sandbox(workspace)
    if (
        selected is None
        or selected.vscode
        or selected.name != sr.session_container_name(workspace)
    ):
        return None
    if not sr.container_matches_issuance(
        selected.container_id,
        issuance,
        spec=spec,
        workspace=workspace,
        expected_id=selected.container_id,
    ):
        return None
    try:
        if profile is not None:
            license_relay.validate(
                license_relay.resources(workspace),
                selected.name,
                profile,
                runtime_spec.labels(issuance),
                issuance.relay_image_id or "",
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
    if selected is not None and (
        selected.vscode or selected.name != sr.session_container_name(workspace)
    ):
        raise sr.SessionError(
            f"Sandbox {selected.name!r} is running and is not this Project's canonical "
            "headless Sandbox; stop it before refreshing"
        )
    return selected


def _check_refresh_start(workspace: Path) -> sandbox_up.UpRequest:
    """Prove the reissued spec can start a Sandbox here, before the old one is removed."""
    from booley.runtime import sandbox_up

    request = sandbox_up.prepare_up_request(workspace)
    # Built and discarded: it checks the gateway export and credential policy with no Docker call.
    session_argv.docker_run_argv(request.spec, workspace, request.name)
    return request


def _remove_refresh_predecessor(workspace: Path) -> str | None:
    """Stop and remove this Project's headless Sandbox; return its container ID, or None."""
    name = sr.session_container_name(workspace)
    from booley.runtime import sandbox_up

    found = sandbox_up.probe_headless_container(workspace)
    if found is None:
        return None
    if (
        not found.is_project_sandbox(project_label_id(str(workspace.resolve())))
        or docker_cli.DEVCONTAINER_FOLDER_LABEL in found.labels
    ):
        raise sr.SessionError(
            f"container {name!r} is not this Project's headless Sandbox; it was not "
            "modified; inspect it, then remove or rename it"
        )
    container_id = found.state.get("Id")
    if not isinstance(container_id, str) or not container_id:
        raise sr.SessionError(f"Sandbox {name!r} has no immutable container identity")
    for argv in (["docker", "stop", container_id], ["docker", "rm", "-f", container_id]):
        result = sr.run_argv(argv)
        if result.returncode:
            detail = docker_cli.failure_detail(result, f"docker {argv[1]} failed")
            raise sr.SessionError(f"cannot remove headless Sandbox {name!r}: {detail}")
    return container_id


def _start_refreshed_sandbox(
    workspace: Path, request: sandbox_up.UpRequest, image: RefreshImage
) -> str:
    """Start and verify the replacement Sandbox; return its immutable container ID.

    Unlike ``session up`` this skips the stopped-VS-Code container cleanup, so a refresh
    removes only the proven headless Sandbox.
    """
    from booley.runtime import sandbox_up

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


def _replace_sandbox(
    project: Path, before_stop: Callable[[sr.Sandbox], None] | None
) -> tuple[sandbox_up.UpRequest, str | None]:
    """Remove the old headless Sandbox once the reissued spec is proven startable."""
    _reject_vscode_started(project)
    running = _require_only_canonical_sandbox(project)
    request = _check_refresh_start(project)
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
        _reject_existing_vscode(project)
        images.inspect(project)
        image = _step(
            "reconciling Sandbox Images",
            _UNCHANGED,
            lambda: images.converge(project, verbose=verbose),
        )
        _step(
            "preparing the Sandbox spec", _UNCHANGED, lambda: images.prepare_spec(project, image)
        )
        current = _step(
            "checking the running Sandbox",
            _UNCHANGED,
            lambda: _current_container(project, image, images),
        )
        if current is not None:
            _step("reconciling Project files", _UNCHANGED, lambda: images.finalize(project))
            return RefreshResult(image, "kept", current, current)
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
    _step("checking for a VS Code Sandbox", running, lambda: _reject_vscode_started(project))
    _step("reconciling Project files", running, lambda: images.finalize(project))
    _cleanup_owned_images(project)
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
    from booley.commit_policy import stealth_enabled
    from booley.runtime.git import add_git_excludes, stealth_exclude_names

    names = (".devcontainer", ".claude")
    add_git_excludes(
        project, (*names, *stealth_exclude_names(project)) if stealth_enabled(project) else names
    )


def _cleanup_owned_images(project: Path) -> None:
    from booley.runtime import image_lifecycle

    try:
        retained_images = image_lifecycle.cleanup_owned_images(project)
    except image_lifecycle.ImageLifecycleError as exc:
        sr.logger.warning("refresh image cleanup deferred: %s", exc)
        return
    for retained in retained_images:
        sr.logger.warning("refresh image cleanup: %s", retained)
