"""The FlexNet License Relay of one Sandbox.

Its Docker objects, their preparation, validation and removal.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from booley.core import docker_cli
from booley.core.boundary import BoundaryError
from booley.eda.provisioning.licensing.flexnet_docker import (
    SESSION_LABEL,
    RelayDockerError,
    RelayProfile,
    RelayResources,
    recreate_relay,
    remove_relay,
    resources_for_session,
    validate_relay,
)
from booley.runtime import host_docker as idk
from booley.runtime.session_errors import SessionError

if TYPE_CHECKING:
    from booley.eda.provisioning.authority import LicenseProfile
    from booley.runtime.session.session_issuance import Issuance

# One object looked up by name answers at once; these bounds only end a hung daemon.
_PROBE_TIMEOUT = 15
_INSPECT_TIMEOUT = 30


def resources(workspace: Path) -> RelayResources:
    """Return deterministic relay resources without reading current authority."""
    return resources_for_session(str(workspace.resolve()))


def exists(relay: RelayResources) -> bool:
    """True when any exact deterministic relay object survived."""
    return (
        idk.container_exists(relay.relay_container)
        or idk.network_exists(relay.private_network)
        or idk.network_exists(relay.outbound_network)
    )


def prepare(
    workspace: Path,
    sandbox: str,
    profile: LicenseProfile | None,
    labels: tuple[str, ...],
    relay_image_id: str | None,
    *,
    sandbox_exists: bool,
) -> bool:
    """Provision before create or validate before resume; return whether created."""
    if profile is None:
        return False
    if relay_image_id is None:
        raise SessionError("licensed Sandbox issuance lacks an immutable relay image")
    if sandbox_exists:
        try:
            validate(resources(workspace), sandbox, profile, labels, relay_image_id)
        except RelayDockerError as exc:
            raise SessionError(f"licensed Sandbox topology is invalid: {exc}") from exc
        return False
    try:
        recreate_relay(
            _relay_profile(profile),
            str(workspace.resolve()),
            image=relay_image_id,
            issuance_labels=labels,
            runner=idk.relay_docker,
        )
    except RelayDockerError as exc:
        raise SessionError(f"could not start licensed Sandbox: {exc}") from exc
    return True


def validate(
    relay: RelayResources,
    sandbox: str | None,
    profile: LicenseProfile,
    labels: tuple[str, ...],
    relay_image_id: str,
) -> None:
    """Raise ``RelayDockerError`` unless the live topology is exactly the issued one.

    Callers word the failure for their own step.
    """
    validate_relay(
        relay,
        sandbox,
        _relay_profile(profile),
        issuance_labels=labels,
        image=relay_image_id,
        runner=idk.relay_docker,
    )


def remove(relay: RelayResources) -> bool:
    """Remove the relay objects; return False when Docker confirms none exists."""
    if _confirmed_absent(relay):
        return False
    try:
        remove_relay(relay, runner=idk.relay_docker)
    except RelayDockerError as exc:
        raise SessionError(f"could not clean up license relay: {exc}") from exc
    return True


def matches_issuance(relay: RelayResources, issuance: Issuance) -> bool:
    """Whether an existing relay is positively owned by and current for issuance."""
    state = _inspect_container(relay.relay_container)
    if state is None:
        return False
    try:
        labels = docker_cli.labels(state["Config"]["Labels"], allow_empty=True)
    except BoundaryError as exc:
        raise SessionError("Sandbox inspection contains invalid labels") from exc
    if (
        labels.get(docker_cli.ROLE_LABEL) != "license-relay"
        or labels.get(SESSION_LABEL) != relay.session_id
    ):
        raise SessionError(
            f"license relay {relay.relay_container!r} is not owned by this Project; "
            "it was not modified"
        )
    from booley.runtime.session import session_issuance as runtime_spec

    return state.get("Image") == issuance.relay_image_id and runtime_spec.labels_cover(
        issuance, labels
    )


def _relay_profile(profile: LicenseProfile) -> RelayProfile:
    """Translate the authority record into the relay module's validated type."""
    return RelayProfile(
        profile.server_ipv4, profile.server_hostid, profile.lmgrd_port, profile.vendor_port
    )


def _confirmed_absent(relay: RelayResources) -> bool:
    """True only when Docker answers that each relay object is missing.

    Unlike :func:`exists`, a probe Docker cannot answer does not count as absent.
    """
    objects = (
        ("container", relay.relay_container),
        ("network", relay.private_network),
        ("network", relay.outbound_network),
    )
    for kind, name in objects:
        try:
            docker_cli.inspect(idk.relay_docker, kind, name, timeout=_PROBE_TIMEOUT)
        except docker_cli.InspectError as exc:
            detail = "" if exc.result is None else exc.result.stderr.casefold()
            if "no such" in detail or "not found" in detail:
                continue
        except (OSError, subprocess.SubprocessError):
            pass
        return False
    return True


def _inspect_container(name: str) -> dict[str, Any] | None:
    """Inspect the relay container; ``None`` when Docker says it is gone."""
    try:
        state = docker_cli.inspect(idk.query_runner(), "container", name, timeout=_INSPECT_TIMEOUT)
    except docker_cli.InspectError as exc:
        if exc.result is None:
            raise SessionError(f"Docker returned invalid inspection for Sandbox {name!r}") from exc
        detail = docker_cli.failure_detail(exc.result, "docker failed")
        if "no such" in detail.casefold():
            return None
        raise SessionError(f"cannot inspect Sandbox {name!r}: {detail}") from exc
    config = state.get("Config")
    if not isinstance(config, dict) or not isinstance(config.get("Labels"), dict):
        raise SessionError(f"Docker returned incomplete inspection for Sandbox {name!r}")
    return state
