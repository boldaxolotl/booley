"""Headless lifecycle for the Sandbox container (``booley session``).

ADR 0018 enters the Sandbox through VS Code's "Reopen in Container", which
reads the generated ``.devcontainer/devcontainer.json``. That is the only
supported door, and it needs a UI: there is no ``devcontainer`` CLI on a stock
Windows host, and Booley shipped no equivalent. An agent-driven or CI setup had
to hand-translate the spec into a ``docker run`` line — mounts, env, network,
user, and the ``postCreateCommand`` — and keep that translation in sync by eye.

This module is that translation, done once and tested: it reads the spec Booley
already generates and derives the ``docker run`` argv from it, so the two doors
open onto the same container. It is emphatically *not* the ``booley up`` daemon
the lineage rejected (see ``host_docker``): nothing is supervised here.
The container carries the same ``booley.role=interactive`` label as the VS Code
one, so the idle reaper owns its lifecycle either way.

The long-lived Docker objects (egress network, proxy, reaper) remain ``booley
init``'s to create; this module only refuses to start without them.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from booley.config import gateway
from booley.core import docker_cli
from booley.core.boundary import BoundaryError, require_dict, require_str, require_str_value
from booley.core.differences import format_differences
from booley.core.project_identity import project_label_id
from booley.core.sandbox_layout import BOOLEY_DIR_TARGET, DASHBOARD_PORT
from booley.runtime import auth_token, image_identity, incontainer_setup, project_image
from booley.runtime import devcontainer as dc
from booley.runtime import host_docker as idk
from booley.runtime.filesystem_utils import read_file_bytes
from booley.runtime.platform_paths import (
    docker_mount_path,
    host_path_from_docker_mount,
    run_captured_bounded,
    same_host_path,
)
from booley.runtime.project_prepare import find_post_setup_hook
from booley.runtime.sandbox_apply import (
    REBUILD_CONTAINER,
    Attachment,
    apply_steps,
    image_is_managed,
    in_sandbox_steps,
)

if TYPE_CHECKING:
    from booley.eda.provisioning.authority import LicenseProfile
    from booley.runtime.session_admission import Sandbox
    from booley.runtime.session_issuance import Issuance
    from booley.runtime.session_refresh import RefreshImage
    from booley.runtime.t3_relay import RelayObservation, RelayStart

logger = logging.getLogger(__name__)

# The command that keeps the container alive. "Reopen in Container" leaves the
# VS Code server running as PID 1's child; headlessly there is no server, so the
# container needs a process that never exits or `docker run -d` would return an
# immediately-exited container.
KEEPALIVE_CMD = ("sleep", "infinity")

# Shell used to run the devcontainer lifecycle hooks. They are `;`-joined shell
# strings (see devcontainer.build_devcontainer_spec), not argv, so they need one.
_HOOK_SHELL = ("bash", "-lc")

# The in-Sandbox entry of the UI controls, followed by a verb.
_T3_ENTRY = "python -m booley.harness.incontainer_t3 "
_MAIN_CHECKOUT_SETUP = "python -m booley.harness.incontainer_post_setup"

_LOCAL_ENV_RE = re.compile(r"\$\{localEnv:([^}:]+)\}")


class SessionError(RuntimeError):
    """A precondition for running the Sandbox is missing."""


def _requested_issued_license(workspace: Path, issuance: Issuance) -> LicenseProfile | None:
    """Resolve exactly the licence named by a validated Sandbox issuance."""
    from booley.runtime import session_issuance as runtime_spec

    return runtime_spec.requested_license(workspace, expected_name=issuance.license_profile)


def session_container_name(workspace: Path) -> str:
    """Container name for *workspace*'s session (one per canonical Project).

    Distinct from the VS Code container (Dev Containers derives its own name), so
    `booley session up` never adopts or clobbers a container VS Code is driving.

    The identity resolves non-strictly: it equals `dc.canonical_project_id` for an
    existing directory, and for a deleted Project it still names the container
    `session up` created, so `session down` can stop it.
    """
    return f"booley-session-{dc.project_name_id(str(workspace.resolve()))}"


# Label the Dev Containers CLI stamps on the container it creates, naming the
# host folder it was opened from. Our own container never carries it.
_DEVCONTAINER_FOLDER_LABEL = "devcontainer.local_folder"

_T = TypeVar("_T")


def _docker_stdout(argv: list[str]) -> str | None:
    """Stripped stdout of *argv*, or None if docker is missing, the call failed, or it timed out.

    Every probe below is advisory — it decides whether to *warn*, never whether
    to proceed — so a host without Docker, or an object that vanished mid-probe,
    must read as "nothing to say" rather than blow up the caller.
    """
    from booley.runtime import session_admission

    try:
        result = _run(argv, timeout=session_admission._DOCKER_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _probe_container(name: str, read: Callable[..., _T], **options: Any) -> _T | None:
    """Return ``read(<runner>, "container", name, ...)``, or None when Docker cannot answer.

    Same timeout and "nothing to say" rule as :func:`_docker_stdout`.
    """
    from booley.runtime import session_admission

    try:
        return read(
            _docker_runner,
            "container",
            name,
            timeout=session_admission._DOCKER_TIMEOUT_S,
            **options,
        )
    except (docker_cli.InspectError, OSError, subprocess.SubprocessError):
        return None


def _container_image_id(name: str) -> str | None:
    return _probe_container(
        name, docker_cli.inspect_value, template="{{json .Image}}", require=require_str_value
    )


def _running_sandbox_containers() -> list[str]:
    """Names of every running container carrying the Sandbox role label.

    Covers both doors onto the Sandbox: the container VS Code's Dev
    Containers CLI creates and the headless one `booley session up` runs.
    """
    names = _docker_stdout(
        [
            "docker",
            "ps",
            "--filter",
            f"label={dc.INTERACTIVE_ROLE_LABEL}",
            "--format",
            "{{.Names}}",
        ]
    )
    if names is None:
        return []
    return [name for line in names.splitlines() if (name := line.strip())]


def _vscode_local_folder(name: str) -> str | None:
    """Host folder the Dev Containers CLI opened *name* from, if it stamped one."""
    return _probe_container(name, docker_cli.inspect_label, label=_DEVCONTAINER_FOLDER_LABEL)


def _serves_workspace(name: str, workspace: Path) -> bool:
    """True if container *name* is the Sandbox for *workspace*.

    Two shapes to recognise: our own Sandbox is named after the
    workspace, while VS Code's carries the host folder in a label, compared by
    ``same_host_path`` (case folds only on Windows).
    """
    if name == session_container_name(workspace):
        return True
    folder = _vscode_local_folder(name)
    return bool(folder) and same_host_path(folder, workspace)


def vscode_session_container(workspace: Path) -> str | None:
    """Name of the running VS Code-created devcontainer for *workspace*, if any.

    Recognised by the ``devcontainer.local_folder`` label the Dev Containers CLI
    stamps — our own headless `session up` container never carries it, so this
    distinguishes the two container origins. The label does not prove that a
    renderer or extension host is still attached; callers such as Doctor's
    bundled-extension check must probe their live service after finding the container.
    """
    selected = resolve_running_sandbox(workspace)
    return selected.name if selected is not None and selected.vscode else None


def sessions_on_stale_image(workspace: Path, image: str) -> list[str]:
    """Running Sandbox containers for *workspace* not on *image*'s current ID.

    A rebuild moves the tag; it does not touch a container already created from
    the old image, which keeps serving the layers it was born with. The tag being
    unchanged is precisely what makes this invisible — so compare resolved image
    *IDs*, never names. Callers use this to tell the user their fresh build is not
    what the live session is running.

    Empty on any doubt: this only ever gates a warning, and a false alarm is worse
    than a missed one. A missing image is silent; a Docker failure while resolving
    *image* logs a warning naming it, so a blind probe is not mistaken for "none".
    """
    try:
        image_id = idk.image_id(image)
    except idk.ImageInspectError as exc:
        logger.warning("cannot check running Sandboxes against image %r: %s", image, exc)
        return []
    if not image_id:
        return []
    stale = []
    for name in _running_sandbox_containers():
        if not _serves_workspace(name, workspace):
            continue
        container_image = _container_image_id(name)
        if container_image and container_image != image_id:
            stale.append(name)
    return stale


# ---------------------------------------------------------------------------
# Spec -> docker run argv
# ---------------------------------------------------------------------------


def _local_env(name: str) -> str:
    """Resolve one ``${localEnv:NAME}``; a stored credential backs its own var.

    Works for either agent app: the var name identifies the app (Claude's
    CLAUDE_CODE_OAUTH_TOKEN, Codex's OPENAI_API_KEY).
    """
    value = os.environ.get(name, "")
    if not value:
        credential = auth_token.credential_for_env_var(name)
        if credential is not None:
            value = auth_token.resolve_token(credential.app) or ""
    return value


def substitute(value: str, workspace: Path) -> str:
    """Resolve the devcontainer variables Booley's own spec uses.

    The Dev Containers CLI resolves these at container-create time; headlessly we
    do it ourselves. Only the three forms :mod:`devcontainer` emits are handled —
    an unknown ``${...}`` is left alone rather than silently blanked, so a spec
    using a variable this function does not model fails loudly at ``docker run``
    instead of quietly mounting the wrong path.

    ``${localEnv:VAR}`` resolves to the empty string when unset, matching the Dev
    Containers CLI (that is how an absent ``CLAUDE_CODE_OAUTH_TOKEN`` is meant to
    fall through to the mounted subscription credentials). The one exception is
    that token itself: when it is not exported, a credential stored by
    ``booley auth`` resolves instead. Booley's own paths therefore work with no
    export at all — unlike VS Code, which only ever reads its own process env.
    """
    # Basename first: it is a prefix-extension of localWorkspaceFolder, so the
    # shorter key would otherwise consume the front of the longer one.
    value = value.replace("${localWorkspaceFolderBasename}", workspace.name)
    value = value.replace("${localWorkspaceFolder}", docker_mount_path(workspace))
    return _LOCAL_ENV_RE.sub(lambda m: _local_env(m.group(1)), value)


class DockerRunArgv(list[str]):
    """Docker arguments plus an explicit secret-bearing child environment."""

    def __init__(self, arguments: list[str], environment: dict[str, str]) -> None:
        super().__init__(arguments)
        self.environment = environment


def _spec_record(spec: dict) -> dict[str, str]:
    """The spec's Agent CLI record, or a ``SessionError`` when it is malformed."""
    try:
        return dc.spec_cli_policies(spec)
    except ValueError as exc:
        raise SessionError(
            f"Sandbox Agent CLI record is malformed ({exc}); refresh the Sandbox"
        ) from exc


def _allowed_credential_keys(spec: dict) -> frozenset[str]:
    """Credential env keys the spec may forward: those of every CLI in its record."""
    # Issuance (``_validate_credential_policy``) requires the record to list the CLI app,
    # so an app absent from it earns no key.
    return frozenset().union(
        *(auth_token.allowed_credential_keys(c, p) for c, p in _spec_record(spec).items())
    )


def _forwarded_gateway_keys(spec: dict) -> tuple[str, ...]:
    """Gateway variables the spec forwards from the host: empty unless Codex is on the gateway.

    A hand-written spec (no ``BOOLEY_AGENT_CLIS`` record, or no ``codex=gateway`` in it)
    keeps its literal environment.
    """
    recorded = dc.AGENT_CLIS_ENV in (spec.get("remoteEnv") or {})
    if not recorded or _spec_record(spec).get("codex") != gateway.GATEWAY_AUTH:
        return ()
    named = {*(spec.get("containerEnv") or {}), *(spec.get("remoteEnv") or {})}
    return tuple(key for key in gateway.GATEWAY_FORWARDED_ENV if key in named)


def _require_forwarded_gateway(spec: dict) -> None:
    """Refuse a ``codex=gateway`` spec whose gateway settings this process cannot supply.

    The host's gateway variables are resolved from *this* process's environment, which
    is VS Code's own for ``initializeCommand``. An empty forwarded variable (including a
    token source other than the one issued) or an invalid gateway configuration would
    start a Sandbox whose registrar and MCP server lack the gateway, so name it instead.
    """
    keys = _forwarded_gateway_keys(spec)
    for key in keys:
        if not os.environ.get(key, "").strip():
            raise SessionError(
                f"the Sandbox routes Codex through the gateway but {key} is not set in this "
                "environment; export it (VS Code: reopen it from a shell that exports it)"
            )
    if keys:
        try:
            gateway.gateway_forwarded_keys(os.environ)
        except gateway.GatewayConfigError as exc:
            raise SessionError(str(exc)) from exc


def _append_environment(
    argv: DockerRunArgv, spec: dict, workspace: Path, forwarded: frozenset[str]
) -> None:
    """Add ``-e`` for ``containerEnv`` and ``remoteEnv``; secrets ride the child env only.

    A credential or forwarded-gateway key must be its own ``${localEnv:KEY}`` reference:
    the resolved value goes into ``argv.environment`` and the argv carries a bare ``-e KEY``.
    """
    credential_keys = auth_token.CREDENTIAL_ENV_KEYS | forwarded
    allowed = _allowed_credential_keys(spec) | forwarded
    remote = spec.get("remoteEnv") or {}
    for section in (spec.get("containerEnv") or {}, remote):
        for key, value in section.items():
            resolved = substitute(str(value), workspace)
            if key in credential_keys:
                if key not in allowed or str(value) != f"${{localEnv:{key}}}":
                    raise SessionError("credential environment violates Sandbox policy")
                argv.environment[key] = resolved
                argv += ["-e", key]
            else:
                argv += ["-e", f"{key}={resolved}"]


def docker_run_argv(spec: dict, workspace: Path, name: str) -> DockerRunArgv:
    """Derive the ``docker run`` argv for *spec*.

    Mirrors how the Dev Containers CLI consumes the spec:
    ``workspaceMount`` + ``mounts`` -> ``--mount`` (used over ``-v`` because a
    Windows source path contains a colon, which ``-v`` would mis-split),
    ``remoteEnv`` -> ``-e``, ``remoteUser`` -> ``--user``, ``workspaceFolder`` ->
    ``--workdir``, and ``runArgs`` verbatim (that is where the network, label,
    and hardening flags live). ``customizations``/``shutdownAction`` are VS Code
    concerns with no ``docker run`` analog and are ignored.
    """
    image = spec.get("image")
    if not image:
        raise SessionError("devcontainer.json has no 'image' key")

    argv = DockerRunArgv(["docker", "run", "-d", "--name", name], dict(os.environ))
    remote = spec.get("remoteEnv") or {}
    policy = remote.get("BOOLEY_PRIMARY_AUTH")
    _require_forwarded_gateway(spec)

    for mount in [spec.get("workspaceMount"), *(spec.get("mounts") or [])]:
        if mount:
            argv += ["--mount", substitute(str(mount), workspace)]

    _append_environment(argv, spec, workspace, frozenset(_forwarded_gateway_keys(spec)))
    if policy == "api_key":
        key = auth_token.API_KEY_ENV.get(remote.get("BOOLEY_AGENT_APP", ""))
        if key and (
            (key not in remote and key not in (spec.get("containerEnv") or {}))
            or not argv.environment.get(key)
        ):
            raise SessionError(
                "API-key policy requires the launching process credential; refresh the Sandbox"
            )

    if spec.get("remoteUser"):
        argv += ["--user", str(spec["remoteUser"])]
    if spec.get("workspaceFolder"):
        argv += ["--workdir", str(spec["workspaceFolder"])]

    argv += [substitute(str(a), workspace) for a in (spec.get("runArgs") or [])]
    argv += [str(image), *KEEPALIVE_CMD]
    return argv


def hook_argv(name: str, hook: str, env: Mapping[str, str] | None = None) -> list[str]:
    """``docker exec`` argv running a devcontainer lifecycle *hook* in *name*.

    ``docker exec`` inherits the container's configured user and env, so the hook
    sees exactly what ``docker run --user/-e`` established — the same environment
    the Dev Containers CLI gives it, plus *env* for this run.
    """
    pairs = [f"{key}={value}" for key, value in (env or {}).items()]
    return [
        "docker",
        "exec",
        *(arg for pair in pairs for arg in ("-e", pair)),
        name,
        *_HOOK_SHELL,
        hook,
    ]


def exec_argv(
    name: str,
    command: list[str],
    *,
    tty: bool = True,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> list[str]:
    """Build a ``docker exec`` argv for an already-issued Sandbox."""
    argv = ["docker", "exec"]
    if tty:
        argv.append("-t")
    else:
        argv += ["-e", "TERM=dumb"]
    for key, value in (env or {}).items():
        argv += ["-e", f"{key}={value}"]
    if cwd is not None:
        argv += ["--workdir", cwd]
    return [*argv, "-i", name, *command]


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


def _preflight(spec: dict, *, license_required: bool = False) -> None:
    """Refuse to start when Booley's Docker objects are absent.

    The spec was already validated against host ``[sandbox] egress``, so its
    ``--network`` flags name the mode's network: the egress network must exist,
    and the routed unproxied network is created on demand.
    """
    networks = _flag_values(spec.get("runArgs"), "--network")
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


def _load_spec(workspace: Path) -> dict:
    import json

    path = dc.devcontainer_path(workspace)
    try:
        return json.loads(read_file_bytes(path).decode("utf-8"))
    except FileNotFoundError:
        raise SessionError(
            f"no {path} — run `booley init` in this folder to generate it"
        ) from None
    except (OSError, json.JSONDecodeError) as exc:
        raise SessionError(f"could not read {path}: {exc}") from exc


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
            sandbox_remedy(workspace),
        )


def _warn_on_unforwarded_credentials(spec: dict) -> None:
    """Warn for each exported credential the spec's Agent CLIs allow but do not forward.

    The forwarded credentials are fixed when the spec is issued, so a key exported only
    later does not reach this Sandbox.
    """
    issued = {*(spec.get("containerEnv") or {}), *(spec.get("remoteEnv") or {})}
    for key in sorted(_allowed_credential_keys(spec) - issued):
        if os.environ.get(key, "").strip():
            logger.warning(
                "%s is exported but this Sandbox was issued without it, so the Sandbox "
                "cannot use it; to include it, re-run `booley init` with %s exported, "
                "then rebuild the Sandbox",
                key,
                key,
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
            sandbox_remedy(workspace),
        )


def stale_image_advice(workspace: Path, name: str) -> str:
    """Steps that restart live container *name* on the image just built.

    ``sessions_on_stale_image`` returns only the canonical headless name or a VS
    Code container; the spec already names the rebuilt tag, so Rebuild Container
    picks it up.
    """
    if name == session_container_name(workspace):
        return apply_steps(Attachment.HEADLESS, managed=image_is_managed(workspace))
    return REBUILD_CONTAINER


def _warn_on_stale_session_containers(spec: dict, workspace: Path) -> None:
    """Warn when a live Sandbox was created from a superseded image.

    A rebuild moves the tag but never touches running containers, so a fresh
    build is silently not what the open session executes. Uses
    :func:`sessions_on_stale_image`, which compares resolved image IDs.
    """
    image = spec.get("image")
    if not isinstance(image, str) or not image:
        return
    for name in sessions_on_stale_image(workspace, image):
        logger.warning(
            "container '%s' is running an image superseded by a rebuild of "
            "'%s'; to pick up the new image, %s.",
            name,
            image,
            stale_image_advice(workspace, name),
        )


def _run(
    argv: list[str], *, capture: bool = True, timeout: int | None = None
) -> subprocess.CompletedProcess:
    """Run *argv*, by default capturing its text output.

    A captured call with a *timeout* is bounded: on timeout the whole process
    tree is killed and ``subprocess.TimeoutExpired`` is raised within a bounded
    margin even if a descendant still holds the output pipes. A call without a
    *timeout* waits for the command; an uncaptured call with a *timeout* uses
    ``subprocess.run``'s timeout, which kills only the direct child.
    """
    logger.debug("running: %s", " ".join(argv))
    env = argv.environment if isinstance(argv, DockerRunArgv) else None
    if capture and timeout is not None:
        # subprocess.run kills only the direct child on timeout and, on Windows,
        # then waits on the output pipes with no limit.
        return run_captured_bounded(argv, timeout=timeout, env=env)
    return subprocess.run(
        argv,
        env=env,
        capture_output=capture,
        timeout=timeout,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _docker_runner(args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    """The core Docker ``Runner`` over :func:`_run`, so admission calls reach its debug log."""
    return _run(["docker", *args], timeout=timeout)


def _unbounded_docker_runner(args: list[str], _timeout: int) -> subprocess.CompletedProcess[str]:
    """A ``Runner`` that ignores the bound: refresh inspection has always waited for Docker."""
    return _run(["docker", *args])


@dataclass(frozen=True)
class ParkedSession:
    """One retained Sandbox that can be restored or discarded."""

    name: str
    backup: str
    was_running: bool


def _strict_refresh_container(name: str) -> dict[str, Any] | None:
    """Inspect one refresh-owned container without collapsing Docker errors."""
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
    return state


def _refresh_container_labels(state: dict[str, Any]) -> dict[str, str]:
    try:
        return docker_cli.labels(state["Config"]["Labels"], allow_empty=True)
    except BoundaryError as exc:
        raise SessionError("Sandbox inspection contains invalid labels") from exc


def _is_project_sandbox(labels: dict[str, str], project_id: str) -> bool:
    """True when the labels name this Project's Sandbox, whichever app owns it."""
    return (
        labels.get(docker_cli.ROLE_LABEL) == "interactive"
        and labels.get(docker_cli.PROJECT_ID_LABEL) == project_id
    )


def _assert_refresh_container_owned(name: str, state: dict[str, Any], project_id: str) -> None:
    if not _is_project_sandbox(_refresh_container_labels(state), project_id):
        raise SessionError(
            f"container {name!r} is not the issued Sandbox for this Project; it was not modified"
        )


def _refresh_candidate_matches(state: dict[str, Any], issuance: Issuance) -> bool:
    from booley.runtime import session_issuance as runtime_spec

    labels = _refresh_container_labels(state)
    return state.get("Image") == issuance.image_id and runtime_spec.labels_cover(issuance, labels)


def _refresh_project_id(issuance: Issuance) -> str:
    from booley.runtime import session_issuance as runtime_spec

    values = dict(label.split("=", 1) for label in runtime_spec.labels(issuance))
    return values[docker_cli.PROJECT_ID_LABEL]


def _park_session_container(parked: ParkedSession) -> None:
    """Stop and rename one Session using its deterministic recovery name."""
    if parked.was_running:
        stopped = _run(["docker", "stop", parked.name])
        if stopped.returncode:
            raise SessionError(
                f"could not stop existing Sandbox: {docker_cli.failure_detail(stopped)}"
            )
    renamed = _run(["docker", "rename", parked.name, parked.backup])
    if renamed.returncode:
        restart_detail = ""
        if parked.was_running:
            restarted = _run(["docker", "start", parked.name])
            if restarted.returncode:
                restart_detail = (
                    f"; recovery restart also failed: {docker_cli.failure_detail(restarted)}"
                )
        detail = docker_cli.failure_detail(renamed)
        raise SessionError(f"could not park existing Sandbox: {detail}{restart_detail}")


def _restore_parked_name(parked: ParkedSession) -> None:
    """Restore a retained container's original name and running state."""
    renamed = _run(["docker", "rename", parked.backup, parked.name])
    if renamed.returncode:
        raise SessionError(
            f"could not restore recovery Session name {parked.name!r}: "
            f"{docker_cli.failure_detail(renamed)}"
        )
    if parked.was_running:
        _start_session_container(parked.name)


def _remove_session_candidate(name: str) -> None:
    removed = _run(["docker", "rm", "-f", name])
    if removed.returncode:
        raise SessionError(
            f"could not remove failed Session candidate {name!r}: "
            f"{docker_cli.failure_detail(removed)}"
        )


def _park_session_for_rebuild(
    workspace: Path, request: UpRequest, before_stop: Callable[[Sandbox], None] | None
) -> ParkedSession | None:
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
    if before_stop is not None and (selected := resolve_running_sandbox(workspace)) is not None:
        before_stop(selected)
    parked = ParkedSession(name, backup, idk.container_running(name))
    _park_session_container(parked)
    return parked


def _restore_parked_session(parked: ParkedSession) -> None:
    """Restore the pre-rebuild Session after replacement failed."""
    if idk.container_exists(parked.name):
        _run(["docker", "rm", "-f", parked.name])
    _restore_parked_name(parked)


def _discard_parked_session(parked: ParkedSession) -> None:
    result = _run(["docker", "rm", "-f", parked.backup])
    if result.returncode != 0:
        logger.warning(
            "replacement succeeded but old recovery Session %r could not be removed: %s",
            parked.backup,
            docker_cli.failure_detail(result, "docker rm failed"),
        )


def _remove_failed_candidate(request: UpRequest, *, remove_relay: bool) -> None:
    """Remove an unverified candidate and any topology created only for it."""
    if idk.container_exists(request.name):
        _remove_session_candidate(request.name)
    if remove_relay:
        _remove_license_relay(request.relay)


@dataclass(frozen=True)
class UpRequest:
    spec: dict
    issuance: Any
    profile: Any
    name: str
    labels: tuple[str, ...]
    relay: Any
    ui: bool = True


def _validate_up_request(workspace: Path) -> UpRequest:
    from booley.runtime import session_issuance as runtime_spec

    spec = _load_spec(workspace)
    try:
        issuance = runtime_spec.validate(workspace, spec, dc.devcontainer_path(workspace))
    except runtime_spec.RuntimeSpecError as exc:
        raise SessionError(
            f"refusing Sandbox startup: {exc}; {_spec_refusal_remedy(workspace, exc, vscode=False)}"
        ) from exc
    _warn_on_image_drift(spec, workspace)
    profile = _requested_issued_license(workspace, issuance)
    _preflight(spec, license_required=profile is not None)
    _warn_on_stale_booley_bake(spec, workspace)
    return UpRequest(
        spec,
        issuance,
        profile,
        session_container_name(workspace),
        runtime_spec.labels(issuance),
        _relay_resources(workspace),
    )


def _create_or_resume_session(workspace: Path, request: UpRequest, *, exists: bool) -> bool:
    from booley.runtime import session_admission

    if not exists or not idk.container_running(request.name):
        try:
            session_admission.admit_start(workspace, target_name=request.name, run=_docker_runner)
        except session_admission.AdmissionError as exc:
            raise SessionError(str(exc)) from exc
    relay, relay_created = _prepare_license_relay(
        workspace,
        request.relay,
        request.name,
        request.profile,
        request.labels,
        exists,
        request.issuance.relay_image_id,
    )
    created = not exists
    if created:
        _create_session_container(
            request.spec,
            workspace,
            request.name,
            request.labels,
            request.profile,
            relay,
            relay_created,
            request.issuance.relay_image_id,
        )
    else:
        _start_session_container(request.name)
    env = None if request.ui else {incontainer_setup.NO_UI_ENV: "1"}
    # Both lifecycle commands run the registrar, which launches the Automatic Doctor.
    _run_main_checkout_setup(workspace, request, env, created=created, relay_created=relay_created)
    if created and request.spec.get("postCreateCommand"):
        _run_hook(request.name, str(request.spec["postCreateCommand"]), "postCreateCommand", env)
    if request.spec.get("postStartCommand"):
        _run_hook(request.name, str(request.spec["postStartCommand"]), "postStartCommand", env)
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
        result = _run(hook_argv(request.name, _MAIN_CHECKOUT_SETUP, env), capture=False)
    except BaseException:
        # The next `session up` reuses a running Sandbox without its lifecycle commands.
        if created:
            _remove_failed_candidate(request, remove_relay=relay_created)
        raise
    if result.returncode != 0:  # the step itself broke; a failed hook warns and exits 0
        logger.warning("post-setup hook in the main checkout failed (exit %d)", result.returncode)


def _require_resumable(workspace: Path, request: UpRequest) -> None:
    """Refuse to resume an existing Sandbox that does not match the current issuance."""
    # The match skips a gateway variable this shell lacks, so name it first.
    _require_forwarded_gateway(request.spec)
    if not container_matches_issuance(
        request.name, request.issuance, spec=request.spec, workspace=workspace
    ):
        raise SessionError(
            f"existing Sandbox {request.name!r} does not match the current host "
            f"issuance; {sandbox_remedy(workspace)}"
        )


def _run_up_transaction(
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
            if not container_matches_issuance(
                request.name, request.issuance, spec=request.spec, workspace=workspace
            ):
                raise SessionError(
                    "refreshed Sandbox labels or network topology do not match "
                    "the replacement issuance"
                )
            verify_refreshed_session(
                workspace,
                expected_image_id,
                expected_wheel_source_fingerprint=expected_wheel_source_fingerprint,
                expected_wheel_sha256=expected_wheel_sha256,
            )
    except BaseException:
        if parked is not None:
            _restore_parked_session(parked)
        elif not exists and candidate_ready:
            _remove_failed_candidate(request, remove_relay=relay_created)
        raise
    if parked is not None:
        _discard_parked_session(parked)


@dataclass(frozen=True, slots=True)
class EnsureResult:
    """Selected Sandbox and whether this invocation ran its startup hooks."""

    name: str
    vscode: bool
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
    from booley.runtime import t3_relay
    from booley.runtime.lifecycle_lock import host_lifecycle_lock

    with host_lifecycle_lock("session up"):
        _recover_before_lifecycle("booley session up")
        result = _ensure_unlocked(workspace, rebuild=rebuild, ui=ui, before_stop=before_stop)
        if result.started and not ui:
            # Its record would otherwise tell Doctor that a UI should be running.
            t3_relay.stop(workspace)
            # `stop` keeps a record whose process it cannot observe: fail, as that raises.
            t3_relay.observe(workspace, result.name)
        # A VS Code-owned Sandbox is not stopped by `session down`, so it gets no relay.
        if result.vscode or not ui:
            return result
        if not result.started:  # a Sandbox left running by `up --no-ui` has no UI yet
            _run_hook(result.name, _T3_ENTRY + "start", "T3 Code start")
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
    request = replace(_validate_up_request(workspace), ui=ui)
    _warn_on_unforwarded_credentials(request.spec)
    selected = resolve_running_sandbox(workspace)
    if rebuild:
        _refuse_editor(selected, "rebuild from the CLI")
    if rebuild and selected is not None and selected.name != request.name:
        raise SessionError(
            f"headless Sandbox {selected.name!r} has an unexpected name; "
            "stop it before rebuilding the canonical Sandbox"
        )
    if selected is not None and not rebuild:
        _validate_selected_runtime(workspace, request, selected)
        if expected_image_id is not None:
            verify_refreshed_session(
                workspace,
                expected_image_id,
                expected_wheel_source_fingerprint=expected_wheel_source_fingerprint,
                expected_wheel_sha256=expected_wheel_sha256,
            )
        return EnsureResult(selected.name, selected.vscode, False)
    if resolve_running_sandbox(workspace) != selected:
        raise SessionError("Sandbox identity changed before startup; retry")
    stale_vscode = _stopped_vscode_reconcile_candidates(
        workspace, request.issuance, remove_unavailable_current=False
    )
    _run_up_transaction(
        workspace,
        request,
        rebuild=rebuild,
        expected_image_id=expected_image_id,
        expected_wheel_source_fingerprint=expected_wheel_source_fingerprint,
        expected_wheel_sha256=expected_wheel_sha256,
        before_stop=before_stop,
    )
    for name in stale_vscode:
        _remove_stopped_session_container(name)
    # Last, so it judges the container that actually ended up running (a
    # just-created one trivially matches its image and stays silent).
    _warn_on_stale_session_containers(request.spec, workspace)
    return EnsureResult(request.name, False, True)


def verified_headless_container(workspace: Path, image: RefreshImage) -> str | None:
    """Return the running canonical Sandbox's ID when it already matches *image*; else None.

    Read-only. It compares the container with the issued spec. A credential or gateway
    variable the calling shell does not export is skipped (the container holds its own);
    an exported one must match, as for ``session up``. A licensed Sandbox also needs its
    relay running as issued.
    """
    from booley.runtime import session_issuance as runtime_spec

    try:
        spec = _load_spec(workspace)
        issuance = runtime_spec.validate(workspace, spec, dc.devcontainer_path(workspace))
        profile = _requested_issued_license(workspace, issuance)
    except runtime_spec.RuntimeSpecError:
        return None
    selected = resolve_running_sandbox(workspace)
    if selected is None or selected.vscode or selected.name != session_container_name(workspace):
        return None
    if not container_matches_issuance(
        selected.container_id,
        issuance,
        spec=spec,
        workspace=workspace,
        expected_id=selected.container_id,
    ):
        return None
    try:
        if profile is not None:
            _validate_license_relay(
                _relay_resources(workspace),
                selected.name,
                profile,
                runtime_spec.labels(issuance),
                issuance.relay_image_id or "",
            )
        verify_refreshed_session(
            workspace,
            image.selected_id,
            expected_wheel_source_fingerprint=image.wheel_source_fingerprint,
            expected_wheel_sha256=image.wheel_sha256,
        )
    except SessionError:
        return None
    return selected.container_id


def require_only_canonical_sandbox(workspace: Path) -> Sandbox | None:
    """Refuse while a running Sandbox other than the canonical headless one serves the Project.

    Refresh replaces the shared per-Project relay, which that other Sandbox would lose.
    Return the running canonical Sandbox, or ``None`` when none runs.
    """
    selected = resolve_running_sandbox(workspace)
    if selected is not None and (
        selected.vscode or selected.name != session_container_name(workspace)
    ):
        raise SessionError(
            f"Sandbox {selected.name!r} is running and is not this Project's canonical "
            "headless Sandbox; stop it before refreshing"
        )
    return selected


def check_refresh_start(workspace: Path) -> UpRequest:
    """Prove the reissued spec can start a Sandbox here, before the old one is removed."""
    request = _validate_up_request(workspace)
    # Built and discarded: it checks the gateway export and credential policy with no Docker call.
    docker_run_argv(request.spec, workspace, request.name)
    return request


def remove_refresh_predecessor(workspace: Path) -> str | None:
    """Stop and remove this Project's headless Sandbox; return its container ID, or None."""
    name = session_container_name(workspace)
    state = _strict_refresh_container(name)
    if state is None:
        return None
    labels = _refresh_container_labels(state)
    if (
        not _is_project_sandbox(labels, project_label_id(str(workspace.resolve())))
        or _DEVCONTAINER_FOLDER_LABEL in labels
    ):
        raise SessionError(
            f"container {name!r} is not this Project's headless Sandbox; it was not "
            "modified; inspect it, then remove or rename it"
        )
    container_id = state.get("Id")
    if not isinstance(container_id, str) or not container_id:
        raise SessionError(f"Sandbox {name!r} has no immutable container identity")
    for argv in (["docker", "stop", container_id], ["docker", "rm", "-f", container_id]):
        result = _run(argv)
        if result.returncode:
            detail = docker_cli.failure_detail(result, f"docker {argv[1]} failed")
            raise SessionError(f"cannot remove headless Sandbox {name!r}: {detail}")
    return container_id


def remove_refresh_relay(workspace: Path) -> None:
    """Remove the Project's license relay objects when any exist."""
    relay = _relay_resources(workspace)
    if _relay_objects_exist(relay):
        _remove_license_relay(relay)


def start_refreshed_sandbox(workspace: Path, request: UpRequest, image: RefreshImage) -> str:
    """Start and verify the replacement Sandbox; return its immutable container ID.

    Unlike ``session up`` this skips the stopped-VS-Code container cleanup, so a refresh
    removes only the proven headless Sandbox.
    """
    running = resolve_running_sandbox(workspace)
    if running is not None:
        raise SessionError(f"Sandbox {running.name!r} started before the replacement")
    _run_up_transaction(
        workspace,
        request,
        rebuild=False,
        expected_image_id=image.selected_id,
        expected_wheel_source_fingerprint=image.wheel_source_fingerprint,
        expected_wheel_sha256=image.wheel_sha256,
    )
    _warn_on_stale_session_containers(request.spec, workspace)
    return refresh_container_id(workspace)


def _recover_before_lifecycle(retry_command: str | None) -> None:
    invalidated = _recover_invalidations_locked()
    if invalidated:
        retry = f"run `{retry_command}` again" if retry_command else "retry the command"
        raise SessionError(f"recovered interrupted Sandbox host state; {retry}")


def _recover_invalidations_locked() -> tuple[str, ...]:
    from booley.runtime import issuance_invalidation

    try:
        return issuance_invalidation.recover_all_locked()
    except issuance_invalidation.InvalidationError as exc:
        raise SessionError(str(exc)) from exc


def _has_pending_invalidation(workspace: Path) -> bool:
    from booley.runtime import issuance_invalidation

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


class SandboxEntrySkippedError(SessionError):
    """A diagnostic check skips the Sandbox; the Sandbox itself is not at fault."""


class RecoveryPendingError(SandboxEntrySkippedError):
    """Sandbox recovery is pending; only a lifecycle command completes it."""

    def __init__(self) -> None:
        super().__init__("Sandbox recovery is pending on this host")


def recovery_pending() -> bool:
    """Report, without changing host state, whether any Project has a pending invalidation."""
    from booley.runtime import issuance_invalidation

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
        return _up_unlocked(workspace)


def validate(workspace: Path) -> str:
    """Validate the host-issued spec used by VS Code and the headless CLI."""
    from booley.runtime import session_issuance as runtime_spec

    if _has_pending_invalidation(workspace):
        raise SessionError("Sandbox recovery is pending; run a lifecycle command")

    spec = _load_spec(workspace)
    try:
        issuance = runtime_spec.validate(workspace, spec, dc.devcontainer_path(workspace))
    except runtime_spec.RuntimeSpecError as exc:
        raise SessionError(f"{exc}; {_spec_refusal_remedy(workspace, exc, vscode=False)}") from exc
    selected = resolve_running_sandbox(workspace)
    if selected is not None and not container_matches_issuance(
        selected.container_id,
        issuance,
        spec=spec,
        workspace=workspace,
        expected_id=selected.container_id,
    ):
        raise SessionError("running Sandbox does not match the current host issuance")
    return issuance.spec_sha256


def _prepare_unlocked(workspace: Path) -> str:
    """Validate the issued spec and prepare licensed topology for VS Code.

    Dev Containers runs this fixed host command before container creation.  The
    private network named in the sealed spec must therefore already exist, and
    the relay must be healthy before Docker consumes the spec.
    """
    from booley.eda.provisioning.licensing.flexnet_docker import RelayDockerError, validate_relay
    from booley.runtime import session_issuance as runtime_spec

    selected = resolve_running_sandbox(workspace)
    if selected is not None and not selected.vscode:
        raise SessionError(
            "headless Sandbox is running; run `booley session down` before opening VS Code"
        )
    spec = _load_spec(workspace)
    issuance = _refuse_then_validate(workspace, spec)
    # VS Code's own environment resolves the gateway refs: refuse before any start claim.
    _require_forwarded_gateway(spec)
    _reconcile_stopped_vscode_containers(
        workspace, issuance, selected_editor_id=selected.container_id if selected else None
    )
    from booley.runtime import session_admission

    try:
        claim_created = selected is None and session_admission.claim_vscode_start(
            workspace, run=_docker_runner
        )
    except session_admission.AdmissionError as exc:
        raise SessionError(str(exc)) from exc
    try:
        profile = _requested_issued_license(workspace, issuance)
        _preflight(spec, license_required=profile is not None)
        if profile is None:
            return issuance.spec_sha256
        relay = _relay_resources(workspace)
        issuance_labels = runtime_spec.labels(issuance)
        if _relay_objects_exist(relay):
            validate_relay(
                relay,
                None,
                _relay_profile(profile),
                issuance_labels=issuance_labels,
                image=issuance.relay_image_id or "",
                runner=idk.relay_docker,
            )
        else:
            _provision_license_relay(workspace, profile, issuance_labels, issuance.relay_image_id)
        return issuance.spec_sha256
    except RelayDockerError as exc:
        if claim_created:
            session_admission.clear_vscode_claim(workspace)
        raise SessionError(f"licensed Sandbox topology is invalid: {exc}") from exc
    except BaseException:
        if claim_created:
            session_admission.clear_vscode_claim(workspace)
        raise


def prepare(workspace: Path) -> str:
    """Prepare VS Code topology while excluding other host mutations."""
    from booley.runtime.lifecycle_lock import host_lifecycle_lock

    with host_lifecycle_lock("session prepare"):
        _recover_before_lifecycle("booley session prepare")
        return _prepare_unlocked(workspace)


def _refuse_then_validate(workspace: Path, spec: dict[str, Any]) -> Issuance:
    """Refuse outdated running VS Code containers, then fully validate the issuance.

    The refusal runs first so that a stale stamp (the usual state of a pre-0.3.0
    Project) still gets the container repair in one message.
    """
    from booley.runtime import session_issuance as runtime_spec

    try:
        _refuse_outdated_vscode_containers(workspace, spec)
        return runtime_spec.validate(workspace, spec, dc.devcontainer_path(workspace))
    except runtime_spec.RuntimeSpecError as exc:
        remedy = _spec_refusal_remedy(workspace, exc, vscode=True)
        raise SessionError(f"refusing Sandbox preparation: {exc}; {remedy}") from exc


def _spec_refusal_remedy(workspace: Path, exc: Exception, *, vscode: bool) -> str:
    """Name the host workflow that cures one Sandbox spec refusal."""
    from booley.runtime import session_issuance as runtime_spec

    if isinstance(exc, runtime_spec.HostPolicyError):
        return f"fix {exc.path} on the host, then start the Sandbox again"
    if isinstance(exc, runtime_spec.ProjectConfigError):
        return f"fix {exc.location}, then start the Sandbox again"
    if vscode:
        return _owner_steps(workspace, Attachment.VSCODE, refreshable=False)
    return sandbox_remedy(workspace)


def _inspected_running(state: dict) -> bool | None:
    status = state.get("State")
    if not isinstance(status, dict) or not isinstance(status.get("Running"), bool):
        return None
    return status["Running"]


def _vscode_runtime_labels_for_workspace(
    state: dict, workspace: Path, expected: dict[str, str]
) -> dict[str, Any] | None:
    """Return labels only for a positively identified VS Code Sandbox."""
    config = state.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    if not isinstance(labels, dict):
        return None
    local_folder = labels.get(_DEVCONTAINER_FOLDER_LABEL)
    if (
        labels.get(docker_cli.PROJECT_ID_LABEL) != expected[docker_cli.PROJECT_ID_LABEL]
        or not isinstance(local_folder, str)
        or not same_host_path(local_folder, workspace)
    ):
        return None
    return labels


def _vscode_config_matches_workspace(labels: Mapping[str, Any], workspace: Path) -> bool:
    """Whether Dev Containers named this Project's current configuration file."""
    config_file = labels.get("devcontainer.config_file")
    return isinstance(config_file, str) and same_host_path(
        config_file, dc.devcontainer_path(workspace)
    )


def _outdated_vscode_container_remedy(names: list[str]) -> str:
    """Name the host repair for running VS Code containers with outdated mounts."""
    joined = " ".join(names)
    return (
        f"close VS Code, then on the host run `docker stop {joined}` and `docker rm {joined}` "
        "(mounted folders and named volumes survive; anything written only inside the "
        "container is lost), run `booley init --seed`, and reopen the folder in the "
        "container (Dev Containers: Rebuild Container)"
    )


def _ambiguous_sandbox_remedy(names: list[str]) -> str:
    """Name the manual inspection for Sandbox resources Booley cannot identify as its own."""
    joined = ", ".join(repr(name) for name in names)
    return f"inspect ambiguous Sandbox resource(s) {joined}; Booley will not remove them automatically"


def _refuse_outdated_vscode_containers(workspace: Path, spec: dict[str, Any]) -> None:
    """Refuse, never migrate, running containers with an outdated Booley Directory layout.

    Reads the not yet validated spec only to pick the layout to check; a
    tampered spec still fails `validate` right after.  A spec too malformed to
    read is left to `validate`.  Proving a canonical-alias layout probes each
    running container's own image, and a failed probe raises `SessionError` unchanged.
    """
    from booley.runtime import session_issuance as runtime_spec

    mounts = spec.get("mounts", [])
    image = spec.get("image")
    if not isinstance(image, str) or not isinstance(mounts, list):
        return
    if not all(isinstance(mount, str) for mount in mounts):
        return
    pending = runtime_spec.authorized_project_data_source(workspace)
    layout = runtime_spec.spec_project_data_layout(spec)
    expected = {docker_cli.PROJECT_ID_LABEL: project_label_id(str(workspace.resolve()))}
    identified: list[str] = []
    ambiguous: list[str] = []
    for name, state in _strict_running_sandbox_states():
        if not _inspected_container_serves_workspace(
            name, state, workspace
        ) or _project_data_mount_root_is_pinned(state, workspace, pending, layout=layout):
            continue
        labels = _vscode_runtime_labels_for_workspace(state, workspace, expected)
        if labels is not None and _vscode_config_matches_workspace(labels, workspace):
            identified.append(name)
        else:
            ambiguous.append(name)
    if identified or ambiguous:
        # Only a positively identified VS Code Sandbox gets removal commands.
        repairs = []
        if identified:
            repairs.append(_outdated_vscode_container_remedy(identified))
        if ambiguous:
            repairs.append(_ambiguous_sandbox_remedy(ambiguous))
        names = ", ".join(repr(name) for name in identified + ambiguous)
        raise SessionError(
            f"refusing Sandbox preparation: running Sandbox(es) {names} mount an outdated "
            "Booley Directory layout (for example from before the mount moved to /booley) and are not "
            f"migrated; {'; '.join(repairs)}"
        )


def _strict_running_sandbox_states() -> list[tuple[str, dict[str, Any]]]:
    return _strict_sandbox_states(
        [
            "docker",
            "ps",
            "--filter",
            f"label={dc.INTERACTIVE_ROLE_LABEL}",
            "--format",
            "{{.Names}}",
        ],
        inventory_error="cannot inventory running Sandbox containers",
    )


def _strict_all_sandbox_states(project_id: str) -> list[tuple[str, dict[str, Any]]]:
    """Inspect this Project's running or stopped Sandbox containers."""
    return _strict_sandbox_states(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label={dc.INTERACTIVE_ROLE_LABEL}",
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
    names = _docker_stdout(inventory_argv)
    if names is None:
        raise SessionError(inventory_error)
    states: list[tuple[str, dict[str, Any]]] = []
    for name in (line.strip() for line in names.splitlines()):
        if not name:
            continue
        state = _probe_container(name, docker_cli.inspect)
        if state is None:
            raise SessionError(f"cannot inspect Sandbox {name!r}")
        states.append((name, state))
    return states


def _classify_drifted_container(
    name: str, workspace: Path, issuance: Issuance, expected: dict[str, str], pending: Path
) -> str:
    """Return ``vscode``, ``outdated`` (running, old mount layout), or ``ambiguous``."""
    state = _probe_container(name, docker_cli.inspect)
    if state is None:
        return "ambiguous"
    labels = _vscode_runtime_labels_for_workspace(state, workspace, expected)
    is_ours = labels is not None and _vscode_config_matches_workspace(labels, workspace)
    running = _inspected_running(state)
    if not is_ours or running is None:
        return "ambiguous"
    if not running:
        return "vscode"
    try:
        pinned = _project_data_mount_root_is_pinned(
            state, workspace, pending, layout=issuance.project_data_layout
        )
    except SessionError:
        # The image probe failed: treat the container as unproven, not as a crash.
        return "ambiguous"
    return "vscode" if pinned else "outdated"


def issued_runtime_drift_fix(workspace: Path, issuance: Issuance, drifted: list[str]) -> str:
    """Return the documented recreate steps for each drifted Sandbox resource."""
    from booley.runtime import session_issuance as runtime_spec

    expected = dict(label.split("=", 1) for label in runtime_spec.labels(issuance))
    canonical = session_container_name(workspace)
    managed = image_is_managed(workspace)
    assert issuance.project_data_source is not None
    pending = Path(issuance.project_data_source)
    groups: dict[str, list[str]] = {"vscode": [], "outdated": [], "ambiguous": []}
    for name in drifted:
        if name != canonical:
            kind = _classify_drifted_container(name, workspace, issuance, expected, pending)
            groups[kind].append(name)
    ambiguous, outdated, vscode = groups["ambiguous"], groups["outdated"], groups["vscode"]
    actions: list[str] = []
    if ambiguous:
        actions.append(_ambiguous_sandbox_remedy(ambiguous))
    if outdated:
        actions.append(_outdated_vscode_container_remedy(outdated))
    if vscode:
        names = ", ".join(repr(name) for name in vscode)
        steps = apply_steps(Attachment.VSCODE, managed=managed)
        actions.append(f"for VS Code Sandbox(s) {names}, {steps}")
    if canonical in drifted:
        actions.append(apply_steps(Attachment.HEADLESS, managed=managed))
    return "; ".join(actions) if actions else apply_steps(None, managed=managed)


def _reconcile_stopped_vscode_containers(
    workspace: Path,
    issuance: Issuance,
    *,
    remove_unavailable_current: bool = True,
    selected_editor_id: str | None = None,
) -> None:
    """Discard stopped VS Code containers that predate the current issuance."""
    for name in _stopped_vscode_reconcile_candidates(
        workspace,
        issuance,
        remove_unavailable_current=remove_unavailable_current,
        selected_editor_id=selected_editor_id,
    ):
        _remove_stopped_session_container(name)


def _stopped_vscode_reconcile_candidates(
    workspace: Path,
    issuance: Issuance,
    *,
    remove_unavailable_current: bool,
    selected_editor_id: str | None = None,
) -> list[str]:
    """Validate VS Code Sandbox state and return safe stopped cleanup targets."""
    from booley.runtime import session_issuance as runtime_spec

    expected = dict(label.split("=", 1) for label in runtime_spec.labels(issuance))
    project_id = expected[docker_cli.PROJECT_ID_LABEL]
    candidates: list[str] = []
    for name, state in _strict_all_sandbox_states(project_id):
        labels = _vscode_runtime_labels_for_workspace(state, workspace, expected)
        if labels is None:
            continue
        issuance_matches = _vscode_config_matches_workspace(
            labels, workspace
        ) and runtime_spec.labels_cover(issuance, labels)
        running = _inspected_running(state)
        if running is None:
            raise SessionError(f"cannot inspect state for Sandbox {name!r}")
        if running:
            if selected_editor_id is not None and state.get("Id") == selected_editor_id:
                continue
            if not issuance_matches:
                raise SessionError(
                    f"running Sandbox {name!r} uses an older host issuance; "
                    "stop it before recreating the VS Code container"
                )
            continue
        if issuance_matches and (
            not remove_unavailable_current or not _container_has_unavailable_bind(name, state)
        ):
            continue
        candidates.append(name)
    return candidates


def _remove_stopped_session_container(name: str) -> None:
    """Remove one inspected-stopped container without crossing a start race."""
    result = _run(["docker", "rm", name])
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
    relay: object | None = None

    @property
    def pending(self) -> bool:
        return self.container_name is not None or self.relay is not None


def _stale_relay_for_plan(
    workspace: Path,
    issuance: Issuance,
    project_id: str,
    *,
    excluding: str = "",
    check_sessions: bool = True,
) -> object | None:
    relay = _relay_resources(workspace)
    if not _relay_objects_exist(relay) or _relay_matches_issuance(relay, issuance):
        return None
    if check_sessions:
        _assert_no_other_project_sessions(project_id, excluding=excluding)
    return relay


def plan_stopped_headless_runtime_reconciliation(
    workspace: Path, issuance: Issuance
) -> StoppedHeadlessRuntimePlan:
    """Inspect the cleanup ordinary init would apply, without changing Docker."""
    name = session_container_name(workspace)
    project_id = _refresh_project_id(issuance)
    state = _strict_refresh_container(name)
    if state is None:
        relay = _stale_relay_for_plan(workspace, issuance, project_id)
        return StoppedHeadlessRuntimePlan(relay=relay)
    _assert_refresh_container_owned(name, state, project_id)
    current = _refresh_candidate_matches(state, issuance)
    if state["State"]["Running"]:
        if not current:
            raise SessionError(
                f"running Sandbox {name!r} uses an older host issuance; "
                f"{sandbox_remedy(workspace)}"
            )
        return StoppedHeadlessRuntimePlan()
    if current:
        return StoppedHeadlessRuntimePlan()
    _assert_no_other_project_sessions(project_id, excluding=name)
    relay = _stale_relay_for_plan(
        workspace, issuance, project_id, excluding=name, check_sessions=False
    )
    return StoppedHeadlessRuntimePlan(container_name=name, relay=relay)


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
        _remove_license_relay(plan.relay)
    return plan.pending


def _relay_matches_issuance(relay, issuance: Issuance) -> bool:
    """Whether an existing relay is positively owned by and current for issuance."""
    from booley.eda.provisioning.licensing.flexnet_docker import SESSION_LABEL

    state = _strict_refresh_container(relay.relay_container)
    if state is None:
        return False
    labels = _refresh_container_labels(state)
    if (
        labels.get(docker_cli.ROLE_LABEL) != "license-relay"
        or labels.get(SESSION_LABEL) != relay.session_id
    ):
        raise SessionError(
            f"license relay {relay.relay_container!r} is not owned by this Project; "
            "it was not modified"
        )
    from booley.runtime import session_issuance as runtime_spec

    return state.get("Image") == issuance.relay_image_id and runtime_spec.labels_cover(
        issuance, labels
    )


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


def _container_has_unavailable_bind(name: str, state: dict) -> bool:
    """Whether Docker would find an inspected container's bind source unavailable."""
    mounts = state.get("Mounts")
    if not isinstance(mounts, list):
        raise SessionError(f"cannot inspect bind mounts for Sandbox {name!r}")
    for mount in mounts:
        if not isinstance(mount, dict):
            raise SessionError(f"cannot inspect bind mounts for Sandbox {name!r}")
        if mount.get("Type") != "bind":
            continue
        source = mount.get("Source")
        if not isinstance(source, str) or not source:
            raise SessionError(f"cannot inspect bind mounts for Sandbox {name!r}")
        host_path = host_path_from_docker_mount(source)
        if host_path is None:
            continue
        try:
            host_path.stat()
        except OSError:
            return True
    return False


def _inspected_container_serves_workspace(
    name: str, state: dict[str, Any], workspace: Path
) -> bool:
    if name == session_container_name(workspace):
        return True
    config = state.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    folder = labels.get(_DEVCONTAINER_FOLDER_LABEL) if isinstance(labels, dict) else None
    return isinstance(folder, str) and same_host_path(folder, workspace)


def _project_data_mount_root_is_pinned(
    state: dict[str, Any], workspace: Path, pending_project_data: Path, *, layout: str
) -> bool:
    local_source = workspace.resolve() / ".booley"
    mounts = state.get("Mounts")
    if not isinstance(mounts, list) or any(not isinstance(item, dict) for item in mounts):
        return False
    by_target = {item.get("Destination"): item for item in mounts}
    if pending_project_data != local_source:
        # An external Booley Directory is bound straight at the target.
        external = _writable_bind(by_target.get(BOOLEY_DIR_TARGET))
        raw_external = external.get("Source", "") if external is not None else None
        return (
            isinstance(raw_external, str)
            and host_path_from_docker_mount(raw_external) == pending_project_data
        )
    canonical_alias = layout == "canonical-alias"
    # The container's own image proves its alias: a Sandbox started before the mount
    # point moved has the same /work/.booley bind as a new one.
    container_image = state.get("Image")
    if canonical_alias and (
        not isinstance(container_image, str)
        or not _project_data_alias_capable(container_image)
        or any(
            isinstance(target, str)
            and (target == BOOLEY_DIR_TARGET or target.startswith(f"{BOOLEY_DIR_TARGET}/"))
            for target in by_target
        )
    ):
        by_target = {}
    project_data = _writable_bind(
        by_target.get("/work/.booley" if canonical_alias else BOOLEY_DIR_TARGET)
    )
    if project_data is None:
        return False
    raw_source = project_data.get("Source", "")
    source = host_path_from_docker_mount(raw_source) if isinstance(raw_source, str) else None
    if source is None or source != local_source:
        return False
    workspace_view = _writable_bind(by_target.get("/work/.booley"))
    if workspace_view is None:
        return False
    ws_raw = workspace_view.get("Source", "")
    ws_source = host_path_from_docker_mount(ws_raw) if isinstance(ws_raw, str) else None
    return ws_source is not None and ws_source == source


def _writable_bind(raw: object) -> dict[str, object] | None:
    """Return the inspected mount when it is a writable bind with a string source."""
    if (
        isinstance(raw, dict)
        and raw.get("Type") == "bind"
        and raw.get("RW") is True
        and isinstance(raw.get("Source"), str)
    ):
        return raw
    return None


def container_matches_issuance(  # noqa: PLR0911 - fail-closed inspect ladder
    name: str, issuance: Issuance, *, spec: dict, workspace: Path, expected_id: str | None = None
) -> bool:
    """True when an existing container exactly matches its trusted issuance.

    Doctor inspection and the resume path both call this. Beyond the issuance
    labels it compares the immutable image, user/workdir, mounts, environment,
    hardening, and networks against the spec and workspace.
    A ``remoteEnv`` key the spec fills from the caller's shell (``${localEnv:KEY}``) is
    left out when the shell supplies nothing for it: the container holds its own value.
    An exported value is still compared.
    """
    from booley.runtime import session_issuance as runtime_spec

    labels = _probe_container(name, docker_cli.inspect_labels, allow_empty=True)
    if labels is None or not runtime_spec.labels_cover(issuance, labels):
        return False
    state = _probe_container(name, docker_cli.inspect)
    if state is None:
        return False
    if expected_id is not None and (
        state.get("Id") != expected_id or _inspected_running(state) is not True
    ):
        return False
    config = state.get("Config", {})
    host = state.get("HostConfig", {})
    networks = state.get("NetworkSettings", {}).get("Networks", {})
    if (
        not isinstance(config, dict)
        or not isinstance(host, dict)
        or not isinstance(networks, dict)
    ):
        return False
    image_id = getattr(issuance, "image_id", None)
    if (
        state.get("Image") != image_id
        or config.get("Image") != spec.get("image")
        or config.get("User") != spec.get("remoteUser")
    ):
        return False
    if config.get("WorkingDir") != spec.get("workspaceFolder"):
        return False
    if not _session_hardening_matches(config, host):
        return False
    if not _memory_limits_match(spec, host):
        return False
    expected_networks = _flag_values(spec.get("runArgs", []), "--network")
    if set(networks) != set(expected_networks):
        return False
    devcontainer_workspace = labels.get("devcontainer.local_folder")
    is_devcontainer = isinstance(devcontainer_workspace, str) and same_host_path(
        devcontainer_workspace, workspace
    )
    if not _environment_matches(spec, config, workspace, is_devcontainer):
        return False
    return _mounts_match_spec(
        state.get("Mounts"), spec, workspace, allow_vscode_mounts=is_devcontainer
    )


def _environment_matches(spec: dict, config: dict, workspace: Path, is_devcontainer: bool) -> bool:
    """True when the container's environment holds every variable the spec sets."""
    remote_env = {
        key: value
        for key, value in (spec.get("remoteEnv") or {}).items()
        if not (_LOCAL_ENV_RE.search(str(value)) and not substitute(str(value), workspace))
    }
    env_sections = (spec.get("containerEnv") or {},)
    if not is_devcontainer:
        env_sections += (remote_env,)
    expected_env = {
        f"{key}={substitute(str(value), workspace)}"
        for section in env_sections
        for key, value in section.items()
    }
    actual_env = config.get("Env")
    return isinstance(actual_env, list) and expected_env.issubset(set(actual_env))


def _session_hardening_matches(config: dict, host: dict) -> bool:
    security = host.get("SecurityOpt")
    return (
        host.get("CapAdd") in (None, [])
        and host.get("CapDrop") == ["ALL"]
        and host.get("Privileged") is False
        and host.get("PidMode") in (None, "")
        and host.get("IpcMode") in (None, "", "private")
        and host.get("UsernsMode") in (None, "", "private")
        and host.get("Devices") in (None, [])
        and host.get("DeviceRequests") in (None, [])
        and host.get("PortBindings") in (None, {})
        and host.get("PublishAllPorts") is False
        and config.get("ExposedPorts") in (None, {})
        and isinstance(security, list)
        and len(security) == 1
        and security[0] in {"no-new-privileges", "no-new-privileges:true"}
        and host.get("PidsLimit") == 4096
    )


def _memory_limits_match(spec: Mapping[str, object], host: Mapping[str, object]) -> bool:
    """The container's memory limit, and its swap limit when the spec sets one, are the issued."""
    run_args = spec.get("runArgs", [])
    memory = _flag_values(run_args, "--memory")
    expected_memory = 0 if not memory else _memory_bytes(memory[0])
    if expected_memory is None or host.get("Memory") != expected_memory:
        return False
    memory_swap = _flag_values(run_args, "--memory-swap")
    if not memory_swap or host.get("MemorySwap") == _memory_bytes(memory_swap[0]):
        return True
    # A Docker host without swap-limit support drops the issued limit to -1.
    return (
        host.get("MemorySwap") == -1
        and _docker_stdout(["docker", "info", "--format", "{{.SwapLimit}}"]) == "false"
    )


def _flag_values(raw: object, flag: str) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [raw[index + 1] for index, value in enumerate(raw[:-1]) if value == flag]


def _memory_bytes(value: str) -> int | None:
    match = re.fullmatch(r"([1-9][0-9]*)([kKmMgG]?)", value)
    if match is None:
        return None
    multipliers = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}
    return int(match.group(1)) * multipliers[match.group(2).lower()]


def _canonical_bind_source(raw: object) -> str | None:
    """Return a bind source in Docker's canonical mount format, if usable."""
    if not isinstance(raw, str):
        return None
    host_path = host_path_from_docker_mount(raw)
    try:
        return None if host_path is None else docker_mount_path(host_path.resolve(strict=False))
    except (OSError, RuntimeError):
        return None


def _mounts_match_spec(
    raw: object, spec: dict, workspace: Path, *, allow_vscode_mounts: bool = False
) -> bool:
    """Compare Docker's resolved mount state with every issued spec mount."""
    if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
        return False
    expected_raw = [spec.get("workspaceMount"), *(spec.get("mounts") or [])]
    expected: dict[str, tuple[str, str, bool]] = {}
    for value in expected_raw:
        if not isinstance(value, str):
            return False
        fields = dict(
            field.split("=", 1)
            for field in substitute(value, workspace).split(",")
            if "=" in field
        )
        target = fields.get("target")
        source = fields.get("source")
        kind = fields.get("type")
        if not target or not source or not kind:
            return False
        expected[target] = (source, kind, "readonly" not in value)
    observed = {str(item.get("Destination", "")): item for item in raw}
    extras = [item for target, item in observed.items() if target not in expected]
    missing = set(expected) - set(observed)
    unsafe_extras = extras and (
        not allow_vscode_mounts or not all(_is_vscode_managed_mount(item) for item in extras)
    )
    if missing or unsafe_extras:
        return False
    for target, item in observed.items():
        if target not in expected:
            continue
        source, kind, writable = expected[target]
        observed_source = item.get("Name") if kind == "volume" else item.get("Source")
        if kind == "bind":
            observed_source = _canonical_bind_source(observed_source)
            expected_source = _canonical_bind_source(source)
            source_matches = (
                observed_source is not None
                and expected_source is not None
                and observed_source == expected_source
            )
        else:
            source_matches = observed_source == source
        if not source_matches or item.get("Type") != kind or item.get("RW") is not writable:
            return False
    return True


def _is_vscode_managed_mount(item: dict) -> bool:
    """Recognize only the mounts Dev Containers injects outside the sealed spec."""
    target = item.get("Destination")
    if target == "/vscode":
        return (
            item.get("Type") == "volume"
            and item.get("Name") == "vscode"
            and item.get("RW") is True
        )
    if (
        not isinstance(target, str)
        or re.fullmatch(r"/tmp/vscode-wayland-[\w-]+\.sock", target) is None
    ):
        return False
    source = item.get("Source")
    return (
        item.get("Type") == "bind"
        and item.get("RW") is True
        and isinstance(source, str)
        and re.fullmatch(r"/run/user/[0-9]+/wayland-[0-9]+", source) is not None
    )


def _relay_resources(workspace: Path):
    """Return deterministic relay resources without reading current authority."""
    from booley.eda.provisioning.licensing.flexnet_docker import resources_for_session

    return resources_for_session(str(workspace.resolve()))


def _relay_objects_exist(relay) -> bool:
    """True when any exact deterministic relay object survived."""
    return (
        idk.container_exists(relay.relay_container)
        or idk.network_exists(relay.private_network)
        or idk.network_exists(relay.outbound_network)
    )


def _prepare_license_relay(
    workspace: Path,
    relay,
    name: str,
    profile: Any,
    labels: tuple[str, ...],
    session_exists: bool,
    relay_image_id: str | None,
) -> tuple[Any, bool]:
    """Provision before create or validate before resume; return whether created."""
    if profile is None:
        return relay, False
    if relay_image_id is None:
        raise SessionError("licensed Sandbox issuance lacks an immutable relay image")
    if session_exists:
        _validate_license_relay(relay, name, profile, labels, relay_image_id)
        return relay, False
    return _provision_license_relay(workspace, profile, labels, relay_image_id), True


def _create_session_container(
    spec: dict,
    workspace: Path,
    name: str,
    labels: tuple[str, ...],
    profile: Any,
    relay,
    relay_created: bool,
    relay_image_id: str | None,
) -> None:
    """Create the issued Session and roll back every owned relay on failure."""
    result = _run(docker_run_argv(spec, workspace, name))
    if result.returncode != 0:
        if relay_created:
            _remove_license_relay(relay)
        raise SessionError(f"docker run failed: {docker_cli.failure_detail(result)}")
    if profile is None:
        return
    if relay_image_id is None:
        raise SessionError("licensed Sandbox issuance lacks an immutable relay image")
    try:
        _connect_and_validate_license_relay(relay, name, profile, labels, relay_image_id)
    except SessionError:
        _run(["docker", "rm", "-f", name])
        _remove_license_relay(relay)
        raise


def _start_session_container(name: str) -> None:
    """Start a stopped issued container after its relay validation."""
    if idk.container_running(name):
        return
    result = _run(["docker", "start", name])
    if result.returncode != 0:
        raise SessionError(f"docker start failed: {docker_cli.failure_detail(result)}")


def _relay_profile(profile: Any):
    """Translate the authority record into the relay module's validated type."""
    from booley.eda.provisioning.licensing.flexnet_docker import RelayProfile

    return RelayProfile(
        profile.server_ipv4, profile.server_hostid, profile.lmgrd_port, profile.vendor_port
    )


def _provision_license_relay(
    workspace: Path, profile: Any, labels: tuple[str, ...], relay_image_id: str | None
):
    """Create and health-gate the relay before creating a licensed Session."""
    from booley.eda.provisioning.licensing.flexnet_docker import RelayDockerError, recreate_relay

    try:
        if relay_image_id is None:
            raise SessionError("licensed Sandbox issuance lacks an immutable relay image")
        return recreate_relay(
            _relay_profile(profile),
            str(workspace.resolve()),
            image=relay_image_id,
            issuance_labels=labels,
            runner=idk.relay_docker,
        )
    except RelayDockerError as exc:
        raise SessionError(f"could not start licensed Sandbox: {exc}") from exc


def _connect_and_validate_license_relay(
    relay, name: str, profile: Any, labels: tuple[str, ...], relay_image_id: str
) -> None:
    """Attach only the private network and verify the resulting exact topology."""
    from booley.eda.provisioning.licensing.flexnet_docker import RelayDockerError, validate_relay

    try:
        validate_relay(
            relay,
            name,
            _relay_profile(profile),
            issuance_labels=labels,
            image=relay_image_id,
            runner=idk.relay_docker,
        )
    except RelayDockerError as exc:
        raise SessionError(f"licensed Sandbox topology failed: {exc}") from exc


def _validate_license_relay(
    relay, name: str, profile: Any, labels: tuple[str, ...], relay_image_id: str
) -> None:
    """Fail closed when a resumed licensed Session's relay has drifted."""
    from booley.eda.provisioning.licensing.flexnet_docker import RelayDockerError, validate_relay

    try:
        validate_relay(
            relay,
            name,
            _relay_profile(profile),
            issuance_labels=labels,
            image=relay_image_id,
            runner=idk.relay_docker,
        )
    except RelayDockerError as exc:
        raise SessionError(f"licensed Sandbox topology is invalid: {exc}") from exc


def _remove_license_relay(relay) -> None:
    """Remove exact relay objects, preserving an actionable residual error."""
    from booley.eda.provisioning.licensing.flexnet_docker import RelayDockerError, remove_relay

    try:
        remove_relay(relay, runner=idk.relay_docker)
    except RelayDockerError as exc:
        raise SessionError(f"could not clean up license relay: {exc}") from exc


def _run_hook(name: str, hook: str, label: str, env: Mapping[str, str] | None = None) -> None:
    """Run a lifecycle hook, warning (not failing) when it errors.

    The hooks are best-effort by construction — the seed steps already end in
    ``|| true`` because a missing host credential is a legitimate state — so a
    non-zero exit here means the *registrar* failed. That leaves a usable
    container with no MCP endpoint, which is worth a loud warning but not a
    teardown: the user can re-run `booley session up` once the cause is fixed.
    """
    result = _run(hook_argv(name, hook, env))
    if result.returncode != 0:
        logger.warning(
            "%s failed (exit %d): %s", label, result.returncode, docker_cli.failure_detail(result)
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


def resolve_running_sandbox(workspace: Path) -> Sandbox | None:
    """Select structurally, independently of the current host issuance."""
    from booley.runtime import session_admission

    try:
        candidates = session_admission.running_project_sandboxes(workspace, run=_docker_runner)
    except session_admission.AdmissionError as exc:
        raise SessionError(str(exc)) from exc
    if len(candidates) > 1:
        names = ", ".join(repr(item.name) for item in candidates)
        raise SessionError(
            f"multiple running Sandboxes serve this Project: {names}; "
            "stop all but the current issued Sandbox"
        )
    return candidates[0] if candidates else None


def _validate_selected_runtime(workspace: Path, request: UpRequest, selected: Sandbox) -> None:
    if not selected.vscode:
        # The match skips a gateway variable this shell lacks, so name it first;
        # a VS Code-owned Sandbox is matched without reading ``localEnv``.
        _require_forwarded_gateway(request.spec)
    if not container_matches_issuance(
        selected.container_id,
        request.issuance,
        spec=request.spec,
        workspace=workspace,
        expected_id=selected.container_id,
    ):
        raise SessionError(
            f"running Sandbox {selected.name!r} does not match the current host "
            "issuance; rebuild or stop it before retrying"
        )


def _refuse_editor(selected: Sandbox | None, action: str) -> None:
    if selected is not None and selected.vscode:
        raise SessionError(
            f"VS Code owns the active Sandbox {selected.name!r}; "
            f"cannot {action}; close the window or use 'Dev Containers: Rebuild Container' "
            "or stop it through Dev Containers"
        )


def _select_or_start_project_runtime(workspace: Path) -> tuple[Sandbox, dict[str, str]]:
    """Select the one current runtime, or create/resume the headless Sandbox."""
    request = _validate_up_request(workspace)
    selected = resolve_running_sandbox(workspace)
    remote_env = request.spec["remoteEnv"]
    command_env = {
        name: value
        for name, value in remote_env.items()
        # The container already holds these; the spec's value is a ``${localEnv:}`` placeholder.
        if name not in auth_token.CREDENTIAL_ENV_KEYS and name not in gateway.GATEWAY_FORWARDED_ENV
    }
    if selected is not None:
        _validate_selected_runtime(workspace, request, selected)
        return selected, command_env
    if resolve_running_sandbox(workspace) is not None:
        raise SessionError("Sandbox appeared before startup; retry")
    _run_up_transaction(workspace, request, rebuild=False, expected_image_id=None)
    _warn_on_stale_session_containers(request.spec, workspace)
    selected = resolve_running_sandbox(workspace)
    if selected is None:
        raise SessionError("Sandbox disappeared after startup; retry")
    _validate_selected_runtime(workspace, request, selected)
    return selected, command_env


def _probe_command_cwd(container_id: str, cwd: str) -> None:
    """Refuse a selected Sandbox directory the agent user cannot enter.

    Discovery only maps into the issued ``/work`` and ``/booley``
    mounts, so a probe inside the container is the whole check.
    """
    probe = _run(
        [
            "docker",
            "exec",
            "--user",
            "agent",
            "--workdir",
            "/",
            container_id,
            "python3",
            "-I",
            "-c",
            "import os,sys; p=sys.argv[1]; sys.exit(0 if os.path.isdir(p) and os.access(p, os.R_OK | os.X_OK) else 1)",
            cwd,
        ],
        timeout=10,
    )
    if probe.returncode:
        raise SessionError(f"Sandbox directory {cwd!r} is missing or inaccessible")


def run_project_command(
    workspace: Path, command: list[str], *, tty: bool = True, cwd: str | None = None
) -> int:
    """Run one command in this Project's validated Sandbox."""
    from booley.runtime.lifecycle_lock import host_lifecycle_lock

    with host_lifecycle_lock("session command"):
        _recover_before_lifecycle(None)
        selected, command_env = _select_or_start_project_runtime(workspace)
    _warn_on_mangled_args(command)
    from booley.runtime.runtime_attachment import run_command

    try:
        return run_command(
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


def verify_refreshed_session(
    workspace: Path,
    expected_image_id: str,
    *,
    expected_wheel_source_fingerprint: str | None = None,
    expected_wheel_sha256: str | None = None,
) -> None:
    """Verify image and installed-wheel identity after recreation."""
    name = session_container_name(workspace)
    actual_image_id = _container_image_id(name)
    if actual_image_id != expected_image_id:
        raise SessionError(
            f"refreshed Sandbox uses {actual_image_id or '<unknown>'}, "
            f"expected {expected_image_id}"
        )
    if expected_wheel_source_fingerprint is None and expected_wheel_sha256 is None:
        return
    _verify_wheel_identity(name, expected_wheel_source_fingerprint, expected_wheel_sha256)


def _verify_wheel_identity(
    name: str, expected_source: str | None, expected_sha256: str | None
) -> None:
    probe = (
        "import importlib.metadata, json, os; "
        "import booley; "
        "from booley.runtime.build_stamp import embedded_wheel_source_fingerprint; "
        "print(json.dumps({"
        "'source': embedded_wheel_source_fingerprint() or '', "
        "'sha256': os.environ.get('BOOLEY_WHEEL_SHA256', ''), "
        "'package_version': importlib.metadata.version('booley-rtl'), "
        "'module_version': booley.__version__}))"
    )
    result = _run(["docker", "exec", name, "python3", "-I", "-c", probe], capture=True)
    try:
        identity = json.loads(result.stdout)
    except json.JSONDecodeError:
        detail = docker_cli.failure_detail(result, "probe produced no output")
        raise SessionError("refreshed Sandbox wheel identity probe failed: " + detail) from None
    if result.returncode != 0 or not isinstance(identity, dict):
        detail = docker_cli.failure_detail(result, "probe produced no output")
        raise SessionError("refreshed Sandbox wheel identity probe failed: " + detail)
    source = identity.get("source") if isinstance(identity, dict) else None
    wheel_sha256 = identity.get("sha256") if isinstance(identity, dict) else None
    package_version = identity.get("package_version") if isinstance(identity, dict) else None
    module_version = identity.get("module_version") if isinstance(identity, dict) else None
    expected = {
        "source_fingerprint": expected_source,
        "wheel_sha256": expected_sha256,
        "package_version": module_version,
    }
    actual = {
        "source_fingerprint": source,
        "wheel_sha256": wheel_sha256,
        "package_version": package_version,
    }
    if (
        (expected_source is not None and source != expected_source)
        or (expected_sha256 is not None and wheel_sha256 != expected_sha256)
        or (not package_version or package_version != module_version)
    ):
        raise SessionError(
            "refreshed Sandbox wheel identity does not match: "
            + format_differences(expected, actual)
        )


@dataclass(frozen=True, slots=True)
class DownResult:
    """Observable resources cleaned by ``session down``."""

    headless: bool = False
    relay: bool = False
    claim_cleared: bool = False
    t3_relay: bool = False

    def __bool__(self) -> bool:
        return self.headless or self.relay or self.claim_cleared or self.t3_relay


def _down_unlocked(
    workspace: Path, before_stop: Callable[[Sandbox | None], None] | None = None
) -> DownResult:
    """Stop this Project's Sandboxes and clear pending editor capacity.

    ``before_stop`` runs once, with the running Sandbox (``None`` when the container exists
    but is not running), after every refusal and before the stop actually proceeds.
    """
    from booley.runtime import session_admission, t3_relay

    selected = resolve_running_sandbox(workspace)
    _refuse_editor(selected, "stop from the CLI")
    try:
        session_admission.vscode_sandboxes(workspace, run=_docker_runner)
    except session_admission.AdmissionError as exc:
        raise SessionError(str(exc)) from exc
    name = selected.container_id if selected is not None else session_container_name(workspace)
    relay = _relay_resources(workspace)
    session_exists = selected is not None or idk.container_exists(name)
    relay_exists = _relay_objects_exist(relay)
    if session_exists and before_stop is not None:
        before_stop(selected)
    if resolve_running_sandbox(workspace) != selected:
        raise SessionError("Sandbox identity changed before stop; retry")
    if session_exists:
        result = _run(["docker", "stop", name])
        if result.returncode:
            detail = docker_cli.failure_detail(result, "docker stop failed")
            raise SessionError(f"cannot stop headless Sandbox {name!r}: {detail}")
        result = _run(["docker", "rm", "-f", name])
        if result.returncode:
            detail = docker_cli.failure_detail(result, "docker rm failed")
            raise SessionError(f"cannot remove headless Sandbox {name!r}: {detail}")
    if relay_exists:
        _remove_license_relay(relay)
    claim_cleared = session_admission.clear_vscode_claim(workspace)
    return DownResult(session_exists, relay_exists, claim_cleared, t3_relay.stop(workspace))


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
    from booley.runtime import session_admission

    selected = resolve_running_sandbox(workspace)
    try:
        pending = session_admission.has_pending_claim(workspace)
        if selected is not None:
            return (
                f"running (owner: VS Code, name: {selected.name})"
                if selected.vscode
                else "running"
            )
        if pending:
            return "start-pending"
    except session_admission.AdmissionError as exc:
        raise SessionError(str(exc)) from exc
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
        result = _run(hook_argv(container, f"{_T3_ENTRY}pair {port}"), timeout=_PAIRING_TIMEOUT_S)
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
    from booley.runtime import t3_relay

    selected = resolve_running_sandbox(workspace)
    if selected is None:
        raise SessionError("no running Sandbox; run `booley session up`")
    if selected.vscode:
        raise SessionError("VS Code owns the Sandbox, and it has no T3 Code relay")
    port = t3_relay.running_port(workspace, selected.name)
    if port is None:
        raise SessionError("the UI is off; run `booley session up` to start T3 Code and its relay")
    return create_pairing_link(selected.name, port)


@dataclass(frozen=True, slots=True)
class UiState:
    """What the running Sandbox and the host's relay record say about the UI."""

    vscode: bool
    t3: str  # the Sandbox's "running", "off" or "port-taken"; "unknown" when it gave no answer
    dashboard: str  # the Sandbox's "running", "off" or "skipped"; "unknown" without an answer
    relay: RelayObservation | None
    relay_error: str | None = None


def ui_state(workspace: Path) -> UiState | None:
    """Observe T3 Code, its relay and the Dashboard; ``None`` when no Sandbox runs."""
    from booley.runtime import t3_relay

    selected = resolve_running_sandbox(workspace)
    if selected is None:
        return None
    try:
        state = _run(hook_argv(selected.name, f"{_T3_ENTRY}state"), timeout=_PAIRING_TIMEOUT_S)
        reply = _last_line(state.stdout) if state.returncode == 0 else ""
    except subprocess.TimeoutExpired:
        reply = ""
    t3_state, _, dashboard = reply.partition(" ")
    t3_state, dashboard = t3_state or "unknown", dashboard or "unknown"
    try:
        relay = t3_relay.observe(workspace, selected.name)
    except t3_relay.T3RelayError as exc:
        return UiState(selected.vscode, t3_state, dashboard, None, str(exc))
    return UiState(selected.vscode, t3_state, dashboard, relay)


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


def _project_data_alias_capable(image_id: str) -> bool:
    from booley.runtime.project_image import (
        DockerImageError,
        ImageLayoutMissingError,
        project_data_alias_capable,
    )

    if not isinstance(image_id, str):
        raise SessionError("Sandbox image identity is unavailable for Booley Directory proof")
    try:
        return project_data_alias_capable(image_id)
    except ImageLayoutMissingError:
        return False
    except DockerImageError as exc:
        raise SessionError(str(exc)) from exc


def refresh_container_id(workspace: Path) -> str:
    """Require the immutable identity of the verified canonical Sandbox."""
    state = _strict_refresh_container(session_container_name(workspace))
    identity = state.get("Id") if state else None
    if not isinstance(identity, str) or not identity:
        raise SessionError("verified replacement Sandbox has no immutable container identity")
    if state is not None and state["State"]["Running"] is not True:
        raise SessionError("replacement Sandbox is not running after start")
    return identity


SANDBOX_HOST_INSPECTION_REMEDY = (
    "on the host run `booley doctor` to inspect Sandbox ownership and issuance, "
    "then follow its reported repair workflow"
)


def sandbox_attachment(workspace: Path) -> Attachment | None:
    """Return how the Project's Sandbox is entered, running or stopped.

    ``None`` when no Sandbox container exists or both kinds do. Raises
    ``SessionError`` when Docker cannot be inventoried.
    """
    running = resolve_running_sandbox(workspace)
    if running is not None:
        return Attachment.VSCODE if running.vscode else Attachment.HEADLESS
    project_id = project_label_id(str(workspace.resolve()))
    expected = {docker_cli.PROJECT_ID_LABEL: project_id}
    found: set[Attachment] = set()
    for name, state in _strict_all_sandbox_states(project_id):
        if _vscode_runtime_labels_for_workspace(state, workspace, expected) is not None:
            found.add(Attachment.VSCODE)
        elif name == session_container_name(workspace):
            found.add(Attachment.HEADLESS)
    return found.pop() if len(found) == 1 else None


def _misnamed_stamp_prefix(workspace: Path) -> str:
    """Name the file to remove first when the issuance stamp is named by the old rule."""
    from booley.runtime import session_issuance as runtime_spec

    store = runtime_spec.stamp_store()
    root = str(workspace.resolve())
    try:
        store.locate(root)
    except runtime_spec.RuntimeSpecError:
        return f"remove {store.paths(root)[-1]}, then "
    return ""


def _owner_steps(workspace: Path, attachment: Attachment | None, *, refreshable: bool) -> str:
    """Return the documented steps for *attachment*, with the first-step prefixes."""
    managed = image_is_managed(workspace)
    prefix = "" if managed else "rebuild/pull the selected external image, then "
    if not refreshable:
        prefix = _misnamed_stamp_prefix(workspace) + prefix
    return prefix + apply_steps(attachment, managed=managed, refreshable=refreshable)


def sandbox_remedy(workspace: Path) -> str:
    """Choose the documented host workflow that recreates the Project's Sandbox."""
    from booley.runtime import session_issuance as runtime_spec
    from booley.runtime.runtime_context import inside_session_runtime

    if inside_session_runtime():
        return in_sandbox_steps()
    refreshable = True
    try:
        runtime_spec.load_issued_snapshot(workspace)
    except runtime_spec.RuntimeSpecError:
        # A stamp that is merely absent (withdrawn by an EDA Grant change) is what
        # refresh repairs; a corrupt or misnamed one still needs the reseed workflow.
        refreshable = runtime_spec.stamp_is_absent(workspace)
    try:
        attachment = sandbox_attachment(workspace)
    except SessionError:
        return (
            "restore Docker connectivity and inspect Sandbox ownership on the host before repair"
        )
    return _owner_steps(workspace, attachment, refreshable=refreshable)


def sandbox_entry_remedy(workspace: Path, exc: Exception) -> str:
    """Advise on a failure to enter the Project's Sandbox for a diagnostic probe.

    A capacity refusal is cleared by freeing capacity. Anything else (a running
    Sandbox on an older issuance, a Docker failure) needs the Sandbox recreated:
    ``booley init --seed`` alone reissues the spec but never replaces that
    container, so the retry would fail the same way.
    """
    if isinstance(exc, SessionError) and str(exc).startswith("Sandbox start refused:"):
        return "free Sandbox capacity using the command in the refusal, then retry"
    return f"{sandbox_remedy(workspace)}, then retry"
