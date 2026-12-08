"""Session argument translation: a Sandbox spec becomes ``docker`` argv.

Derives the ``docker run`` argv of a generated devcontainer spec, the
``docker exec`` argv of its lifecycle hooks and of commands run in an issued
Sandbox, and resolves the devcontainer variables the spec uses. The lifecycle
that runs those commands lives in :mod:`session_runtime`.
"""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from booley.config import gateway
from booley.config.agent import AGENT_CLIS_ENV
from booley.core import boundary
from booley.runtime import auth_token, platform_paths, sandbox_spec
from booley.runtime.platform_paths import docker_mount_path
from booley.runtime.session_errors import SessionError

# The command that keeps the container alive. `booley session up` runs the
# Sandbox detached with no foreground IDE server, so the container needs a
# process that never exits or `docker run -d` would return an
# immediately-exited container.
KEEPALIVE_CMD = ("sleep", "infinity")

# Shell used to run the devcontainer lifecycle hooks. They are `;`-joined shell
# strings (see devcontainer.build_devcontainer_spec), not argv, so they need one.
_HOOK_SHELL = ("bash", "-lc")

LOCAL_ENV_RE = re.compile(r"\$\{localEnv:([^}:]+)\}")


def _local_env(name: str) -> str:
    """Resolve one ``${localEnv:NAME}``; a stored credential backs its own var.

    Works for Codex's ``OPENAI_API_KEY`` (Claude has no stored host credential).
    """
    value = os.environ.get(name, "")
    if not value:
        credential = auth_token.credential_for_env_var(name)
        if credential is not None:
            value = auth_token.resolve_token(credential.app) or ""
    return value


