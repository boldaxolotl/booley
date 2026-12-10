"""Lifecycle for the Sandbox container (``booley session``).

This is the supported way into the Sandbox: host issuance persists the typed
:class:`SandboxSpec` in ``PrivateStore``, and this module derives the
``docker run`` argv from it through :mod:`session_argv`: mounts, env, network,
user, and lifecycle hooks. It is emphatically
*not* the ``booley up`` daemon the lineage rejected (see ``host_docker``):
nothing is supervised here.
The container carries the ``booley.role=interactive`` label, so the idle reaper
owns its lifecycle.

The long-lived Docker objects (egress network, proxy, reaper) remain ``booley
init``'s to create; this module only refuses to start without them.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from booley.core import docker_cli
from booley.core.boundary import require_dict, require_str
from booley.core.sandbox_layout import DASHBOARD_PORT
from booley.runtime import host_docker as idk
from booley.runtime import sandbox_apply, sandbox_spec
from booley.runtime.session import (
    _session_ops,
    incontainer_setup,
    license_relay,
    runtime_attachment,
    sandbox_up,
    session_admission,
    session_argv,
)
from booley.runtime.session._session_ops import (
    container_matches_issuance,
    requested_issued_license,  # noqa: F401 - public re-export for runtime callers and tests
    resolve_running_sandbox,
    run_argv,
    sandbox_remedy,
    sessions_on_stale_image,  # noqa: F401 - public re-export for runtime callers and tests
    stale_image_advice,  # noqa: F401 - public re-export for runtime callers and tests
    verify_refreshed_session,
)
from booley.runtime.session.session_admission import Sandbox
from booley.runtime.session_errors import (
    RecoveryPendingError,
    SandboxEntrySkippedError,
    SessionError,
)

if TYPE_CHECKING:
    from booley.eda.provisioning.licensing.flexnet_docker import RelayResources
    from booley.runtime.session.session_issuance import Issuance
    from booley.runtime.session.t3_relay import RelayObservation, RelayStart

logger = logging.getLogger(__name__)

# Public re-export for harness callers and tests.
session_container_name = sandbox_spec.session_container_name

# The in-Sandbox entry of the UI controls, followed by a verb.
_T3_ENTRY = "python -m booley.harness.incontainer_t3 "


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


def _warn_on_unforwarded_credentials(spec: sandbox_spec.SandboxSpec) -> None:
    """Warn for each exported credential the spec's Agent CLIs allow but do not forward.

    The forwarded credentials are fixed when the spec is issued, so a key exported only
    later does not reach this Sandbox.
    """
    issued = {*spec.env, *spec.forwarded_env_keys}
    for key in sorted(session_argv.allowed_credential_keys_for_spec(spec) - issued):
        if os.environ.get(key, "").strip():
            logger.warning(
                "%s is exported but this Sandbox was issued without it, so the Sandbox "
                "cannot use it; to include it, re-run `booley init` with %s exported, "
                "then rebuild the Sandbox",
                key,
                key,
            )


def _refresh_candidate_matches(found: sandbox_up.HeadlessContainer, issuance: Issuance) -> bool:
    from booley.runtime.session import session_issuance as runtime_spec

    return found.state.get("Image") == issuance.image_id and runtime_spec.labels_cover(
        issuance, found.labels
    )


def _refresh_project_id(issuance: Issuance) -> str:
    from booley.runtime.session import session_issuance as runtime_spec

    values = dict(label.split("=", 1) for label in runtime_spec.labels(issuance))
    return values[docker_cli.PROJECT_ID_LABEL]


@dataclass(frozen=True, slots=True)
class EnsureResult:
    """Selected Sandbox and whether this invocation ran its startup hooks."""

    name: str
    started: bool
    relay: RelayStart | None = None


def _up_unlocked(
    workspace: Path,
    *,
    rebuild: bool = False,
    expected_image_id: str | None = None,
    expected_wheel_source_fingerprint: str | None = None,
    expected_wheel_sha256: str | None = None,
) -> str:
    return _ensure_unlocked(
        workspace,
        rebuild=rebuild,
        expected_image_id=expected_image_id,
        expected_wheel_source_fingerprint=expected_wheel_source_fingerprint,
        expected_wheel_sha256=expected_wheel_sha256,
    ).name


def ensure(
    workspace: Path,
    *,
    rebuild: bool = False,
    ui: bool = True,
    before_stop: Callable[[Sandbox], None] | None = None,
) -> EnsureResult:
    """Ensure a Sandbox and expose startup metadata to the CLI.

    Without *ui* nothing starts T3 Code, its relay or the Dashboard; a Sandbox that already runs
    keeps them, and one this call starts drops the relay left from before.
    ``before_stop`` is called before *rebuild* stops a running Sandbox.
    """
    from booley.runtime.lifecycle_lock import host_lifecycle_lock
    from booley.runtime.session import t3_relay

    with host_lifecycle_lock("session up"):
        _recover_before_lifecycle("booley session up")
        result = _ensure_unlocked(workspace, rebuild=rebuild, ui=ui, before_stop=before_stop)
        if result.started and not ui:
            # Its record would otherwise tell Doctor that a UI should be running.
            t3_relay.stop(workspace)
            # `stop` keeps a record whose process it cannot observe: fail, as that raises.
            t3_relay.observe(workspace, result.name)
        if not ui:
            return result
        if not result.started:  # a Sandbox left running by `up --no-ui` has no UI yet
            _session_ops.run_hook(result.name, _T3_ENTRY + "start", "T3 Code start")
        return replace(result, relay=t3_relay.start(workspace, result.name))


def _ensure_unlocked(
    workspace: Path,
    *,
    rebuild: bool = False,
    expected_image_id: str | None = None,
    expected_wheel_source_fingerprint: str | None = None,
    expected_wheel_sha256: str | None = None,
    ui: bool = True,
    before_stop: Callable[[Sandbox], None] | None = None,
) -> EnsureResult:
    """Reuse the selected Sandbox, or run the headless startup transaction."""
    sandbox_up.validate_up_spec(workspace)
    refuse_devcontainers_containers(workspace)
    _reissue_for_both_clis(workspace, rebuild=rebuild, before_stop=before_stop)
    request = replace(sandbox_up.prepare_up_request(workspace), ui=ui)
    _warn_on_unforwarded_credentials(request.spec)
    selected = resolve_running_sandbox(workspace)
    if rebuild and selected is not None and selected.name != request.name:
        raise SessionError(
            f"headless Sandbox {selected.name!r} has an unexpected name; "
            "stop it before rebuilding the canonical Sandbox"
        )
    if selected is not None and not rebuild:
        _validate_selected_runtime(request, selected)
        if expected_image_id is not None:
            verify_refreshed_session(
                workspace,
                expected_image_id,
                expected_wheel_source_fingerprint=expected_wheel_source_fingerprint,
                expected_wheel_sha256=expected_wheel_sha256,
            )
        return EnsureResult(selected.name, False)
    if resolve_running_sandbox(workspace) != selected:
        raise SessionError("Sandbox identity changed before startup; retry")
    sandbox_up.require_current_spec(workspace, request.spec, request.issuance)
    sandbox_up.run_up_transaction(
        workspace,
        request,
        rebuild=rebuild,
        expected_image_id=expected_image_id,
        expected_wheel_source_fingerprint=expected_wheel_source_fingerprint,
        expected_wheel_sha256=expected_wheel_sha256,
        before_stop=before_stop,
    )
    return EnsureResult(request.name, True)


def _reissue_for_both_clis(
    workspace: Path, *, rebuild: bool, before_stop: Callable[[Sandbox], None] | None = None
) -> None:
    """Reissue, once, a spec issued before every Sandbox offered both Agent CLIs.

    The caller has validated the old spec, which stays valid while its Sandbox runs.
    A running Sandbox keeps its spec until it next starts, unless *rebuild* replaces it;
    one under another name is left for the caller to refuse. Any change but the CLIs
    is refused as for any start, so the reissue reseals no other drift. The old
    container goes first, since its mounts cannot match the new spec; state volumes
    stay, so each CLI keeps its login. An interruption leaves the old record and no
    container, and the next start reissues again.
    """
    from booley.runtime.session import session_issuance

    found = session_issuance.issued_before_both_clis(workspace)
    if found is None:
        return
    selected = resolve_running_sandbox(workspace)
    canonical = sandbox_spec.session_container_name(workspace)
    if selected is not None and (not rebuild or selected.name != canonical):
        return
    old, request = found

    def require_current_for_old_clis() -> None:
        clis = tuple(old.spec.cli_policies)
        sandbox_up.require_current_spec(workspace, old.spec, old.issuance, agent_clis=clis)

    require_current_for_old_clis()
    try:
        preview = session_issuance.preview_issuance(request)
        sandbox_up.remove_headless_container(workspace, before_stop=before_stop)
        license_relay.remove(license_relay.resources(workspace))
        # Its agent could edit booley.toml until the old Sandbox stopped: check again,
        # and `issue` refuses any later change that the preview does not hold.
        require_current_for_old_clis()
        session_issuance.issue(request, expected=preview)
    except session_issuance.RuntimeSpecError as exc:
        raise SessionError(
            f"cannot reissue the Sandbox spec for both Agent CLIs: {exc}; "
            f"{_session_ops.spec_refusal_remedy(workspace, exc)}"
        ) from exc
    print(
        "Reissued the Sandbox spec so it offers both Agent CLIs; the Sandbox is "
        "recreated from it and keeps its Agent CLI logins.",
        file=sys.stderr,
    )


def _recover_before_lifecycle(retry_command: str | None) -> None:
    invalidated = _recover_invalidations_locked()
    if invalidated:
        retry = f"run `{retry_command}` again" if retry_command else "retry the command"
        raise SessionError(f"recovered interrupted Sandbox host state; {retry}")


def _recover_invalidations_locked() -> tuple[str, ...]:
    from booley.runtime.session import issuance_invalidation

    try:
        return issuance_invalidation.recover_all_locked()
    except issuance_invalidation.InvalidationError as exc:
        raise SessionError(str(exc)) from exc


def _has_pending_invalidation(workspace: Path) -> bool:
    from booley.runtime.session import issuance_invalidation

    try:
        return issuance_invalidation.has_pending(workspace)
    except issuance_invalidation.InvalidationError as exc:
        raise SessionError(str(exc)) from exc


def up(workspace: Path, *, rebuild: bool = False, expected_image_id: str | None = None) -> str:
    """Create or start one Session while excluding other host mutations."""
    from booley.runtime.lifecycle_lock import host_lifecycle_lock

    with host_lifecycle_lock("session up"):
        _recover_before_lifecycle("booley session up")
        return _up_unlocked(workspace, rebuild=rebuild, expected_image_id=expected_image_id)


class DevContainersContainerError(SandboxEntrySkippedError):
    """A container Dev Containers created exists for this Project."""


def refuse_devcontainers_containers(workspace: Path) -> None:
    """Refuse to start a Sandbox while a Dev Containers container exists for *workspace*."""
    try:
        names = session_admission.devcontainers_containers(
            workspace, run=_session_ops.docker_runner
        )
    except session_admission.AdmissionError as exc:
        raise SessionError(str(exc)) from exc
    if names:
        message, fix = session_admission.devcontainers_finding(names)
        raise DevContainersContainerError(f"{message}; {fix}")


def recovery_pending() -> bool:
    """Report, without changing host state, whether any Project has a pending invalidation."""
    from booley.runtime.session import issuance_invalidation

    try:
        return issuance_invalidation.shared_recovery_blocks_command(read_only=True)
    except issuance_invalidation.InvalidationError as exc:
        raise SessionError(str(exc)) from exc


def up_without_recovery(workspace: Path) -> str:
    """Create or start the Project's Sandbox, refusing instead of completing pending recovery.

    The check runs under the lifecycle lock, so an invalidation journaled after
    a caller's own check is refused, never completed.
    """
    from booley.runtime.lifecycle_lock import host_lifecycle_lock

    with host_lifecycle_lock("Doctor Sandbox start"):
        if recovery_pending():
            raise RecoveryPendingError
        refuse_devcontainers_containers(workspace)
        return _up_unlocked(workspace)


def validate(workspace: Path) -> str:
    """Validate the host-issued spec used by the headless CLI."""
    from booley.runtime.session import session_issuance as runtime_spec

    if _has_pending_invalidation(workspace):
        raise SessionError("Sandbox recovery is pending; run a lifecycle command")

    try:
        issued = runtime_spec.validate_issued(workspace)
    except runtime_spec.RuntimeSpecError as exc:
        raise SessionError(f"{exc}; {_session_ops.spec_refusal_remedy(workspace, exc)}") from exc
    selected = resolve_running_sandbox(workspace)
    if selected is None:  # what `session up` would start; a running Sandbox keeps its issuance
        sandbox_up.require_current_spec(workspace, issued.spec, issued.issuance)
    elif not container_matches_issuance(
        selected.container_id, issued.issuance, spec=issued.spec, expected_id=selected.container_id
    ):
        raise SessionError("running Sandbox does not match the current host issuance")
    return issued.issuance.spec_sha256


def _ambiguous_sandbox_remedy(names: list[str]) -> str:
    """Name the manual inspection for Sandbox resources Booley cannot identify as its own."""
    joined = ", ".join(repr(name) for name in names)
    return f"inspect ambiguous Sandbox resource(s) {joined}; Booley will not remove them automatically"


def _strict_all_sandbox_states(project_id: str) -> list[tuple[str, dict[str, Any]]]:
    """Inspect this Project's running or stopped Sandbox containers."""
    return _strict_sandbox_states(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label={sandbox_spec.INTERACTIVE_ROLE_LABEL}",
            "--filter",
            f"label={docker_cli.PROJECT_ID_LABEL}={project_id}",
            "--format",
            "{{.Names}}",
        ],
        inventory_error="cannot inventory Sandbox containers",
    )


