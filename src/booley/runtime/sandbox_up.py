"""The headless Sandbox up transaction.

One request (:func:`prepare_up_request`), the transaction with rebuild parking and
candidate rollback (:func:`run_up_transaction`), and the strict probe of the
canonical headless container (:func:`probe_headless_container`). The Docker and
spec helpers it shares with the rest of the Session runtime are reached as
``session_runtime`` attributes.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from booley.core import docker_cli
from booley.core.boundary import BoundaryError
from booley.eda.provisioning.licensing.flexnet_docker import RelayDockerError
from booley.runtime import devcontainer as dc
from booley.runtime import host_docker as idk
from booley.runtime import (
    image_identity,
    incontainer_setup,
    license_relay,
    project_image,
    session_argv,
)
from booley.runtime import session_runtime as sr
from booley.runtime.project_prepare import find_post_setup_hook
from booley.runtime.sandbox_apply import Attachment, apply_steps, image_is_managed
from booley.runtime.session_errors import SessionError

if TYPE_CHECKING:
    from booley.eda.provisioning.licensing.flexnet_docker import RelayResources
    from booley.runtime.session_admission import Sandbox

logger = logging.getLogger(__name__)

_MAIN_CHECKOUT_SETUP = "python -m booley.harness.incontainer_post_setup"


def _preflight(spec: dict, *, license_required: bool = False) -> None:
    """Refuse to start when Booley's Docker objects are absent.

    The spec was already validated against host ``[sandbox] egress``, so its
    ``--network`` flags name the mode's network: the egress network must exist,
    and the routed unproxied network is created on demand.
    """
    networks = sr.flag_values(spec.get("runArgs"), "--network")
    if dc.EGRESS_NETWORK in networks and not idk.network_exists(dc.EGRESS_NETWORK):
        raise SessionError(
            f"the '{dc.EGRESS_NETWORK}' network does not exist — run `booley init` "
            "first (it creates the network, egress proxy, and idle reaper)"
        )
    if dc.UNPROXIED_NETWORK in networks:
        try:
            idk.ensure_unproxied_network()
        except RuntimeError as exc:
            raise SessionError(f"cannot prepare {dc.UNPROXIED_NETWORK}: {exc}") from exc
    image = str(spec.get("image", ""))
    if image and not idk.image_exists(image):
        raise SessionError(f"the sandbox image '{image}' is not built — run `booley init`")
    if license_required:
        from booley.eda.provisioning.licensing.flexnet_docker import RELAY_IMAGE

        if not idk.image_exists(RELAY_IMAGE):
            raise SessionError(
                f"the license relay image '{RELAY_IMAGE}' is not built — run `booley init` "
                "before starting this licensed Sandbox"
            )


def _warn_on_image_drift(spec: dict, workspace: Path) -> None:
    """Warn when the spec's image no longer matches ``[sandbox].image`` (F-6).

    The devcontainer spec is generated from ``[sandbox].image`` at `booley
    init` time and left untracked, so editing the toml afterwards (say,
    pointing it at a freshly baked project image) leaves the spec frozen on
    the old image — the session then silently starts a container missing the
    toolchain the toml promised, indistinguishable from a real failure.
    `doctor` already WARNs on this drift; surface it here too, right where the
    stale image is about to run. Advisory only: the spec is the user's to
    regenerate (`booley init --seed`), never rewritten behind their back.
    """
    expected = project_image.project_sandbox_image(workspace)
    spec_image = spec.get("image")
    if not isinstance(spec_image, str) or not spec_image:
        return
    if spec_image == expected:
        return
    comparison = idk.compare_issued_image(spec_image, expected, project_root=workspace)
    if comparison.status is image_identity.Status.MATCH:
        logger.debug(
            "[sandbox].image tag %r moved to an equivalent Sandbox Image; "
            "the issued immutable image remains current",
            expected,
        )
    elif comparison.status is image_identity.Status.MISMATCH:
        logger.warning(
            "devcontainer.json image '%s' != [sandbox].image '%s' — this session "
            "runs the stale spec image; %s",
            spec_image,
            expected,
            sr.sandbox_remedy(workspace),
        )


def _warn_on_stale_booley_bake(spec: dict, workspace: Path) -> None:
    """Warn only when the issued immutable image proves code drift."""
    image = spec.get("image")
    if not isinstance(image, str) or not image:
        return
    result = idk.compare_issued_build(image)
    if result.status is image_identity.Status.MISMATCH:
        logger.warning(
            "issued Sandbox Image '%s' contains stale Booley code (%s); %s",
            image,
            result.detail,
            sr.sandbox_remedy(workspace),
        )


def _warn_on_stale_session_containers(spec: dict, workspace: Path) -> None:
    """Warn when a live Sandbox was created from a superseded image.

    A rebuild moves the tag but never touches running containers, so a fresh
    build is silently not what the open session executes. Uses
    :func:`sessions_on_stale_image`, which compares resolved image IDs.
    """
    image = spec.get("image")
    if not isinstance(image, str) or not image:
        return
    for name in sr.sessions_on_stale_image(workspace, image):
        logger.warning(
            "container '%s' is running an image superseded by a rebuild of "
            "'%s'; to pick up the new image, %s.",
            name,
            image,
            sr.stale_image_advice(workspace),
        )


def _unbounded_docker_runner(args: list[str], _timeout: int) -> subprocess.CompletedProcess[str]:
    """A ``Runner`` that ignores the bound: refresh inspection has always waited for Docker."""
    return sr.run_argv(["docker", *args])


@dataclass(frozen=True)
class _ParkedSession:
    """One retained Sandbox that can be restored or discarded."""

    name: str
    backup: str
    was_running: bool


@dataclass(frozen=True)
class HeadlessContainer:
    """The inspected canonical headless Sandbox container and what it says about its owner."""

    state: dict[str, Any]

    @property
    def labels(self) -> dict[str, str]:
        """The container's labels; a malformed set is a refusal, not a mismatch."""
        try:
            return docker_cli.labels(self.state["Config"]["Labels"], allow_empty=True)
        except BoundaryError as exc:
            raise SessionError("Sandbox inspection contains invalid labels") from exc

    def is_project_sandbox(self, project_id: str) -> bool:
        """True when the labels name this Project's Sandbox."""
        labels = self.labels
        return (
            labels.get(docker_cli.ROLE_LABEL) == "interactive"
            and labels.get(docker_cli.PROJECT_ID_LABEL) == project_id
        )


