"""The headless Sandbox up transaction.

One request (:func:`prepare_up_request`), the transaction with roll-forward
rebuild and unverified-candidate cleanup (:func:`run_up_transaction`), and the
strict probe of the canonical headless container (:func:`probe_headless_container`).
The Docker and spec helpers it shares with the rest of the Session runtime are
reached as ``_session_ops`` attributes.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from booley.config.sandbox import project_sandbox_image
from booley.core import booley_dir_parts, docker_cli
from booley.core.booley_dir import create_t3_worktrees_folder
from booley.core.boundary import BoundaryError
from booley.core.project_identity import project_label_id
from booley.eda.provisioning.licensing.flexnet_docker import RelayDockerError
from booley.runtime import host_docker as idk
from booley.runtime import sandbox_spec
from booley.runtime.images import IdentityStatus, compare_issued_build, compare_issued_image
from booley.runtime.project_prepare import find_post_setup_hook
from booley.runtime.session import _session_ops as ops
from booley.runtime.session import (
    incontainer_setup,
    license_relay,
    session_admission,
    session_argv,
)
from booley.runtime.session import session_issuance as runtime_spec
from booley.runtime.session_errors import SessionError

if TYPE_CHECKING:
    from booley.eda.provisioning.licensing.flexnet_docker import RelayResources
    from booley.runtime.session.session_admission import Sandbox

logger = logging.getLogger(__name__)

_MAIN_CHECKOUT_SETUP = "python -m booley.harness.incontainer_post_setup"
_T = TypeVar("_T")
_REBUILD_RERUN = "Run `booley session up --rebuild` again once the cause is fixed."


def _preflight(spec: sandbox_spec.SandboxSpec, *, license_required: bool = False) -> None:
    """Refuse to start when Booley's Docker objects are absent.

    The spec was already validated against host ``[sandbox] egress``, so its
    ``networks`` name the mode's network: the egress network must exist,
    and the routed unproxied network is created on demand.
    """
    networks = spec.networks
    if sandbox_spec.EGRESS_NETWORK in networks and not idk.network_exists(
        sandbox_spec.EGRESS_NETWORK
    ):
        raise SessionError(
            f"the '{sandbox_spec.EGRESS_NETWORK}' network does not exist — run `booley init` "
            "first (it creates the network, egress proxy, and idle reaper)"
        )
    if sandbox_spec.UNPROXIED_NETWORK in networks:
        try:
            idk.ensure_unproxied_network()
        except RuntimeError as exc:
            raise SessionError(f"cannot prepare {sandbox_spec.UNPROXIED_NETWORK}: {exc}") from exc
    if not idk.image_exists(spec.image):
        raise SessionError(f"the sandbox image '{spec.image}' is not built — run `booley init`")
    if license_required:
        from booley.eda.provisioning.licensing.flexnet_docker import RELAY_IMAGE

        if not idk.image_exists(RELAY_IMAGE):
            raise SessionError(
                f"the license relay image '{RELAY_IMAGE}' is not built — run `booley init` "
                "before starting this licensed Sandbox"
            )


def _warn_on_stale_sandbox_image(spec: sandbox_spec.SandboxSpec, workspace: Path) -> None:
    """Warn once when the issued Sandbox Image drifts from config or host Booley code.

    Advisory only: the issued SandboxSpec is the user's to refresh or reseed, never
    rewritten behind their back. Both checks prove mismatch before warning so
    equivalent same-source rebuilds and unlabeled images stay silent.
    """
    spec_image = spec.image
    reasons: list[str] = []
    expected = project_sandbox_image(workspace)
    if spec_image != expected:
        comparison = compare_issued_image(spec_image, expected, project_root=workspace)
        if comparison.status is IdentityStatus.MATCH:
            logger.debug(
                "[sandbox].image tag %r moved to an equivalent Sandbox Image; "
                "the issued immutable image remains current",
                expected,
            )
        elif comparison.status is IdentityStatus.MISMATCH:
            reasons.append(f"issued SandboxSpec image != [sandbox].image '{expected}'")
    build = compare_issued_build(spec_image)
    if build.status is IdentityStatus.MISMATCH:
        reasons.append(f"it contains stale Booley code ({build.detail})")
    if reasons:
        logger.warning(
            "issued Sandbox Image '%s' is out of date: %s; %s",
            spec_image,
            ", and ".join(reasons),
            ops.sandbox_remedy(workspace),
        )


def _warn_on_stale_session_containers(spec: sandbox_spec.SandboxSpec, workspace: Path) -> None:
    """Warn when a live Sandbox was created from a superseded image.

    A rebuild moves the tag but never touches running containers, so a fresh
    build is silently not what the open session executes. Uses
    :func:`sessions_on_stale_image`, which compares resolved image IDs.
    """
    for name in ops.sessions_on_stale_image(workspace, spec.image):
        logger.warning(
            "container '%s' is running an image superseded by a rebuild of "
            "'%s'; to pick up the new image, %s.",
            name,
            spec.image,
            ops.stale_image_advice(workspace),
        )


def _unbounded_docker_runner(args: list[str], _timeout: int) -> subprocess.CompletedProcess[str]:
    """A ``Runner`` that ignores the bound: refresh inspection has always waited for Docker."""
    return ops.run_argv(["docker", *args])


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
    name = sandbox_spec.session_container_name(workspace)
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


def remove_headless_container(
    workspace: Path, *, before_stop: Callable[[Sandbox], None] | None = None
) -> str | None:
    """Verify ownership, stop if running, and remove this Project's canonical headless Sandbox."""
    name = sandbox_spec.session_container_name(workspace)
    found = probe_headless_container(workspace)
    if found is None:
        return None
    if not found.is_project_sandbox(project_label_id(str(workspace.resolve()))):
        raise SessionError(
            f"container {name!r} is not this Project's headless Sandbox; it was not "
            "modified; inspect it, then remove or rename it"
        )
    container_id = found.state.get("Id")
    if not isinstance(container_id, str) or not container_id:
        raise SessionError(f"Sandbox {name!r} has no immutable container identity")
    was_running = bool(found.state["State"]["Running"])
    if was_running and before_stop is not None:
        selected = ops.resolve_running_sandbox(workspace)
        if selected is not None and selected.name == name:
            before_stop(selected)
    commands = (
        (["docker", "stop", container_id], ["docker", "rm", "-f", container_id])
        if was_running
        else (["docker", "rm", "-f", container_id],)
    )
    for argv in commands:
        result = ops.run_argv(argv)
        if result.returncode:
            detail = docker_cli.failure_detail(result, f"docker {argv[1]} failed")
            raise SessionError(f"cannot remove headless Sandbox {name!r}: {detail}")
    return container_id