def substitute(value: str, workspace: Path) -> str:
    """Resolve the devcontainer variables Booley's own spec uses.

    ``booley session up`` resolves these at container-create time. Only the
    three forms :mod:`devcontainer` emits are handled — an unknown ``${...}``
    is left alone rather than silently blanked, so a spec using a variable this
    function does not model fails loudly at ``docker run`` instead of quietly
    mounting the wrong path.

    ``${localEnv:VAR}`` resolves to the empty string when unset. When
    ``OPENAI_API_KEY`` is not exported, a Codex API key stored by
    ``booley auth --cli codex`` resolves instead.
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
        return sandbox_spec.spec_cli_policies(spec)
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
    recorded = AGENT_CLIS_ENV in (spec.get("remoteEnv") or {})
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
                "environment; export it and retry"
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

    Translates the generated ``devcontainer.json`` fields into ``docker run``:
    ``workspaceMount`` + ``mounts`` -> ``--mount`` (used over ``-v`` because a
    Windows source path contains a colon, which ``-v`` would mis-split),
    ``remoteEnv`` -> ``-e``, ``remoteUser`` -> ``--user``, ``workspaceFolder`` ->
    ``--workdir``, and ``runArgs`` verbatim (that is where the network, label,
    and hardening flags live). ``customizations``/``shutdownAction`` have no
    ``docker run`` analog and are ignored.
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
    sees exactly what ``docker run --user/-e`` established, plus *env* for this run.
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
        # A shell would set PWD; without one, Claude's checkout header would stay unexpanded.
        argv += ["-e", f"PWD={cwd}", "--workdir", cwd]
    return [*argv, "-i", name, *command]


_SECRET_ENV_KEYS_UPPER = frozenset(
    key.upper() for key in (*auth_token.CREDENTIAL_ENV_KEYS, *gateway.GATEWAY_ENV_KEYS)
)
_MEMORY_RE = re.compile(r"([1-9][0-9]*)([bBkKmMgG]?)")
_MEMORY_MULTIPLIERS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def _is_secret_env_key(key: str) -> bool:
    return key.upper() in _SECRET_ENV_KEYS_UPPER or key.upper().startswith("BOOLEY_GATEWAY_")


def _normalize_security_opt(option: str) -> str:
    return "no-new-privileges:true" if option == "no-new-privileges" else option


def _is_forbidden_network(network: str) -> bool:
    return network.lower() == "host" or network.lower().startswith("container:")


def _has_mandatory_hardening(spec: sandbox_spec.SandboxSpec) -> bool:
    return (
        spec.init is True
        and spec.cap_drop == ("ALL",)
        and tuple(_normalize_security_opt(o) for o in spec.security_opt)
        == ("no-new-privileges:true",)
        and not any(_is_forbidden_network(net) for net in spec.networks)
    )


def allowed_credential_keys_for_spec(spec: sandbox_spec.SandboxSpec) -> frozenset[str]:
    """Credential env keys *spec* may forward, derived from ``spec.cli_policies``."""
    return frozenset().union(
        *(auth_token.allowed_credential_keys(cli, pol) for cli, pol in spec.cli_policies.items())
    )


def _spec_gateway_keys(spec: sandbox_spec.SandboxSpec) -> tuple[str, ...]:
    gw_keys = tuple(k for k in spec.forwarded_env_keys if k.upper().startswith("BOOLEY_GATEWAY_"))
    if spec.cli_policies.get("codex") != gateway.GATEWAY_AUTH:
        if gw_keys:
            raise SessionError("credential environment violates Sandbox policy")
        return ()
    token_keys = {gateway.GATEWAY_TOKEN_ENV, gateway.GATEWAY_TOKEN_COMMAND_ENV}
    if (
        gateway.GATEWAY_URL_ENV not in gw_keys
        or len(set(gw_keys) & token_keys) != 1
        or not set(gw_keys).issubset(gateway.GATEWAY_FORWARDED_ENV)
    ):
        raise SessionError("credential environment violates Sandbox policy")
    return gw_keys


def _validate_spec_forwarded_keys(spec: sandbox_spec.SandboxSpec) -> tuple[str, ...]:
    gateway_keys = _spec_gateway_keys(spec)
    allowed = allowed_credential_keys_for_spec(spec) | frozenset(gateway_keys)
    if any(key not in allowed for key in spec.forwarded_env_keys):
        raise SessionError("credential environment violates Sandbox policy")
    return gateway_keys


def require_forwarded_gateway_for_spec(
    spec: sandbox_spec.SandboxSpec, *, environ: Mapping[str, str] | None = None
) -> None:
    """Refuse a ``codex=gateway`` *spec* whose gateway settings *environ* cannot supply."""
    keys = _spec_gateway_keys(spec)
    if not keys:
        return
    env = os.environ if environ is None else environ
    for key in keys:
        if not (env.get(key) or "").strip():
            raise SessionError(
                f"the Sandbox routes Codex through the gateway but {key} is not set in this "
                "environment; export it and retry"
            )
    try:
        gateway.gateway_forwarded_keys(env)
    except gateway.GatewayConfigError as exc:
        raise SessionError(str(exc)) from exc


def _resolve_spec_forwarded_value(key: str, environ: Mapping[str, str] | None = None) -> str:
    raw = (os.environ if environ is None else environ).get(key, "")
    if raw.strip():
        return raw
    credential = auth_token.credential_for_env_var(key)
    if credential is None:
        return ""
    reader = auth_token.resolve_token if environ is None else auth_token.read_stored_token
    return reader(credential.app) or ""


def _primary_api_key_required(spec: sandbox_spec.SandboxSpec) -> str | None:
    policy = spec.cli_policies.get(spec.agent_app) or spec.env.get("BOOLEY_PRIMARY_AUTH")
    return auth_token.API_KEY_ENV.get(spec.agent_app) if policy == "api_key" else None


def _validate_spec_mounts(spec: sandbox_spec.SandboxSpec) -> None:
    seen_targets: set[str] = set()
    for m in (*spec.bind_mounts, *spec.volume_mounts):
        if any(not v or any(c in ',"' or ord(c) < 32 for c in v) for v in (m.source, m.target)):
            raise SessionError("mount source or target contains forbidden characters")
        target = posixpath.normpath(m.target)
        if target in seen_targets:
            raise SessionError(f"duplicate mount target: {m.target}")
        seen_targets.add(target)
    if any(_canonical_bind_source(bind.source) is None for bind in spec.bind_mounts):
        raise SessionError("bind mount source must be an absolute host path")


def _memory_bytes(value: str) -> int | None:
    match = _MEMORY_RE.fullmatch(value)
    return None if match is None else int(match[1]) * _MEMORY_MULTIPLIERS[match[2].lower()]


def _exact_int(value: object) -> int | None:
    try:
        return boundary.require_int(value)
    except boundary.BoundaryError:
        return None


def _canonical_bind_source(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    rooted = (
        len(raw) >= 3
        and raw[0].isascii()
        and raw[0].isalpha()
        and raw[1] == ":"
        and raw[2] in "/\\"
    )
    valid = (
        raw.startswith(("/", "\\\\")) or rooted
        if platform_paths.IS_WINDOWS
        else raw.startswith("/")
    )
    if not valid:
        return None
    try:
        host_path = platform_paths.host_path_from_docker_mount(raw)
        return None if host_path is None else docker_mount_path(host_path.resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        return None


def _append_spec_mounts_and_env(argv: DockerRunArgv, spec: sandbox_spec.SandboxSpec) -> None:
    for bind in spec.bind_mounts:
        suffix = ",readonly" if bind.readonly else ""
        argv += ["--mount", f"source={bind.source},target={bind.target},type=bind{suffix}"]
    for volume in spec.volume_mounts:
        argv += ["--mount", f"source={volume.source},target={volume.target},type=volume"]
    for key, value in sorted(spec.env.items()):
        argv += ["-e", f"{key}={value}"]
    for key in spec.forwarded_env_keys:
        argv.environment[key] = _resolve_spec_forwarded_value(key)
        argv += ["-e", key]
    required_key = _primary_api_key_required(spec)
    if required_key and (
        required_key not in spec.forwarded_env_keys
        or not argv.environment.get(required_key, "").strip()
    ):
        raise SessionError(
            "API-key policy requires the launching process credential; refresh the Sandbox"
        )


def docker_run_argv_from_spec(spec: sandbox_spec.SandboxSpec, name: str) -> DockerRunArgv:
    """Serialize a typed :class:`SandboxSpec` directly into ``docker run`` argv."""
    if not name or not name.strip() or not spec.image.strip() or spec.image.startswith("-"):
        raise SessionError("container name or image reference is invalid")
    if not _has_mandatory_hardening(spec):
        raise SessionError("SandboxSpec weakens mandatory container hardening")
    _validate_spec_mounts(spec)
    for label, limit in (("memory", spec.memory), ("memory_swap", spec.memory_swap)):
        if limit and _memory_bytes(limit) is None:
            raise SessionError(f"invalid {label} limit: {limit!r}")
    if any(_is_secret_env_key(key) for key in spec.env):
        raise SessionError("credential environment violates Sandbox policy")
    _validate_spec_forwarded_keys(spec)
    require_forwarded_gateway_for_spec(spec)

    argv = DockerRunArgv(["docker", "run", "-d", "--name", name], dict(os.environ))
    _append_spec_mounts_and_env(argv, spec)
    argv += ["--user", spec.remote_user, "--workdir", spec.workspace_folder, "--init"]
    argv += [arg for net in spec.networks for arg in ("--network", net)]
    argv += [arg for k, v in sorted(spec.labels.items()) for arg in ("--label", f"{k}={v}")]
    argv += [arg for cap in spec.cap_drop for arg in ("--cap-drop", cap)]
    argv += [arg for opt in spec.security_opt for arg in ("--security-opt", opt)]
    argv += ["--pids-limit", str(spec.pids_limit)]
    if spec.memory:
        argv += ["--memory", spec.memory]
    if spec.memory_swap:
        argv += ["--memory-swap", spec.memory_swap]
    return DockerRunArgv([*argv, spec.image, *KEEPALIVE_CMD], argv.environment)


def _spec_identity_matches(
    state: Mapping[str, Any],
    config: Mapping[str, Any],
    spec: sandbox_spec.SandboxSpec,
    *,
    image_id: str,
    expected_id: str | None,
) -> bool:
    run_state = state.get("State")
    if expected_id is not None and (
        not expected_id
        or state.get("Id") != expected_id
        or not isinstance(run_state, Mapping)
        or run_state.get("Running") is not True
    ):
        return False
    labels = config.get("Labels")
    labels_ok = not spec.labels or (
        isinstance(labels, Mapping) and all(labels.get(k) == v for k, v in spec.labels.items())
    )
    return (
        bool(image_id)
        and state.get("Image") == image_id
        and config.get("Image") == spec.image
        and config.get("User") == spec.remote_user
        and config.get("WorkingDir") == spec.workspace_folder
        and labels_ok
    )


def _spec_hardening_matches(
    config: Mapping[str, Any], host: Mapping[str, Any], spec: sandbox_spec.SandboxSpec
) -> bool:
    security = host.get("SecurityOpt")
    net_mode = host.get("NetworkMode")
    return (
        _has_mandatory_hardening(spec)
        and host.get("Init") is True
        and host.get("CapAdd") in (None, [])
        and host.get("CapDrop") == list(spec.cap_drop)
        and host.get("Privileged") is False
        and host.get("PidMode") in (None, "")
        and host.get("IpcMode") in (None, "", "private")
        and host.get("UsernsMode") in (None, "", "private")
        and host.get("UTSMode") in (None, "")
        and (
            net_mode is None or (isinstance(net_mode, str) and not _is_forbidden_network(net_mode))
        )
        and host.get("Devices") in (None, [])
        and host.get("DeviceRequests") in (None, [])
        and host.get("PortBindings") in (None, {})
        and host.get("PublishAllPorts") is False
        and config.get("ExposedPorts") in (None, {})
        and boundary.is_str_list(security)
        and [_normalize_security_opt(opt) for opt in security]
        == [_normalize_security_opt(opt) for opt in spec.security_opt]
        and _exact_int(host.get("PidsLimit")) == spec.pids_limit
    )


def _spec_memory_limits_match(
    host: Mapping[str, Any],
    spec: sandbox_spec.SandboxSpec,
    *,
    swap_limit_supported: Callable[[], bool] | None,
) -> bool:
    expected_memory = 0 if not spec.memory else _memory_bytes(spec.memory)
    if expected_memory is None or _exact_int(host.get("Memory")) != expected_memory:
        return False
    if not spec.memory_swap:
        return True
    expected_swap = _memory_bytes(spec.memory_swap)
    actual_swap = _exact_int(host.get("MemorySwap"))
    if expected_swap is None or actual_swap is None:
        return False
    return actual_swap == expected_swap or (
        actual_swap == -1 and swap_limit_supported is not None and swap_limit_supported() is False
    )


def _one_mount_matches(item: Mapping[str, Any], source: str, kind: str, writable: bool) -> bool:
    if item.get("Type") != kind or item.get("RW") is not writable:
        return False
    if kind != "bind":
        return item.get("Name") == source
    obs_src = _canonical_bind_source(item.get("Source"))
    exp_src = _canonical_bind_source(source)
    return obs_src is not None and exp_src is not None and obs_src == exp_src


def _spec_mounts_match(raw: object, spec: sandbox_spec.SandboxSpec) -> bool:
    try:
        _validate_spec_mounts(spec)
    except SessionError:
        return False
    if not isinstance(raw, list) or any(not isinstance(item, Mapping) for item in raw):
        return False
    expected: dict[str, tuple[str, str, bool]] = {
        m.target: (m.source, "bind", not m.readonly) for m in spec.bind_mounts
    } | {m.target: (m.source, "volume", True) for m in spec.volume_mounts}
    observed: dict[str, Mapping[str, Any]] = {}
    for item in raw:
        dest = item.get("Destination")
        if not isinstance(dest, str) or dest in observed:
            return False
        observed[dest] = item
    return set(observed) == set(expected) and all(
        _one_mount_matches(observed[target], *spec_entry)
        for target, spec_entry in expected.items()
    )


def _parse_container_env(raw: object) -> dict[str, str] | None:
    if raw is None:
        return {}
    if not isinstance(raw, list):
        return None
    parsed: dict[str, str] = {}
    for entry in raw:
        if not isinstance(entry, str) or "=" not in entry:
            return None
        key, value = entry.split("=", 1)
        parsed[key] = value
    return parsed


def _forwarded_value_matches(
    key: str,
    actual: Mapping[str, str],
    gateway_keys: frozenset[str],
    environ: Mapping[str, str] | None,
) -> bool:
    if key in gateway_keys:
        env = os.environ if environ is None else environ
        return actual.get(key) == env.get(key)
    expected_val = _resolve_spec_forwarded_value(key, environ)
    return not expected_val or actual.get(key) == expected_val


def _spec_environment_matches(
    config: Mapping[str, Any],
    spec: sandbox_spec.SandboxSpec,
    *,
    environ: Mapping[str, str] | None,
    require_gateway: bool,
) -> bool:
    try:
        gateway_keys = frozenset(_validate_spec_forwarded_keys(spec))
        if require_gateway:
            require_forwarded_gateway_for_spec(spec, environ=environ)
        else:
            gateway_keys = frozenset()  # compare only the ones this process exports
    except SessionError:
        return False
    required_key = _primary_api_key_required(spec)
    actual = _parse_container_env(config.get("Env"))
    if actual is None or any(actual.get(k) != v for k, v in spec.env.items()):
        return False
    if any(_is_secret_env_key(k) and k not in spec.forwarded_env_keys for k in actual):
        return False
    if required_key and (
        required_key not in spec.forwarded_env_keys or not (actual.get(required_key) or "").strip()
    ):
        return False
    return all(
        _forwarded_value_matches(key, actual, gateway_keys, environ)
        for key in spec.forwarded_env_keys
    )


def container_matches_sandbox_spec(
    state: Mapping[str, Any],
    spec: sandbox_spec.SandboxSpec,
    *,
    image_id: str,
    expected_id: str | None = None,
    environ: Mapping[str, str] | None = None,
    swap_limit_supported: Callable[[], bool] | None = None,
    require_gateway: bool = True,
) -> bool:
    """True when inspected container *state* matches *spec* on every security and runtime axis.

    A read-only diagnosis clears *require_gateway*: its shell need not export the gateway
    variables, so an unexported one is not compared.
    """
    if not isinstance(state, Mapping):
        return False
    config, host, net_settings = (
        state.get("Config"),
        state.get("HostConfig"),
        state.get("NetworkSettings"),
    )
    networks = net_settings.get("Networks") if isinstance(net_settings, Mapping) else None
    if not (
        isinstance(config, Mapping) and isinstance(host, Mapping) and isinstance(networks, Mapping)
    ):
        return False
    return (
        _spec_identity_matches(state, config, spec, image_id=image_id, expected_id=expected_id)
        and _spec_hardening_matches(config, host, spec)
        and _spec_memory_limits_match(host, spec, swap_limit_supported=swap_limit_supported)
        and set(networks) == set(spec.networks)
        and _spec_mounts_match(state.get("Mounts"), spec)
        and _spec_environment_matches(
            config, spec, environ=environ, require_gateway=require_gateway
        )
    )