def _strict_sandbox_states(
    inventory_argv: list[str], *, inventory_error: str
) -> list[tuple[str, dict[str, Any]]]:
    """Inspect every container returned by a strict Sandbox inventory."""
    names = _session_ops.docker_stdout(inventory_argv)
    if names is None:
        raise SessionError(inventory_error)
    states: list[tuple[str, dict[str, Any]]] = []
    for name in (line.strip() for line in names.splitlines()):
        if not name:
            continue
        state = _session_ops.probe_container(name, docker_cli.inspect)
        if state is None:
            raise SessionError(f"cannot inspect Sandbox {name!r}")
        states.append((name, state))
    return states


def issued_runtime_drift_fix(
    workspace: Path, drifted: list[str], *, checkout: Path | None = None
) -> str:
    """Return the documented recreate steps for each drifted Sandbox resource."""
    canonical = session_container_name(workspace)
    managed = session_admission.image_is_managed(workspace)
    ambiguous = [name for name in drifted if name != canonical]
    actions: list[str] = []
    if ambiguous:
        actions.append(_ambiguous_sandbox_remedy(ambiguous))
    if canonical in drifted or not actions:
        actions.append(sandbox_apply.apply_steps(managed=managed, checkout=checkout))
    return "; ".join(actions)


def _remove_stopped_session_container(name: str) -> None:
    """Remove one inspected-stopped container without crossing a start race."""
    result = run_argv(["docker", "rm", name])
    if result.returncode != 0:
        detail = docker_cli.failure_detail(result, "docker rm failed")
        raise SessionError(
            f"cannot remove stale Sandbox {name!r}: {detail}. Booley will "
            "not force-remove it because it may have become active; stop the "
            "container and retry"
        )
    logger.info("removed stopped stale Sandbox %r", name)