def _remove_session_candidate(name: str) -> None:
    removed = ops.run_argv(["docker", "rm", "-f", name])
    if removed.returncode:
        raise SessionError(
            f"could not remove failed Session candidate {name!r}: "
            f"{docker_cli.failure_detail(removed)}"
        )


def _rebuild_step(name: str, state: Callable[[], str], call: Callable[[], _T]) -> _T:
    """Run one rebuild step; a failure names the step and what the Sandbox looks like now."""
    try:
        return call()
    except (RuntimeError, OSError) as exc:
        raise SessionError(
            f"session rebuild failed while {name}: {exc}. {state()} {_REBUILD_RERUN}"
        ) from exc


def _rebuild_state(workspace: Path, canonical: str, *, replacing: bool) -> str:
    """Describe the Project's Sandbox state after a rebuild step fails."""
    try:
        running = ops.resolve_running_sandbox(workspace)
    except SessionError as exc:
        return f"The Sandbox state could not be read: {exc}."
    if running is not None or idk.container_running(canonical):
        active = running.name if running is not None else canonical
        if replacing:
            return f"An unverified replacement Sandbox {active!r} is running."
        return f"Sandbox {active!r} is still running."
    if idk.container_exists(canonical):
        label = "An unverified Sandbox container" if replacing else "Container"
        return f"{label} {canonical!r} was left in place; no Sandbox is running."
    return "No Sandbox is running."


