"""Session argument translation: a Sandbox spec becomes ``docker`` argv.

Derives the ``docker run`` argv of a generated devcontainer spec, the
``docker exec`` argv of its lifecycle hooks and of commands run in an issued
Sandbox, and resolves the devcontainer variables the spec uses. The lifecycle
that runs those commands lives in :mod:`session_runtime`.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

from booley.config import gateway
from booley.runtime import auth_token
from booley.runtime import devcontainer as dc
from booley.runtime.platform_paths import docker_mount_path

# The command that keeps the container alive. "Reopen in Container" leaves the
# VS Code server running as PID 1's child; headlessly there is no server, so the
# container needs a process that never exits or `docker run -d` would return an
# immediately-exited container.
KEEPALIVE_CMD = ("sleep", "infinity")

# Shell used to run the devcontainer lifecycle hooks. They are `;`-joined shell
# strings (see devcontainer.build_devcontainer_spec), not argv, so they need one.
_HOOK_SHELL = ("bash", "-lc")

LOCAL_ENV_RE = re.compile(r"\$\{localEnv:([^}:]+)\}")


class SessionError(RuntimeError):
    """A precondition for running the Sandbox is missing."""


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
    return LOCAL_ENV_RE.sub(lambda m: _local_env(m.group(1)), value)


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


def allowed_credential_keys(spec: dict) -> frozenset[str]:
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


def require_forwarded_gateway(spec: dict) -> None:
    """Refuse a ``codex=gateway`` spec whose gateway settings this process cannot supply.

    The host's gateway variables are resolved from *this* process's environment. An
    empty forwarded variable (including a token source other than the one issued) or
    an invalid gateway configuration would start a Sandbox whose registrar and MCP
    server lack the gateway, so name it instead.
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
    allowed = allowed_credential_keys(spec) | forwarded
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
    require_forwarded_gateway(spec)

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