@dataclass(frozen=True, slots=True)
class StoppedHeadlessRuntimePlan:
    """Read-only reconciliation decision for init-owned headless resources."""

    container_name: str | None = None
    relay: RelayResources | None = None

    @property
    def pending(self) -> bool:
        return self.container_name is not None or self.relay is not None


def plan_stopped_headless_runtime_reconciliation(
    workspace: Path, issuance: Issuance
) -> StoppedHeadlessRuntimePlan:
    """Inspect the cleanup ordinary init would apply, without changing Docker."""
    name = session_container_name(workspace)
    project_id = _refresh_project_id(issuance)
    found = sandbox_up.probe_headless_container(workspace)
    container = None
    if found is not None:
        if not found.is_project_sandbox(project_id):
            raise SessionError(
                f"container {name!r} is not the issued Sandbox for this Project; "
                "it was not modified"
            )
        if _refresh_candidate_matches(found, issuance):
            return StoppedHeadlessRuntimePlan()
        if found.state["State"]["Running"]:
            raise SessionError(
                f"running Sandbox {name!r} uses an older host issuance; "
                f"{sandbox_remedy(workspace)}"
            )
        _assert_no_other_project_sessions(project_id, excluding=name)
        container = name
    relay = license_relay.resources(workspace)
    if not license_relay.exists(relay) or license_relay.matches_issuance(relay, issuance):
        return StoppedHeadlessRuntimePlan(container_name=container)
    if container is None:
        _assert_no_other_project_sessions(project_id)
    return StoppedHeadlessRuntimePlan(container_name=container, relay=relay)