def _remove_for_rebuild(
    workspace: Path, request: UpRequest, before_stop: Callable[[Sandbox], None] | None
) -> None:
    """Prove startability before removing the canonical headless Sandbox."""
    # Built and discarded: it checks gateway exports and credential policy with no Docker call.
    session_argv.docker_run_argv_from_spec(request.spec, request.name)
    remove_headless_container(workspace, before_stop=before_stop)


def _remove_failed_candidate(request: UpRequest, *, relay_created: bool) -> None:
    """Remove an unverified candidate and any topology created only for it."""
    if idk.container_exists(request.name):
        _remove_session_candidate(request.name)
    if relay_created:
        license_relay.remove(request.relay)


@dataclass(frozen=True)
class UpRequest:
    spec: sandbox_spec.SandboxSpec
    issuance: runtime_spec.Issuance
    profile: Any
    name: str
    labels: tuple[str, ...]
    relay: RelayResources
    ui: bool = True


def _startup_refusal(workspace: Path, exc: runtime_spec.RuntimeSpecError) -> SessionError:
    differences = exc.differences if isinstance(exc, runtime_spec.SpecDriftError) else ()
    return SessionError(
        f"refusing Sandbox startup: {exc}; {ops.spec_refusal_remedy(workspace, exc)}"
        + "".join(f"\n  {line}" for line in differences)
    )


def validate_up_spec(workspace: Path) -> runtime_spec.IssuedSandboxSpec:
    """Validate the host-issued SandboxSpec in PrivateStore and its pinned image."""
    try:
        return runtime_spec.validate_issued(workspace)
    except runtime_spec.RuntimeSpecError as exc:
        raise _startup_refusal(workspace, exc) from exc


def require_current_spec(
    workspace: Path,
    spec: sandbox_spec.SandboxSpec,
    issuance: runtime_spec.Issuance,
    *,
    agent_clis: tuple[str, ...] | None = None,
) -> None:
    """Refuse to start a Sandbox from a spec the Project configuration no longer builds.

    Call it before anything is stopped, removed, created or resumed. A running
    Sandbox keeps the issuance it started with, so attaching never calls it.
    """
    try:
        runtime_spec.require_current_spec(
            workspace, runtime_spec.IssuedSandboxSpec(spec, issuance), agent_clis=agent_clis
        )
    except runtime_spec.RuntimeSpecError as exc:
        raise _startup_refusal(workspace, exc) from exc


def prepare_up_request(workspace: Path) -> UpRequest:
    issued = validate_up_spec(workspace)
    profile = ops.requested_issued_license(workspace, issued.issuance)
    _preflight(issued.spec, license_required=profile is not None)
    _prepare_t3_worktrees(issued.issuance)
    _warn_on_stale_sandbox_image(issued.spec, workspace)
    return UpRequest(
        issued.spec,
        issued.issuance,
        profile,
        sandbox_spec.session_container_name(workspace),
        runtime_spec.labels(issued.issuance),
        license_relay.resources(workspace),
    )


def _prepare_t3_worktrees(issuance: runtime_spec.Issuance) -> None:
    """Give the Sandbox's bound Booley Directory a self-ignoring ``t3-worktrees/``."""
    # validate_up_spec refuses a stamp whose bind source is absent or not canonical.
    assert issuance.project_data_source is not None
    booley_dir = Path(issuance.project_data_source)
    try:
        create_t3_worktrees_folder(booley_dir)
    except OSError as exc:
        raise SessionError(
            f"cannot prepare {booley_dir_parts.T3_WORKTREES.under(booley_dir)}: {exc}"
        ) from exc