def probe_headless_container(workspace: Path) -> HeadlessContainer | None:
    """Inspect this Project's canonical headless container without collapsing Docker errors.

    Return ``None`` when it does not exist; raise ``SessionError`` when Docker fails or
    answers with something other than a complete inspection.
    """
    name = sr.session_container_name(workspace)
    try:
        # The adapter ignores the bound, so the value passed here has no effect.
        state = docker_cli.inspect(_unbounded_docker_runner, "container", name, timeout=0)
    except docker_cli.InspectError as exc:
        if exc.result is None:
            raise SessionError(f"Docker returned invalid inspection for Sandbox {name!r}") from exc
        detail = docker_cli.failure_detail(exc.result, "docker failed")
        if "no such" in detail.casefold():
            return None
        raise SessionError(f"cannot inspect Sandbox {name!r}: {detail}") from exc
    config = state.get("Config")
    runtime_state = state.get("State")
    network_settings = state.get("NetworkSettings")
    if (
        not isinstance(config, dict)
        or not isinstance(runtime_state, dict)
        or not isinstance(network_settings, dict)
    ):
        raise SessionError(f"Docker returned incomplete inspection for Sandbox {name!r}")
    labels = config.get("Labels")
    networks = network_settings.get("Networks")
    if (
        not isinstance(labels, dict)
        or not isinstance(networks, dict)
        or not isinstance(runtime_state.get("Running"), bool)
    ):
        raise SessionError(f"Docker returned incomplete inspection for Sandbox {name!r}")
    return HeadlessContainer(state)


def _park_session_container(parked: _ParkedSession) -> None:
    """Stop and rename one Session using its deterministic recovery name."""
    if parked.was_running:
        stopped = sr.run_argv(["docker", "stop", parked.name])
        if stopped.returncode:
            raise SessionError(
                f"could not stop existing Sandbox: {docker_cli.failure_detail(stopped)}"
            )
    renamed = sr.run_argv(["docker", "rename", parked.name, parked.backup])
    if renamed.returncode:
        restart_detail = ""
        if parked.was_running:
            restarted = sr.run_argv(["docker", "start", parked.name])
            if restarted.returncode:
                restart_detail = (
                    f"; recovery restart also failed: {docker_cli.failure_detail(restarted)}"
                )
        detail = docker_cli.failure_detail(renamed)
        raise SessionError(f"could not park existing Sandbox: {detail}{restart_detail}")


def _restore_parked_name(parked: _ParkedSession) -> None:
    """Restore a retained container's original name and running state."""
    renamed = sr.run_argv(["docker", "rename", parked.backup, parked.name])
    if renamed.returncode:
        raise SessionError(
            f"could not restore recovery Session name {parked.name!r}: "
            f"{docker_cli.failure_detail(renamed)}"
        )
    if parked.was_running:
        _start_session_container(parked.name)