def reconcile_stopped_headless_runtime(workspace: Path, issuance: Issuance) -> bool:
    """Remove a stopped headless Runtime that predates *issuance*.

    ``booley init`` regenerates and reissues the Sandbox spec. A stopped
    canonical container cannot adopt that new issuance, so preserving it would
    make the next ``session up`` fail. Active containers are left alone, and the
    canonical name is never modified until its Project ownership is proven.
    """
    plan = plan_stopped_headless_runtime_reconciliation(workspace, issuance)
    if plan.container_name is not None:
        _remove_stopped_session_container(plan.container_name)
        logger.info("reconciled stopped headless Sandbox %r", plan.container_name)
    if plan.relay is not None:
        license_relay.remove(plan.relay)
    return plan.pending


def _assert_no_other_project_sessions(project_id: str, *, excluding: str = "") -> None:
    names = tuple(
        name for name, _state in _strict_all_sandbox_states(project_id) if name != excluding
    )
    if names:
        joined = ", ".join(repr(name) for name in names)
        raise SessionError(
            f"cannot reconcile stale Sandbox resources while other Project "
            f"Sessions exist: {joined}; stop them and retry `booley init`"
        )


# An argv element carrying a Windows drive path (`C:\...` or `C:/...`), anywhere
# in the string so `--report-dir=C:/tmp/x` is caught alongside a bare value.
_HOST_PATH_IN_ARG_RE = re.compile(r"(?:^|=)[A-Za-z]:[\\/]")