def _create_or_resume_session(workspace: Path, request: UpRequest, *, exists: bool) -> bool:
    if not exists or not idk.container_running(request.name):
        try:
            session_admission.admit_start(
                workspace, target_name=request.name, run=ops.docker_runner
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
    hook_results: list[subprocess.CompletedProcess[str]] = []
    if created and request.spec.post_create_command:
        hook_results.append(
            ops.run_hook(request.name, request.spec.post_create_command, "postCreateCommand", env)
        )
    if request.spec.post_start_command:
        hook_results.append(
            ops.run_hook(request.name, request.spec.post_start_command, "postStartCommand", env)
        )
    if request.ui:
        ops.warn_if_t3_unregistered(*hook_results)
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
        result = ops.run_argv(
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
    # Pre-check so a missing gateway variable is named directly instead of a generic mismatch.
    session_argv.require_forwarded_gateway_for_spec(request.spec)
    if not ops.container_matches_issuance(request.name, request.issuance, spec=request.spec):
        raise SessionError(
            f"existing Sandbox {request.name!r} does not match the current host "
            f"issuance; {ops.sandbox_remedy(workspace)}"
        )


def _start_and_verify(
    workspace: Path,
    request: UpRequest,
    *,
    expected_image_id: str | None,
    expected_wheel_source_fingerprint: str | None,
    expected_wheel_sha256: str | None,
) -> None:
    exists = idk.container_exists(request.name)
    if exists:
        _require_resumable(workspace, request)
    candidate_ready = False
    relay_created = False
    try:
        relay_created = _create_or_resume_session(workspace, request, exists=exists)
        candidate_ready = True
        if expected_image_id is not None:
            if not ops.container_matches_issuance(
                request.name, request.issuance, spec=request.spec
            ):
                raise SessionError(
                    "refreshed Sandbox labels or network topology do not match "
                    "the replacement issuance"
                )
            ops.verify_refreshed_session(
                workspace,
                expected_image_id,
                expected_wheel_source_fingerprint=expected_wheel_source_fingerprint,
                expected_wheel_sha256=expected_wheel_sha256,
            )
    except BaseException:
        if not exists and candidate_ready:
            _remove_failed_candidate(request, relay_created=relay_created)
        raise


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
    if rebuild:
        _rebuild_step(
            "removing the previous Sandbox",
            lambda: _rebuild_state(workspace, request.name, replacing=False),
            lambda: _remove_for_rebuild(workspace, request, before_stop),
        )
        _rebuild_step(
            "removing the license relay",
            lambda: _rebuild_state(workspace, request.name, replacing=True),
            lambda: license_relay.remove(request.relay),
        )
        _rebuild_step(
            "starting the replacement Sandbox",
            lambda: _rebuild_state(workspace, request.name, replacing=True),
            lambda: _start_and_verify(
                workspace,
                request,
                expected_image_id=expected_image_id,
                expected_wheel_source_fingerprint=expected_wheel_source_fingerprint,
                expected_wheel_sha256=expected_wheel_sha256,
            ),
        )
    else:
        _start_and_verify(
            workspace,
            request,
            expected_image_id=expected_image_id,
            expected_wheel_source_fingerprint=expected_wheel_source_fingerprint,
            expected_wheel_sha256=expected_wheel_sha256,
        )
    # Last, so it judges the container that actually ended up running (a
    # just-created one trivially matches its image and stays silent).
    _warn_on_stale_session_containers(request.spec, workspace)


def _create_session_container(
    spec: sandbox_spec.SandboxSpec,
    name: str,
    labels: tuple[str, ...],
    profile: Any,
    relay: RelayResources,
    relay_created: bool,
    relay_image_id: str | None,
) -> None:
    """Create the issued Session and roll back every owned relay on failure."""
    result = ops.run_argv(session_argv.docker_run_argv_from_spec(spec, name))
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
        ops.run_argv(["docker", "rm", "-f", name])
        license_relay.remove(relay)
        raise SessionError(f"licensed Sandbox topology failed: {exc}") from exc


def _start_session_container(name: str) -> None:
    """Start a stopped issued container after its relay validation."""
    if idk.container_running(name):
        return
    result = ops.run_argv(["docker", "start", name])
    if result.returncode != 0:
        raise SessionError(f"docker start failed: {docker_cli.failure_detail(result)}")
