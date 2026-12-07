"""Host-side Docker probes and inventory for Sandboxes (ADR 0018).

This module shells out to ``docker`` to inspect networks, containers, images,
issued-image keepers, and per-project state volumes, and creates the unproxied
network. The egress proxy and idle reaper are owned by ``harness/host_sidecars``,
which reads the shared object names defined here. All commands go through
:func:`run_docker` so tests can patch a single seam.
"""

from __future__ import annotations

import logging
import re
import subprocess
from functools import partial
from typing import TypeVar

from booley.core import docker_cli
from booley.core.boundary import require_bool_value, require_str_value
from booley.runtime.platform_paths import run_captured_bounded

logger = logging.getLogger(__name__)

# --- Object names / labels (network and proxy names shared with devcontainer.py) ---
EGRESS_NETWORK = "booley-egress-v2"
PROXY_HOST = "booley-proxy"
PROXY_PORT = 8080
PROXY_URL = f"http://{PROXY_HOST}:{PROXY_PORT}"
UNPROXIED_NETWORK = "booley-unproxied-v1"
PROXY_CONTAINER = "booley-proxy"
PROXY_IMAGE = "booley-egress-proxy"
REAPER_CONTAINER = "booley-reaper"
REAPER_IMAGE = "booley-reaper"
# Pre-upgrade refresh and rebuild parked replaced Sandboxes as ``<name>`` + this suffix; kept for sidecar diagnostics.
REFRESH_BACKUP_SUFFIX = "-pre-refresh"

DOCKER_SOCK = "/var/run/docker.sock"

_DOCKER_TIMEOUT = 30

# ``--internal`` removes external routing but, by itself, Docker still assigns
# the host a bridge-gateway address reachable from attached containers.  The
# isolated gateway mode removes that host-side address as well.
GATEWAY_MODE_OPTION = "com.docker.network.bridge.gateway_mode_ipv4"
GATEWAY_MODE_ISOLATED = "isolated"

# Docker's own wording for an absent image, the only failure read as absence.
_NO_SUCH = re.compile(r"\bno such (?:image|object)\b", re.IGNORECASE)
_STRICT_CONTEXT = "cannot observe issued Sandbox Image keepers"
_STRICT_FALLBACK = "Docker command failed"
_T = TypeVar("_T")


# ---------------------------------------------------------------------------
# Low-level docker seam
# ---------------------------------------------------------------------------


def run_docker(
    args: list[str], *, timeout: int = _DOCKER_TIMEOUT, executable: str = "docker"
) -> subprocess.CompletedProcess[str]:
    """Run ``docker <args>`` capturing text output. Never raises on non-zero exit.

    Honors *timeout* even when a descendant of the Docker CLI keeps the output
    pipe open: the CLI runs in its own process group, which is killed as a
    whole on timeout (``subprocess.TimeoutExpired``). Because of the new
    session the CLI has no controlling terminal. Raises ``FileNotFoundError``
    when *executable* is absent.

    Tests patch this single function to simulate the Docker CLI.
    """
    return run_captured_bounded([executable, *args], timeout=timeout)


