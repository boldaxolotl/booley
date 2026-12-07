"""Host-wide admission control for Sandboxes."""

from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from booley.config.host_config import (
    HOST_POLICY_MIGRATION_GUIDANCE,
    HostConfigError,
    SandboxHostPolicy,
    host_config_path,
    load_host_policy,
)
from booley.core import docker_cli
from booley.core.booley_layout import SymlinkedBooleyDirError
from booley.core.boundary import (
    BoundaryError,
    as_str_list,
    require_bool_value,
    require_dict,
    require_list,
    require_str,
)
from booley.core.egress_modes import declared_egress
from booley.core.host_shell import quote_arg
from booley.core.project_identity import matches_project_label
from booley.core.timefmt import format_age, parse_timestamp
from booley.runtime import host_docker
from booley.runtime.platform_paths import host_path_from_docker_mount, same_host_path
from booley.runtime.sandbox_apply import apply_steps, shell_command
from booley.runtime.session import devcontainer as dc

_PROJECT_LISTING_FORMAT = (
    f'{{{{.ID}}}}\t{{{{.Names}}}}\t{{{{.Label "{docker_cli.DEVCONTAINER_FOLDER_LABEL}"}}}}'
    f'\t{{{{.Label "{docker_cli.PROJECT_ID_LABEL}"}}}}\t{{{{.Label "{docker_cli.ROLE_LABEL}"}}}}'
)
# Roles a Project Sandbox (or its licensed relay) can carry. Any other role
# names a Booley host sidecar such as ``reaper`` or ``egress-proxy``.
_SANDBOX_ROLES = frozenset({"interactive", "license-relay"})
logger = logging.getLogger(__name__)


class AdmissionError(RuntimeError):
    """Sandbox capacity cannot be determined or no slot is available."""


def image_is_managed(project_root: Path) -> bool:
    """Whether Booley builds the Project's Sandbox Image (the rule refresh uses).

    An invalid ``[sandbox].image`` or a symlinked ``.booley`` entry counts as
    managed: the remedy is advice, and ``booley init`` reports either itself.
    """
    from booley.runtime.images import ImageLifecycleError, is_externally_managed

    try:
        return not is_externally_managed(project_root)
    except (ImageLifecycleError, SymlinkedBooleyDirError):
        return True


@dataclass(frozen=True, slots=True)
class Sandbox:
    """Strictly inspected Booley Sandbox state."""

    container_id: str
    name: str
    project_root: str
    project_id: str | None
    created_at: datetime
    started_at: datetime | None
    running: bool
    # Egress mode declared by the container's BOOLEY_EGRESS environment entry.
    egress: str = "proxy"


#: Seconds an admission Docker command may run before it is killed.
DOCKER_TIMEOUT_S = 30


def admit_start(
    project_root: Path,
    *,
    target_name: str,
    run: docker_cli.Runner = host_docker.relay_docker,
    now: datetime | None = None,
) -> None:
    """Admit a slot-consuming start or raise an actionable refusal."""
    _canonical_root(project_root)
    live = _inventory(run)
    if any(item.name == target_name for item in live):
        return
    policy = _policy()
    if len(live) >= policy.max_sessions:
        raise AdmissionError(_refusal(policy, live, now or datetime.now(UTC)))