def _warn_on_mangled_args(command: list[str]) -> None:
    """Warn when a forwarded argument holds a Windows path (MSYS argv rewriting).

    ``booley`` is a native Windows exe, so Git Bash/MSYS translates POSIX-looking
    argv on the way in: ``-- ... --report-dir /tmp/rep`` arrives here already
    rewritten to ``C:/Users/<you>/AppData/Local/Temp/rep``. We hand the command
    to ``docker exec`` verbatim (correctly — we cannot know which arguments are
    paths), but inside the Linux container that string denotes nothing, and a
    program that treats it as a path will silently create a junk ``C:`` directory
    in the bind-mounted workspace rather than fail. The EDA tools now reject such a
    ``--report-dir`` outright; this catches the same mangling for every other
    argument, where we can only advise.
    """
    suspects = [a for a in command if _HOST_PATH_IN_ARG_RE.search(a)]
    if not suspects:
        return
    logger.warning(
        "argument(s) %s look like Windows host paths, which do not exist inside "
        "the Sandbox — Git Bash/MSYS rewrites '/tmp/...' style "
        "arguments when it launches booley. If you meant a container path, "
        "re-run with MSYS_NO_PATHCONV=1 (or MSYS2_ARG_CONV_EXCL='*'), or double "
        "the leading slash ('//tmp/rep').",
        ", ".join(repr(s) for s in suspects),
    )