def _remove_session_candidate(name: str) -> None:
    removed = sr.run_argv(["docker", "rm", "-f", name])
    if removed.returncode:
        raise SessionError(
            f"could not remove failed Session candidate {name!r}: "
            f"{docker_cli.failure_detail(removed)}"
        )


def _park_session_for_rebuild(
    workspace: Path, request: UpRequest, before_stop: Callable[[Sandbox], None] | None
) -> _ParkedSession | None:
    """Stop and rename an unlicensed Session so a failed rebuild can restore it.

    ``before_stop`` runs with the running Sandbox, if any, after every refusal and before
    the stop. Return ``None`` when there is no container to park.
    """
    name = request.name
    if not idk.container_exists(name):
        return None
    if request.profile is not None:
        raise SessionError(
            "`booley session up --rebuild` cannot preserve a licensed relay topology; "
            "instead, " + apply_steps(Attachment.HEADLESS, managed=image_is_managed(workspace))
        )
    backup = f"{name}{idk.REFRESH_BACKUP_SUFFIX}"
    if idk.container_exists(backup):
        raise SessionError(
            f"cannot rebuild while recovery container {backup!r} exists; inspect it first"
        )
    if before_stop is not None and (selected := sr.resolve_running_sandbox(workspace)) is not None:
        before_stop(selected)
    parked = _ParkedSession(name, backup, idk.container_running(name))
    _park_session_container(parked)
    return parked


def _restore_parked_session(parked: _ParkedSession) -> None:
    """Restore the pre-rebuild Session after replacement failed."""
    if idk.container_exists(parked.name):
        sr.run_argv(["docker", "rm", "-f", parked.name])
    _restore_parked_name(parked)


def _discard_parked_session(parked: _ParkedSession) -> None:
    result = sr.run_argv(["docker", "rm", "-f", parked.backup])
    if result.returncode != 0:
        logger.warning(
            "replacement succeeded but old recovery Session %r could not be removed: %s",
            parked.backup,
            docker_cli.failure_detail(result, "docker rm failed"),
        )


def _remove_failed_candidate(request: UpRequest, *, relay_created: bool) -> None:
    """Remove an unverified candidate and any topology created only for it."""
    if idk.container_exists(request.name):
        _remove_session_candidate(request.name)
    if relay_created:
        license_relay.remove(request.relay)


@dataclass(frozen=True)
class UpRequest:
    spec: dict
    issuance: Any
    profile: Any
    name: str
    labels: tuple[str, ...]
    relay: RelayResources
    ui: bool = True


def validate_up_spec(workspace: Path) -> tuple[dict[str, Any], Any]:
    """Load and validate the host-issued Sandbox spec without touching Docker."""
    from booley.runtime import session_issuance as runtime_spec

    spec = sr.load_spec(workspace)
    try:
        issuance = runtime_spec.validate(workspace, spec, dc.devcontainer_path(workspace))
    except runtime_spec.RuntimeSpecError as exc:
        raise SessionError(
            f"refusing Sandbox startup: {exc}; {sr.spec_refusal_remedy(workspace, exc)}"
        ) from exc
    return spec, issuance


def prepare_up_request(workspace: Path) -> UpRequest:
    from booley.runtime import session_issuance as runtime_spec

    spec, issuance = validate_up_spec(workspace)
    _warn_on_image_drift(spec, workspace)
    profile = sr.requested_issued_license(workspace, issuance)
    _preflight(spec, license_required=profile is not None)
    _warn_on_stale_booley_bake(spec, workspace)
    return UpRequest(
        spec,
        issuance,
        profile,
        sr.session_container_name(workspace),
        runtime_spec.labels(issuance),
        license_relay.resources(workspace),
    )


def _create_or_resume_session(workspace: Path, request: UpRequest, *, exists: bool) -> bool:
    from booley.runtime import session_admission

    if not exists or not idk.container_running(request.name):
        try:
            session_admission.admit_start(
                workspace, target_name=request.name, run=sr.docker_runner
            )
        except session_admission.AdmissionError as exc:
            raise SessionError(str(exc)) from exc
    relay_created = license_relay.prepare(
        workspace,
        request.name,
        request.profile,
        request.labels,
        request.issuance.relay_image_id,
        sandbox_exists=exists,
    )
    created = not exists
    if created:
        _create_session_container(
            request.spec,
            workspace,
            request.name,
            request.labels,
            request.profile,
            request.relay,
            relay_created,
            request.issuance.relay_image_id,
        )
    else:
        _start_session_container(request.name)
    env = None if request.ui else {incontainer_setup.NO_UI_ENV: "1"}
    # Both lifecycle commands run the registrar, which launches the Automatic Doctor.
    _run_main_checkout_setup(workspace, request, env, created=created, relay_created=relay_created)
    if created and request.spec.get("postCreateCommand"):
        sr.run_hook(request.name, str(request.spec["postCreateCommand"]), "postCreateCommand", env)
    if request.spec.get("postStartCommand"):
        sr.run_hook(request.name, str(request.spec["postStartCommand"]), "postStartCommand", env)
    return relay_created