def devcontainers_containers(
    project_root: Path, *, run: docker_cli.Runner = host_docker.relay_docker
) -> tuple[str, ...]:
    """Return sorted names of containers Dev Containers created for this Project."""
    root = _canonical_root(project_root)
    command = [
        "ps",
        "-a",
        "--filter",
        f"label={dc.INTERACTIVE_ROLE_LABEL}",
        "--filter",
        f"label={docker_cli.DEVCONTAINER_FOLDER_LABEL}",
        "--format",
        f'{{{{.Names}}}}\t{{{{.Label "{docker_cli.DEVCONTAINER_FOLDER_LABEL}"}}}}',
    ]
    try:
        result = run(command, DOCKER_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AdmissionError(f"cannot list containers that Dev Containers created: {exc}") from exc
    if result.returncode:
        raise AdmissionError(
            "cannot list containers that Dev Containers created: "
            + docker_cli.failure_detail(result)
        )
    names: list[str] = []
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 2 or not fields[0].strip() or not fields[1]:
            raise AdmissionError(
                "cannot list containers that Dev Containers created: "
                "Docker returned an incomplete listing"
            )
        listed_name, raw_root = fields[0].strip(), fields[1]
        try:
            folder = _canonical_text(raw_root)
        except AdmissionError:
            continue
        if same_host_path(folder, root):
            names.append(listed_name)
    return tuple(sorted(names))


def devcontainers_finding(names: tuple[str, ...]) -> tuple[str, str]:
    """Return (message, fix) for containers Dev Containers created for this Project."""
    joined = ", ".join(repr(name) for name in names)
    stop = shell_command(["docker", "stop", *names])
    remove = shell_command(["docker", "rm", *names])
    message = (
        f"Dev Containers created container(s) {joined} for this Project; "
        "Booley does not use them as a Sandbox"
    )
    fix = f"on the host run `{stop}` and `{remove}`, then run `booley session up`"
    return message, fix


def running_project_sandboxes(
    project_root: Path, *, run: docker_cli.Runner = host_docker.relay_docker
) -> tuple[Sandbox, ...]:
    """Read one Project's running inventory.

    Listing hints exclude Dev Containers containers and host sidecars. Every
    possibly relevant object is inspected, so uncertainty never means absence.
    """
    root = _canonical_root(project_root)
    local_name = dc.session_container_name(project_root)
    command = ["ps", "--no-trunc", "--format", _PROJECT_LISTING_FORMAT]
    try:
        result = run(command, DOCKER_TIMEOUT_S)
        if result.returncode:
            raise AdmissionError(
                "cannot enumerate Project Sandboxes safely: " + docker_cli.failure_detail(result)
            )
        items = {}
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) != 5 or not fields[0] or not fields[1]:
                raise AdmissionError("Docker returned an incomplete Project Sandbox listing")
            container_id, name, folder, project_id, role = fields
            if folder:
                continue
            if not (project_id or role or name == local_name):
                continue
            if _host_sidecar_listing(project_id, role, name, local_name):
                continue
            item = _classified_sandbox(container_id, name, role, local_name, run)
            if item is None:
                continue
            if not _valid_identity(item, item.project_root):
                raise AdmissionError(_identity_recovery(item, root))
            local_root = same_host_path(item.project_root, root)
            local_label = matches_project_label(item.project_id, root) or (
                local_root and _valid_identity(item, root)
            )
            if local_root != local_label or (name == local_name and not local_root):
                raise AdmissionError(_identity_recovery(item, root))
            if local_root and item.running:
                _verify_workspace_mount(item, root, run)
                items[item.container_id] = item
        return tuple(items.values())
    except (OSError, subprocess.SubprocessError) as exc:
        raise AdmissionError(f"cannot inspect Project Sandboxes safely: {exc}") from exc


def _classified_sandbox(
    container_id: str, name: str, role: str, local_name: str, run: docker_cli.Runner
) -> Sandbox | None:
    """Inspect one listed row once: ``None`` for a proven relay, else its Sandbox."""
    document = _inspect_document(container_id, name, run)
    if (
        name != local_name
        and role == "license-relay"
        and _relay_without_workspace(document, container_id, name)
    ):
        return None
    return _sandbox(document, container_id, name, exact_id=True)


def running_sandboxes(*, run: docker_cli.Runner = host_docker.relay_docker) -> tuple[Sandbox, ...]:
    """Read the host-wide running Booley Sandbox inventory that admission uses."""
    try:
        return _inventory(run)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AdmissionError(f"cannot inspect Booley Sandboxes safely: {exc}") from exc


def recreate_remedy(item: Sandbox) -> str:
    """Name the host steps that recreate one Sandbox from a freshly issued spec."""
    root = item.project_root
    managed = image_is_managed(Path(root))
    if not Path(root).is_dir():
        return f"stop it: run `booley session down --project {quote_arg(root)}`"
    steps = apply_steps(managed=managed, project=root)
    return f"recreate it: {steps}"


def _relay_without_workspace(document: dict[str, Any], container_id: str, name: str) -> bool:
    """Exclude a relay only after proving it has no interactive workspace bind."""
    try:
        labels = docker_cli.labels(
            require_dict(document.get("Config"), field="Config").get("Labels")
        )
        mounts = require_list(document.get("Mounts"), field="Mounts")
        return (
            require_str(document, "Id") == container_id
            and require_str(document, "Name").removeprefix("/") == name
            and labels.get(docker_cli.ROLE_LABEL) == "license-relay"
            and not any(
                require_dict(mount, field="Mount").get("Destination") == "/work"
                for mount in mounts
            )
        )
    except (BoundaryError, ValueError) as exc:
        raise AdmissionError(f"cannot inspect possible Sandbox {name}") from exc