def _validate_selected_runtime(request: sandbox_up.UpRequest, selected: Sandbox) -> None:
    # Pre-check so a missing gateway variable is named directly instead of a generic mismatch.
    session_argv.require_forwarded_gateway_for_spec(request.spec)
    if not container_matches_issuance(
        selected.container_id,
        request.issuance,
        spec=request.spec,
        expected_id=selected.container_id,
    ):
        raise SessionError(
            f"running Sandbox {selected.name!r} does not match the current host "
            "issuance; rebuild or stop it before retrying"
        )


def _select_or_start_project_runtime(workspace: Path) -> tuple[Sandbox, dict[str, str]]:
    """Select the one current runtime, or create/resume the headless Sandbox."""
    sandbox_up.validate_up_spec(workspace)
    selected = resolve_running_sandbox(workspace)
    if selected is None:
        refuse_devcontainers_containers(workspace)
        _reissue_for_both_clis(workspace, rebuild=False)
    request = sandbox_up.prepare_up_request(workspace)
    command_env = dict(request.spec.env)
    if selected is not None:
        _validate_selected_runtime(request, selected)
        return selected, command_env
    if resolve_running_sandbox(workspace) is not None:
        raise SessionError("Sandbox appeared before startup; retry")
    sandbox_up.require_current_spec(workspace, request.spec, request.issuance)
    sandbox_up.run_up_transaction(workspace, request, rebuild=False, expected_image_id=None)
    selected = resolve_running_sandbox(workspace)
    if selected is None:
        raise SessionError("Sandbox disappeared after startup; retry")
    _validate_selected_runtime(request, selected)
    return selected, command_env


def run_project_command(
    workspace: Path, command: list[str], *, tty: bool = True, cwd: str | None = None
) -> int:
    """Run one command in this Project's validated Sandbox."""
    from booley.runtime.lifecycle_lock import host_lifecycle_lock

    with host_lifecycle_lock("session command"):
        _recover_before_lifecycle(None)
        selected, command_env = _select_or_start_project_runtime(workspace)
    _warn_on_mangled_args(command)
    try:
        return runtime_attachment.run_command(
            workspace,
            selected.container_id,
            list(command),
            tty=tty,
            env=command_env,
            cwd=cwd,
            sandbox_name=selected.name,
        ).exit_code
    except (OSError, subprocess.SubprocessError) as exc:
        raise SessionError(
            f"could not attach to Sandbox {selected.container_id!r}: {exc}"
        ) from exc


def enter(
    workspace: Path, command: list[str] | None = None, *, tty: bool = True, cwd: str | None = None
) -> int:
    """``docker exec`` into the running session; return the command's exit code.

    With no *command*, opens an interactive login shell. Starts the container
    first if it exists but is stopped, so this is the one entry point a script
    needs.
    """
    return run_project_command(workspace, command or ["/bin/bash", "-l"], tty=tty, cwd=cwd)


@dataclass(frozen=True, slots=True)
class DownResult:
    """Observable resources cleaned by ``session down``."""

    headless: bool = False
    relay: bool = False
    t3_relay: bool = False

    def __bool__(self) -> bool:
        return self.headless or self.relay or self.t3_relay