def relay_docker(args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    """Bounded ``docker <args>`` as a :data:`booley.core.docker_cli.Runner`.

    ``booley.eda`` cannot import this package, so runtime composers inject this
    function as the relay's runner, and Sandbox admission uses it by default. It shares
    :func:`run_docker`, so a hung Docker CLI is killed as a whole process tree within
    *timeout* plus the bounded margin.
    """
    return run_docker(args, timeout=timeout)


def runner(executable: str) -> docker_cli.Runner:
    """:func:`relay_docker` for a chosen Docker *executable*."""
    return lambda args, timeout: run_docker(args, timeout=timeout, executable=executable)


# ---------------------------------------------------------------------------
# Existence / status probes
# ---------------------------------------------------------------------------


def _exists(kind: str, name: str, *, timeout: int = 15, executable: str = "docker") -> bool:
    try:
        return docker_cli.exists(runner(executable), kind, name, timeout=timeout)
    except (subprocess.SubprocessError, FileNotFoundError):
        return False


def _is_true(kind: str, name: str, template: str) -> bool:
    try:
        return docker_cli.inspect_value(
            relay_docker, kind, name, timeout=15, template=template, require=require_bool_value
        )
    except (docker_cli.InspectError, subprocess.SubprocessError, FileNotFoundError):
        return False


def network_exists(name: str = EGRESS_NETWORK) -> bool:
    return _exists("network", name)


def network_is_internal(name: str = EGRESS_NETWORK) -> bool:
    """True if the named network exists and is ``--internal`` (no external route)."""
    return _is_true("network", name, "{{.Internal}}")


def container_exists(name: str) -> bool:
    return _exists("container", name)


def container_running(name: str) -> bool:
    return _is_true("container", name, "{{.State.Running}}")


def image_exists(name: str, *, executable: str = "docker", timeout: int = 15) -> bool:
    """Observe local image availability without pulling or starting an image."""
    return _exists("image", name, timeout=timeout, executable=executable)


class ImageInspectError(RuntimeError):
    """Docker could not say whether an image exists (as opposed to it being absent)."""


def inspect_image(
    reference: str,
    template: str,
    require: docker_cli.Validator[_T],
    *,
    invalid: str,
    timeout: int,
    executable: str = "docker",
) -> _T | None:
    """Inspect one image; ``None`` when it does not exist.

    Only Docker's own "no such image" answer means absent; a missing or
    non-executable CLI, an unreachable daemon, a timeout, any other non-zero
    exit, and output *require* rejects (named *invalid*) raise
    :class:`ImageInspectError` naming *reference*.
    """
    failed = f"cannot inspect Docker image {reference!r}"
    try:
        return docker_cli.inspect_value(
            runner(executable),
            "image",
            reference,
            timeout=timeout,
            template=template,
            require=require,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ImageInspectError(f"{failed}: {exc}") from exc
    except docker_cli.InspectError as exc:
        result = exc.result
        if result is None:
            raise ImageInspectError(f"{failed}: {invalid}: {exc.__cause__}") from exc
        detail = docker_cli.failure_detail(result, f"Docker exited {result.returncode}")
        if _NO_SUCH.search(detail):
            return None
        raise ImageInspectError(f"{failed}: {detail}") from exc


def image_id(reference: str) -> str | None:
    """Return an image's immutable Docker ID, or ``None`` when the image does not exist.

    The one image-ID lookup for Booley's runtime and harness. Only Docker's own
    "no such image" answer means absent; a missing or non-executable CLI, an
    unreachable daemon, a timeout, any other non-zero exit, and an empty answer
    raise :class:`ImageInspectError` naming *reference* and the cause.
    """
    return inspect_image(
        reference,
        "{{json .Id}}",
        require_str_value,
        invalid="Docker returned no image ID",
        timeout=_DOCKER_TIMEOUT,
    )


# Per-project persistent home-state volumes (see devcontainer.state_volume_name):
# booley-<app>-state-<canonical-project-hash>, and T3 Code's booley-t3-state-<hash>.
_STATE_VOLUME_RE = re.compile(r"^booley-(?:claude|codex|t3)-state-.+")
_ISSUED_IMAGE_RE = re.compile(r"^booley-issued-[0-9a-f]{64}:session$")


def tag_image(source: str, target: str) -> None:
    """Create or move *target* to exact image *source*, raising on failure."""
    try:
        result = run_docker(["image", "tag", source, target], timeout=30)
    except (subprocess.SubprocessError, FileNotFoundError) as exc:
        raise RuntimeError(f"cannot retain issued Sandbox Image: {exc}") from exc
    if result.returncode != 0:
        detail = docker_cli.failure_detail(result, "docker image tag failed")
        raise RuntimeError(f"cannot retain issued Sandbox Image: {detail}")


def remove_image_tag(target: str) -> None:
    """Release one tag without force; Docker may reclaim otherwise unreferenced bytes."""
    try:
        result = run_docker(["image", "rm", "--no-prune", target], timeout=30)
    except (subprocess.SubprocessError, FileNotFoundError) as exc:
        raise RuntimeError(f"cannot remove issued Sandbox Image keeper: {exc}") from exc
    if result.returncode == 0:
        return
    detail = docker_cli.failure_detail(result, "docker image rm failed")
    if _NO_SUCH.search(detail):
        return
    raise RuntimeError(f"cannot remove issued Sandbox Image keeper: {detail}")


def strict_docker(args: list[str], *, context: str = _STRICT_CONTEXT, timeout: int = 30) -> str:
    """Run one Docker command, raising ``RuntimeError`` with *context* on any failure."""
    try:
        result = run_docker(args, timeout=timeout)
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(f"{context}: {exc}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"{context}: {docker_cli.failure_detail(result, _STRICT_FALLBACK)}")
    return result.stdout


def strict_inspect(
    kind: str,
    name: str,
    template: str,
    require: docker_cli.Validator[_T],
    *,
    context: str = _STRICT_CONTEXT,
    timeout: int = 30,
) -> _T:
    """Inspect one value, raising ``RuntimeError`` with *context* on any failure."""
    try:
        return docker_cli.inspect_value(
            relay_docker, kind, name, timeout=timeout, template=template, require=require
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(f"{context}: {exc}") from exc
    except docker_cli.InspectError as exc:
        detail = (
            f"{exc}: {exc.__cause__}"
            if exc.result is None
            else docker_cli.failure_detail(exc.result, _STRICT_FALLBACK)
        )
        raise RuntimeError(f"{context}: {detail}") from exc


def validated_image_id(value: str) -> str:
    """Validate an immutable Docker image ID at the cleanup boundary."""
    if re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None:
        raise RuntimeError("invalid immutable Docker image ID during keeper inspection")
    return value


def issued_image_tags() -> tuple[str, ...]:
    """List exact keeper tags, raising when the daemon observation is incomplete."""
    output = strict_docker(["image", "ls", "--format", "{{.Repository}}:{{.Tag}}"])
    tags = set()
    for line in output.splitlines():
        if not line or line != line.strip() or len(line.split(":")) < 2:
            raise RuntimeError("malformed Docker image listing during keeper inspection")
        if _ISSUED_IMAGE_RE.fullmatch(line):
            tags.add(line)
    return tuple(sorted(tags))


def container_image_ids_strict() -> frozenset[str]:
    """Observe immutable images of ALL containers, including stopped and foreign ones."""
    output = strict_docker(["container", "ls", "--all", "--quiet", "--no-trunc"])
    ids = output.splitlines()
    if any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in ids):
        raise RuntimeError("malformed Docker container listing during keeper inspection")
    images = set()
    for container in ids:
        image = strict_inspect(
            "container", container, "{{json .Image}}", partial(require_str_value, allow_empty=True)
        )
        images.add(validated_image_id(image))
    return frozenset(images)


def state_volumes() -> list[str]:
    """Return names of Sandbox persistent home-state volumes.

    These survive container rebuilds by design (they hold the agent's plans,
    session transcripts, and todos, and T3 Code's threads); the idle reaper
    deliberately leaves them alone. ``booley doctor`` uses this to surface orphans
    from removed projects.
    Empty on any error.
    """
    try:
        result = run_docker(["volume", "ls", "--format", "{{.Name}}"], timeout=15)
    except (subprocess.SubprocessError, FileNotFoundError):
        return []
    if result.returncode != 0:
        return []
    return [
        name
        for line in result.stdout.splitlines()
        if (name := line.strip()) and _STATE_VOLUME_RE.match(name)
    ]


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------


def ensure_unproxied_network() -> bool:
    """Create the routed bridge every unproxied Sandbox joins, if missing.

    Returns True if the network was created, False if it already existed.
    Callers hold the host lifecycle lock, so no create race is handled here.
    Raises :class:`RuntimeError` if creation fails or a network of that name
    is ``--internal`` and so cannot route outside Docker.
    """
    if network_exists(UNPROXIED_NETWORK):
        if not network_is_internal(UNPROXIED_NETWORK):
            return False
        raise RuntimeError(
            f"network {UNPROXIED_NETWORK} cannot route outside Docker; remove it when no "
            f"container uses it (`docker network rm {UNPROXIED_NETWORK}`) and start again"
        )
    result = run_docker(["network", "create", "--driver", "bridge", UNPROXIED_NETWORK])
    if result.returncode != 0:
        raise RuntimeError(
            f"failed to create network {UNPROXIED_NETWORK}: {docker_cli.failure_detail(result)}"
        )
    return True