def _host_sidecar_listing(project_id: str, role: str, name: str, local_name: str) -> bool:
    """Skip a Booley host sidecar that carries no Sandbox identity at all.

    The reaper and egress proxy have no workspace mount, so inspecting them as
    Sandboxes would abort the whole inventory. Rows with an empty or Sandbox
    role, any Project label, or the local Sandbox name stay fail-closed.
    """
    return bool(role) and role not in _SANDBOX_ROLES and not project_id and name != local_name


def _verify_workspace_mount(item: Sandbox, root: str, run: docker_cli.Runner) -> None:
    container_id = item.container_id
    try:
        # The second probe verifies full identity again, rather than trusting a name.
        document = docker_cli.inspect(run, "container", container_id, timeout=DOCKER_TIMEOUT_S)
        if (
            require_str(document, "Id") != container_id
            or require_str(document, "Name").removeprefix("/") != item.name
        ):
            raise AdmissionError("Sandbox identity changed during Project resolution")
        labels = docker_cli.labels(
            require_dict(document.get("Config"), field="Config").get("Labels")
        )
        if (
            not same_host_path(_workspace_mount_root(document, item.name), root)
            or labels.get(docker_cli.ROLE_LABEL) != "interactive"
            or labels.get(docker_cli.PROJECT_ID_LABEL) != item.project_id
            or require_dict(document.get("State"), field="State").get("Running") is not True
        ):
            raise AdmissionError(
                "Sandbox Project root/mount identity is contradictory or unavailable"
            )
    except docker_cli.InspectError as exc:
        if exc.result is not None:
            detail = docker_cli.failure_detail(exc.result)
            raise AdmissionError(f"cannot revalidate Sandbox {container_id}: {detail}") from exc
        raise AdmissionError(f"cannot revalidate Sandbox {container_id} identity") from exc
    except (BoundaryError, ValueError) as exc:
        raise AdmissionError(f"cannot revalidate Sandbox {container_id} identity") from exc


def _policy() -> SandboxHostPolicy:
    try:
        return load_host_policy(on_deprecation=logger.warning)
    except HostConfigError as exc:
        raise AdmissionError(str(exc)) from exc


def _inventory(run: docker_cli.Runner) -> tuple[Sandbox, ...]:
    command = [
        "ps",
        "--filter",
        f"label={dc.INTERACTIVE_ROLE_LABEL}",
        "--format",
        f'{{{{.ID}}}}\t{{{{.Names}}}}\t{{{{.Label "{docker_cli.DEVCONTAINER_FOLDER_LABEL}"}}}}',
    ]
    result = run(command, DOCKER_TIMEOUT_S)
    if result.returncode:
        raise AdmissionError(
            "cannot enumerate Booley Sandboxes safely: " + docker_cli.failure_detail(result)
        )
    items = []
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 3 or not fields[0].strip() or not fields[1].strip():
            raise AdmissionError("Docker returned an incomplete Sandbox listing")
        if fields[2].strip():
            continue
        items.append(_inspect(fields[0].strip(), fields[1].strip(), run))
    return tuple(items)


def _inspect_document(
    container_id: str, listed_name: str, run: docker_cli.Runner
) -> dict[str, Any]:
    """Run the one ``docker container inspect`` for a listed container and parse it."""
    try:
        return docker_cli.inspect(run, "container", container_id, timeout=DOCKER_TIMEOUT_S)
    except docker_cli.InspectError as exc:
        if exc.result is not None:
            detail = docker_cli.failure_detail(exc.result)
            raise AdmissionError(f"cannot inspect Sandbox {listed_name}: {detail}") from exc
        raise AdmissionError(
            f"Docker returned incomplete inspection for Sandbox {listed_name}"
        ) from exc


def _inspect(
    container_id: str, listed_name: str, run: docker_cli.Runner, *, exact_id: bool = False
) -> Sandbox:
    document = _inspect_document(container_id, listed_name, run)
    return _sandbox(document, container_id, listed_name, exact_id=exact_id)