def _down_unlocked(
    workspace: Path, before_stop: Callable[[Sandbox | None], None] | None = None
) -> DownResult:
    """Stop this Project's Sandboxes.

    ``before_stop`` runs once, with the running Sandbox (``None`` when the container exists
    but is not running), after every refusal and before the stop actually proceeds.
    """
    from booley.runtime.session import t3_relay

    selected = resolve_running_sandbox(workspace)
    name = selected.container_id if selected is not None else session_container_name(workspace)
    relay = license_relay.resources(workspace)
    session_exists = selected is not None or idk.container_exists(name)
    relay_exists = license_relay.exists(relay)
    if session_exists and before_stop is not None:
        before_stop(selected)
    if resolve_running_sandbox(workspace) != selected:
        raise SessionError("Sandbox identity changed before stop; retry")
    if session_exists:
        result = run_argv(["docker", "stop", name])
        if result.returncode:
            detail = docker_cli.failure_detail(result, "docker stop failed")
            raise SessionError(f"cannot stop headless Sandbox {name!r}: {detail}")
        result = run_argv(["docker", "rm", "-f", name])
        if result.returncode:
            detail = docker_cli.failure_detail(result, "docker rm failed")
            raise SessionError(f"cannot remove headless Sandbox {name!r}: {detail}")
    if relay_exists:
        license_relay.remove(relay)
    return DownResult(session_exists, relay_exists, t3_relay.stop(workspace))


def down(
    workspace: Path, *, before_stop: Callable[[Sandbox | None], None] | None = None
) -> DownResult:
    """Stop one Session while excluding other host mutations.

    ``before_stop`` is called under the lifecycle lock when a Sandbox container will be
    stopped; see ``_down_unlocked``.
    """
    from booley.runtime.lifecycle_lock import host_lifecycle_lock

    with host_lifecycle_lock("session down"):
        _recover_before_lifecycle("booley session down")
        return _down_unlocked(workspace, before_stop)


def status(workspace: Path) -> str:
    """Return the Sandbox state, including pending host recovery."""
    if _has_pending_invalidation(workspace):
        return "recovery-pending"
    selected = resolve_running_sandbox(workspace)
    if selected is not None:
        return "running"
    name = session_container_name(workspace)
    if not idk.container_exists(name):
        return "absent"
    return "running" if idk.container_running(name) else "stopped"


_PAIRING_TIMEOUT_S = 60


def _last_line(text: str) -> str:
    """The last non-empty line: a login shell's profile may print before the entry's reply."""
    return next((line for line in reversed(text.splitlines()) if line.strip()), "")


@dataclass(frozen=True, slots=True)
class PairingLink:
    """A T3 Code pairing link: it holds a token, so print it only to the user."""

    url: str