def _run_main_checkout_setup(
    workspace: Path,
    request: UpRequest,
    env: Mapping[str, str] | None,
    *,
    created: bool,
    relay_created: bool,
) -> None:
    """Run a shipped post-setup hook in the main checkout, its output on this terminal."""
    if find_post_setup_hook(workspace) is None:
        return
    try:
        result = sr.run_argv(
            session_argv.hook_argv(request.name, _MAIN_CHECKOUT_SETUP, env), capture=False
        )
    except BaseException:
        # The next `session up` reuses a running Sandbox without its lifecycle commands.
        if created:
            _remove_failed_candidate(request, relay_created=relay_created)
        raise
    if result.returncode != 0:  # the step itself broke; a failed hook warns and exits 0
        logger.warning("post-setup hook in the main checkout failed (exit %d)", result.returncode)


def _require_resumable(workspace: Path, request: UpRequest) -> None:
    """Refuse to resume an existing Sandbox that does not match the current issuance."""
    # The match skips a gateway variable this shell lacks, so name it first.
    session_argv.require_forwarded_gateway(request.spec)
    if not sr.container_matches_issuance(
        request.name, request.issuance, spec=request.spec, workspace=workspace
    ):
        raise SessionError(
            f"existing Sandbox {request.name!r} does not match the current host "
            f"issuance; {sr.sandbox_remedy(workspace)}"
        )


def run_up_transaction(
    workspace: Path,
    request: UpRequest,
    *,
    rebuild: bool,
    expected_image_id: str | None,
    expected_wheel_source_fingerprint: str | None = None,
    expected_wheel_sha256: str | None = None,
    before_stop: Callable[[Sandbox], None] | None = None,
) -> None:
    parked = _park_session_for_rebuild(workspace, request, before_stop) if rebuild else None
    exists = idk.container_exists(request.name)
    if exists:
        _require_resumable(workspace, request)
    candidate_ready = False
    relay_created = False
    try:
        relay_created = _create_or_resume_session(workspace, request, exists=exists)
        candidate_ready = True
        if expected_image_id is not None:
            if not sr.container_matches_issuance(
                request.name, request.issuance, spec=request.spec, workspace=workspace
            ):
                raise SessionError(
                    "refreshed Sandbox labels or network topology do not match "
                    "the replacement issuance"
                )
            sr.verify_refreshed_session(
                workspace,
                expected_image_id,
                expected_wheel_source_fingerprint=expected_wheel_source_fingerprint,
                expected_wheel_sha256=expected_wheel_sha256,
            )
    except BaseException:
        if parked is not None:
            _restore_parked_session(parked)
        elif not exists and candidate_ready:
            _remove_failed_candidate(request, relay_created=relay_created)
        raise
    if parked is not None:
        _discard_parked_session(parked)
    # Last, so it judges the container that actually ended up running (a
    # just-created one trivially matches its image and stays silent).
    _warn_on_stale_session_containers(request.spec, workspace)


def _create_session_container(
    spec: dict,
    workspace: Path,
    name: str,
    labels: tuple[str, ...],
    profile: Any,
    relay: RelayResources,
    relay_created: bool,
    relay_image_id: str | None,
) -> None:
    """Create the issued Session and roll back every owned relay on failure."""
    result = sr.run_argv(session_argv.docker_run_argv(spec, workspace, name))
    if result.returncode != 0:
        if relay_created:
            license_relay.remove(relay)
        raise SessionError(f"docker run failed: {docker_cli.failure_detail(result)}")
    if profile is None:
        return
    if relay_image_id is None:
        raise SessionError("licensed Sandbox issuance lacks an immutable relay image")
    try:
        license_relay.validate(relay, name, profile, labels, relay_image_id)
    except RelayDockerError as exc:
        sr.run_argv(["docker", "rm", "-f", name])
        license_relay.remove(relay)
        raise SessionError(f"licensed Sandbox topology failed: {exc}") from exc


def _start_session_container(name: str) -> None:
    """Start a stopped issued container after its relay validation."""
    if idk.container_running(name):
        return
    result = sr.run_argv(["docker", "start", name])
    if result.returncode != 0:
        raise SessionError(f"docker start failed: {docker_cli.failure_detail(result)}")