def _sandbox(
    document: dict[str, Any], container_id: str, listed_name: str, *, exact_id: bool = False
) -> Sandbox:
    """Build a strictly identified Sandbox from one inspect document."""
    try:
        config = require_dict(document.get("Config"), field="Config")
        state = require_dict(document.get("State"), field="State")
        labels = docker_cli.labels(config.get("Labels"))
        running = require_bool_value(state.get("Running"), field="State.Running")
        started_at = require_str(state, "StartedAt")
        # A never-started container reports Docker's zero timestamp.
        started = (
            None if not running and _is_docker_zero_time(started_at) else _docker_time(started_at)
        )
        created = _docker_time(require_str(document, "Created"))
        name = require_str(document, "Name").removeprefix("/")
        root = _workspace_mount_root(document, listed_name)
        if exact_id and require_str(document, "Id") != container_id:
            raise AdmissionError(f"Sandbox identity changed while inspecting {listed_name}")
    except (BoundaryError, ValueError) as exc:
        raise AdmissionError(
            f"Docker returned incomplete inspection for Sandbox {listed_name}"
        ) from exc
    if labels.get(docker_cli.ROLE_LABEL) != "interactive":
        raise AdmissionError(f"cannot prove Sandbox ownership for {listed_name}")
    if name != listed_name:
        raise AdmissionError(f"Sandbox identity changed while inspecting {listed_name}")
    return Sandbox(
        container_id,
        name,
        root,
        labels.get(docker_cli.PROJECT_ID_LABEL),
        created,
        started,
        running,
        _container_egress(config.get("Env")),
    )


def _container_egress(raw_env: object) -> str:
    """Return the egress mode a container's ``Config.Env`` declares.

    Docker reports a null ``Env`` for a container without environment entries,
    which declares ``proxy``. A repeated ``BOOLEY_EGRESS`` entry resolves to the
    last one, as Docker's own last-wins environment does. The environment only
    classifies the mode; Sandbox ownership is still proven by the labels.
    """
    prefix = "BOOLEY_EGRESS="
    values = [
        entry.removeprefix(prefix) for entry in as_str_list(raw_env) if entry.startswith(prefix)
    ]
    return declared_egress(values[-1] if values else None)


def _workspace_mount_root(document: dict[str, Any], name: str) -> str:
    mounts = require_list(document.get("Mounts"), field="Mounts")
    roots = []
    for index, raw in enumerate(mounts):
        mount = require_dict(raw, field=f"Mounts[{index}]")
        mount_type = require_str(mount, "Type")
        destination = require_str(mount, "Destination")
        if mount_type == "bind" and destination == "/work":
            host_path = host_path_from_docker_mount(require_str(mount, "Source"))
            if host_path is not None:
                roots.append(_canonical_text(str(host_path)))
    if len(roots) != 1:
        raise AdmissionError(f"cannot identify owning Project for Sandbox {name}")
    return roots[0]


def _is_docker_zero_time(value: str) -> bool:
    return value.startswith("0001-01-01")


def _docker_time(value: str) -> datetime:
    if _is_docker_zero_time(value):
        raise ValueError("Docker zero timestamp")
    parsed = parse_timestamp(value)
    return parsed.astimezone(UTC)


def _valid_identity(item: Sandbox, root: str) -> bool:
    return any(
        matches_project_label(item.project_id, candidate)
        for candidate in (root, item.project_root)
    )


def _identity_recovery(item: Sandbox, root: str) -> str:
    stop = shell_command(["docker", "stop", item.container_id])
    remove = shell_command(["docker", "rm", item.container_id])
    return (
        f"Sandbox {item.name} ({item.container_id}) Project identity disagrees with {root}. "
        f"{'In PowerShell, s' if os.name == 'nt' else 'S'}top it with `{stop}` and "
        f"remove it with `{remove}`. Then run `booley session up`."
    )


def _canonical_root(project_root: Path) -> str:
    try:
        return str(project_root.resolve(strict=False))
    except (OSError, RuntimeError) as exc:
        raise AdmissionError(f"cannot resolve Project path {project_root}: {exc}") from exc


def _canonical_text(value: str) -> str:
    path = host_path_from_docker_mount(value)
    if path is None:
        raise AdmissionError(f"Project path is unavailable: {value!r}")
    if not path.is_absolute() or ".." in path.parts:
        raise AdmissionError(f"Project path is not canonical: {value!r}")
    return _canonical_root(path)


def _refusal(policy: SandboxHostPolicy, live: tuple[Sandbox, ...], now: datetime) -> str:
    lines = [f"Sandbox start refused: host is at sandbox.max_sessions={policy.max_sessions}."]
    for item in sorted(live, key=lambda value: (value.project_root, value.name)):
        started = item.started_at or item.created_at
        lines.append(
            f"- {item.name}: Project {item.project_root} (started {format_age(started, now=now)})"
        )
    roots = sorted({item.project_root for item in live})
    for root in roots:
        argv = ["booley", "session", "down", "--project", root]
        command = shell_command(argv)
        shell = " in PowerShell" if os.name == "nt" else ""
        lines.append(f"Free capacity{shell} with `{command}`.")
    lines.append(f"Or raise [sandbox].max_sessions in {host_config_path()}.")
    lines.append(HOST_POLICY_MIGRATION_GUIDANCE)
    return "\n".join(lines)