def create_pairing_link(container: str, port: int) -> PairingLink:
    """Ask T3 Code in *container* for a pairing link on the host relay at *port*.

    A refusal names the exit status or the problem, never the Sandbox's output, which holds
    the token.
    """
    prefix = f"http://127.0.0.1:{port}/"
    try:
        result = run_argv(
            session_argv.hook_argv(container, f"{_T3_ENTRY}pair {port}"),
            timeout=_PAIRING_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        raise SessionError(
            f"T3 Code gave no pairing link in {_PAIRING_TIMEOUT_S} seconds"
        ) from None
    if result.returncode:
        if _last_line(result.stdout) == incontainer_setup.T3_PORT_TAKEN:
            raise SessionError(f"T3 Code is off: {incontainer_setup.T3_PORT_TAKEN_MESSAGE}")
        raise SessionError(f"t3 auth pairing create failed (exit {result.returncode})")
    try:
        url = require_str(require_dict(json.loads(_last_line(result.stdout))), "pairUrl")
    except ValueError:
        url = ""
    if not url.startswith(prefix):
        raise SessionError(f"T3 Code's pairing reply is not a link on {prefix}")
    return PairingLink(url)


def pairing_link(workspace: Path) -> PairingLink:
    """A new pairing link for the Project's running Sandbox, through its relay."""
    from booley.runtime.session import t3_relay

    selected = resolve_running_sandbox(workspace)
    if selected is None:
        raise SessionError("no running Sandbox; run `booley session up`")
    port = t3_relay.running_port(workspace, selected.name)
    if port is None:
        raise SessionError("the UI is off; run `booley session up` to start T3 Code and its relay")
    return create_pairing_link(selected.name, port)


@dataclass(frozen=True, slots=True)
class UiState:
    """What the running Sandbox and the host's relay record say about the UI."""

    t3: str  # the Sandbox's "running", "off" or "port-taken"; "unknown" when it gave no answer
    dashboard: str  # the Sandbox's "running", "off" or "skipped"; "unknown" without an answer
    relay: RelayObservation | None
    relay_error: str | None = None


def ui_state(workspace: Path) -> UiState | None:
    """Observe T3 Code, its relay and the Dashboard; ``None`` when no Sandbox runs."""
    from booley.runtime.session import t3_relay

    selected = resolve_running_sandbox(workspace)
    if selected is None:
        return None
    try:
        state = run_argv(
            session_argv.hook_argv(selected.name, f"{_T3_ENTRY}state"), timeout=_PAIRING_TIMEOUT_S
        )
        reply = _last_line(state.stdout) if state.returncode == 0 else ""
    except subprocess.TimeoutExpired:
        reply = ""
    t3_state, _, dashboard = reply.partition(" ")
    t3_state, dashboard = t3_state or "unknown", dashboard or "unknown"
    try:
        relay = t3_relay.observe(workspace, selected.name)
    except t3_relay.T3RelayError as exc:
        return UiState(t3_state, dashboard, None, str(exc))
    return UiState(t3_state, dashboard, relay)


def ui_status(workspace: Path) -> str | None:
    """The T3 Code, relay and Dashboard lines of `session status`; ``None`` without a Sandbox."""
    state = ui_state(workspace)
    if state is None:
        return None
    if state.relay_error is not None:
        relay = "unknown"
    elif state.relay is None or not state.relay.running:
        relay = "off"
    else:
        relay = f"127.0.0.1:{state.relay.port}"
    # "skipped" (no Agent CLI to start it for) reads as off.
    dashboard = "off" if state.dashboard == "skipped" else state.dashboard
    if state.t3 == "off" and relay == "off":
        return f"UI: off\nDashboard: {dashboard}"
    t3 = state.t3
    if t3 == incontainer_setup.T3_PORT_TAKEN:
        t3 = f"off ({incontainer_setup.T3_PORT_TAKEN_MESSAGE})"
    if state.dashboard == "off":
        dashboard = f"not answering on 127.0.0.1:{DASHBOARD_PORT}"
    return f"T3 Code: {t3}\nT3 Code relay: {relay}\nDashboard: {dashboard}"


def refresh_container_id(workspace: Path) -> str:
    """Require the immutable identity of the verified canonical Sandbox."""
    found = sandbox_up.probe_headless_container(workspace)
    state = found.state if found else None
    identity = state.get("Id") if state else None
    if not isinstance(identity, str) or not identity:
        raise SessionError("verified replacement Sandbox has no immutable container identity")
    if state is not None and state["State"]["Running"] is not True:
        raise SessionError("replacement Sandbox is not running after start")
    return identity


SANDBOX_HOST_INSPECTION_REMEDY = (
    "on the host run `booley host doctor` to inspect Sandbox ownership and issuance, "
    "follow its reported repair workflow, then rerun `booley doctor` here"
)


def sandbox_entry_remedy(workspace: Path, exc: Exception, *, checkout: Path | None = None) -> str:
    """Advise on a failure to enter the Project's Sandbox for a diagnostic probe.

    A capacity refusal is cleared by freeing capacity. Anything else (a running
    Sandbox on an older issuance, a Docker failure) needs the Sandbox recreated:
    ``booley init --seed`` alone reissues the spec but never replaces that
    container, so the retry would fail the same way.
    """
    if isinstance(exc, SessionError) and str(exc).startswith("Sandbox start refused:"):
        return "free Sandbox capacity using the command in the refusal, then retry"
    return f"{sandbox_remedy(workspace, checkout=checkout)}, then retry"
