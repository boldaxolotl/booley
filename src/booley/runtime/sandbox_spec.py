"""Typed SandboxSpec, canonical JSON codec, deterministic digest, and shared Sandbox constants."""

from __future__ import annotations

import difflib
import hashlib
import itertools
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, TypeVar

from booley.config.agent import (
    AGENT_CLIS,
    AGENT_CLIS_ENV,
    DEFAULT_AUTH,
    VALID_AUTH_MODES,
    decode_cli_policies,
    env_auth_mode,
)
from booley.config.gateway import GATEWAY_AUTH, GATEWAY_ENV_KEYS, VISITOR_AUTH
from booley.core import docker_cli, sandbox_layout
from booley.core.boundary import (
    BoundaryError,
    require_bool_value,
    require_dict,
    require_int,
    require_list,
    require_str_value,
)
from booley.core.credential_mask import mask_credentials
from booley.core.egress_modes import EGRESS_MODES
from booley.core.private_store import PrivateStore, ProjectStore
from booley.core.project_identity import project_name_id
from booley.core.sandbox_layout import T3_BASE_DIR
from booley.core.user_paths import config_dir
from booley.runtime import auth_token

APP_CLAUDE = "claude"
APP_CODEX = "codex"
APP_NONE = "none"
SUPPORTED_APPS = (APP_CLAUDE, APP_CODEX, APP_NONE)

# The Sandbox attaches to this --internal network; the dual-homed ``booley-proxy``
# is its sole egress path. Versioned because the original ``booley-egress`` used
# Docker's default internal-bridge gateway, which remained reachable from Sandboxes;
# a distinct name lets ``booley init`` migrate without disrupting a running Session.
EGRESS_NETWORK = "booley-egress-v2"
PROXY_HOST = "booley-proxy"
PROXY_PORT = 8080
PROXY_URL = f"http://{PROXY_HOST}:{PROXY_PORT}"
# User-defined routed network for ``[sandbox] egress = "unproxied"`` so it can sit
# next to the internal license network, which Docker's default ``bridge`` cannot.
UNPROXIED_NETWORK = "booley-unproxied-v1"

# Label the idle reaper matches to find/own Sandboxes.
INTERACTIVE_ROLE_LABEL = f"{docker_cli.ROLE_LABEL}=interactive"
# Fork-bomb ceiling (ADR 0028), not a tuning knob; hosts editor, agent, and EDA tools.
SESSION_PIDS_LIMIT = 4096
AGENT_HOME = "/home/agent"  # non-root ``agent`` user (see data/docker/Dockerfile.base)
# Workspace-relative basename of the Booley Directory; needed by mask_paths because
# ``.booley`` is visible through both ``/work/.booley`` and ``BOOLEY_DIR_TARGET``.
BOOLEY_DIR_BASENAME = ".booley"

# Per-app home-state dir persisted across container rebuilds via named Docker volume
# so plans, session transcripts, and todos survive writable-layer discard.
APP_STATE_DIR: Mapping[str, str] = MappingProxyType(
    {APP_CLAUDE: f"{AGENT_HOME}/.claude", APP_CODEX: f"{AGENT_HOME}/.codex"}
)

SPEC_DIGEST_ENV = "BOOLEY_SPEC_DIGEST"
SPEC_DIGEST_LABEL = "booley.spec-digest"
EDA_POLICY_LABEL = "booley.eda-policy"
EDA_INSTALLATION_LABEL = "booley.eda-installation"
LICENSE_PROFILE_LABEL = "booley.license-profile"
DERIVED_ISSUANCE_LABELS = frozenset(
    {SPEC_DIGEST_LABEL, EDA_POLICY_LABEL, EDA_INSTALLATION_LABEL, LICENSE_PROFILE_LABEL}
)

_FORBIDDEN_ENV_KEYS_UPPER = frozenset(
    key.upper() for key in (*auth_token.CREDENTIAL_ENV_KEYS, *GATEWAY_ENV_KEYS)
)
_GATEWAY_ENV_PREFIX = "BOOLEY_GATEWAY_"
_BIND_MOUNT_KEYS = frozenset({"source", "target", "readonly"})
_VOLUME_MOUNT_KEYS = frozenset({"source", "target"})

_MountT = TypeVar("_MountT", "BindMount", "VolumeMount")


def state_volume_name(
    app: str, project_id: str, policy: str = DEFAULT_AUTH, *, legacy: bool = False
) -> str | None:
    """Name of the persistent home-state volume for *app* and *project_id*, or ``None``."""
    if app not in APP_STATE_DIR:
        return None
    shared = policy == VISITOR_AUTH or (policy == "subscription" and not legacy)
    suffix = "" if shared else f"-{policy}"
    return f"booley-{app}-state-{project_id}{suffix}"


def t3_state_volume_name(project_id: str) -> str:
    """Name of T3 Code's state volume, without a policy suffix: it holds no CLI credential."""
    return f"booley-t3-state-{project_id}"


def t3_state_volume_mount(project_id: str) -> str:
    """The mount of T3 Code's state volume at its base directory."""
    return f"source={t3_state_volume_name(project_id)},target={T3_BASE_DIR},type=volume"


def state_volume_names(project_id: str) -> frozenset[str]:
    """Every state-volume name one Project can own: T3 Code's and each app's, per auth policy."""
    return frozenset(
        f"{base}{suffix}"
        for app in APP_STATE_DIR
        if (base := state_volume_name(app, project_id)) is not None
        for suffix in ("", "-subscription", "-api_key", "-gateway")
    ) | {t3_state_volume_name(project_id)}


def issued_spec_store(
    error_type: type[RuntimeError], repair: Callable[[Path, str], str]
) -> ProjectStore:
    """The host-private store of one issued Sandbox record per Project Root."""
    private = PrivateStore(
        config_dir() / "runtime" / "session-specs",
        config_dir().parent,
        "host-issued Sandbox spec",
        error_type,
    )
    return ProjectStore(private, repair)


def canonical_project_id(project_root: Path) -> str:
    """Stable collision-resistant identity for one canonical Project Root."""
    return project_name_id(str(project_root.resolve(strict=True)))


def session_container_name(workspace: Path) -> str:
    """Container name for *workspace*'s session (one per canonical Project).

    The identity resolves non-strictly: it equals :func:`canonical_project_id` for an
    existing directory, and for a deleted Project it still names the container
    ``session up`` created, so ``session down`` can stop it.
    """
    return f"booley-session-{project_name_id(str(workspace.resolve()))}"


def spec_agent_app(spec: dict) -> str | None:
    """The agent app a ``devcontainer.json`` configures, from ``remoteEnv.BOOLEY_AGENT_APP``.

    The in-container registrar reads it as the default app (it also registers the other
    CLIs of ``BOOLEY_AGENT_CLIS``). ``None`` when absent or malformed.
    """
    remote_env = spec.get("remoteEnv")
    app = remote_env.get("BOOLEY_AGENT_APP") if isinstance(remote_env, dict) else None
    return app if isinstance(app, str) else None


def spec_cli_policies(spec: dict) -> dict[str, str]:
    """The Agent CLIs a ``devcontainer.json`` allows, each with its recorded auth policy.

    Reads ``remoteEnv.BOOLEY_AGENT_CLIS``. A spec issued before that record existed
    allows its single ``BOOLEY_AGENT_APP`` under ``BOOLEY_PRIMARY_AUTH`` (``auto`` reads
    as the env-only ``visitor``); ``none`` allows no CLI. Raises ``ValueError`` when the
    record is malformed or records the retired ``auto`` policy.
    """
    remote = spec.get("remoteEnv")
    remote = remote if isinstance(remote, dict) else {}
    raw = remote.get(AGENT_CLIS_ENV)
    if isinstance(raw, str):
        return decode_cli_policies(raw)
    app = spec_agent_app(spec)
    if app is not None and app in APP_STATE_DIR:
        hand_off = env_auth_mode(str(remote.get("BOOLEY_PRIMARY_AUTH") or ""))
        return {app: hand_off or VISITOR_AUTH}
    return {}


def mask_paths_error(value: object) -> str | None:
    """Validation error for a ``[sandbox].mask_paths`` value, or ``None``.

    Only workspace-relative POSIX subpaths are accepted: an absolute path or ``..``
    segment would turn a privacy knob into a container-layout editor. Masking
    ``.booley`` itself is rejected because the session reads its config and worktrees
    through that mount — mask subtrees of it instead.
    """
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return "[sandbox].mask_paths must be a list of strings"
    bad: list[str] = []
    whole_booley_dir: list[str] = []
    for v in value:
        # PurePosixPath normalizes "." and duplicate/trailing slashes ("." -> ()).
        parts = PurePosixPath(v).parts
        if (
            not parts
            or PurePosixPath(v).is_absolute()
            or "\\" in v  # POSIX-only; a Windows path is a mistake
            or ".." in parts
        ):
            bad.append(v)
        elif parts == (BOOLEY_DIR_BASENAME,):
            whole_booley_dir.append(v)
    if bad:
        return (
            "[sandbox].mask_paths entries must be workspace-relative POSIX "
            "paths with no '..' segments: " + ", ".join(repr(v) for v in bad)
        )
    if whole_booley_dir:
        return (
            f"[sandbox].mask_paths must not mask {BOOLEY_DIR_BASENAME!r} "
            "itself — the session reads its config through that mount; mask "
            f"subtrees (e.g. {BOOLEY_DIR_BASENAME}/private) instead"
        )
    return None


def spec_name(clis: Sequence[str], app: str) -> str:
    """The spec name: ``Booley Interactive (<app>)``, or the allowed set when several CLIs."""
    return f"Booley Interactive ({', '.join(clis) if len(clis) > 1 else app})"


def _require_exact_keys(data: Mapping[str, Any], expected: frozenset[str], *, field: str) -> None:
    keys = frozenset(data.keys())
    if keys != expected:
        missing = sorted(expected - keys)
        extra = sorted(keys - expected, key=repr)
        raise BoundaryError(f"{field} key mismatch (missing={missing}, extra={extra})")


def _require_tuple(value: object, *, field: str) -> tuple[object, ...]:
    if not isinstance(value, tuple):
        raise BoundaryError(f"{field} must be a tuple, got {type(value).__name__}")
    return value


def _validate_key_str(key: object, *, field: str) -> str:
    if not isinstance(key, str):
        raise BoundaryError(f"{field} must be a string, got {type(key).__name__}")
    if not key or "=" in key or "\x00" in key:
        raise BoundaryError(f"{field} must be non-empty without '=' or NUL bytes")
    return key


def _reject_forbidden_env_keys(keys: Collection[str]) -> None:
    forbidden = sorted(
        key
        for key in keys
        if key.upper() in _FORBIDDEN_ENV_KEYS_UPPER or key.upper().startswith(_GATEWAY_ENV_PREFIX)
    )
    if forbidden:
        raise BoundaryError(
            "literal env must not contain secret credential or gateway keys: "
            + ", ".join(forbidden)
        )


def _validate_env(raw: object) -> Mapping[str, str]:
    data = require_dict(raw, field="env")
    validated_keys = [_validate_key_str(key, field="env key") for key in data]
    _reject_forbidden_env_keys(validated_keys)
    clean: dict[str, str] = {}
    for key, value in zip(validated_keys, data.values(), strict=True):
        if not isinstance(value, str):
            raise BoundaryError(f"env[{key!r}] must be a string, got {type(value).__name__}")
        if "\x00" in value:
            raise BoundaryError(f"env[{key!r}] must not contain NUL bytes")
        clean[key] = value
    return MappingProxyType(clean)


def _validate_labels(raw: object) -> Mapping[str, str]:
    data = require_dict(raw, field="labels")
    clean: dict[str, str] = {}
    for raw_key, value in data.items():
        key = _validate_key_str(raw_key, field="label key")
        if not isinstance(value, str) or "\x00" in value:
            raise BoundaryError(f"labels[{key!r}] must be a string without NUL bytes")
        clean[key] = value
    return MappingProxyType(clean)


def _validate_cli_policies(raw: object) -> Mapping[str, str]:
    data = require_dict(raw, field="cli_policies")
    clean: dict[str, str] = {}
    for cli, policy in data.items():
        if not isinstance(cli, str) or cli not in AGENT_CLIS:
            raise BoundaryError(f"unsupported CLI in cli_policies: {cli!r}")
        gateway_codex = cli == APP_CODEX and policy == GATEWAY_AUTH
        if not isinstance(policy, str) or not (policy in VALID_AUTH_MODES or gateway_codex):
            raise BoundaryError(f"unsupported auth policy {policy!r} for CLI {cli!r}")
        clean[cli] = policy
    return MappingProxyType(clean)


def _validate_str_tuple(
    value: object, *, field: str, unique: bool = False, disallow: frozenset[str] = frozenset()
) -> tuple[str, ...]:
    items = tuple(
        require_str_value(item, field=field) for item in _require_tuple(value, field=field)
    )
    if unique and len(set(items)) != len(items):
        raise BoundaryError(f"{field} must not contain duplicates")
    if disallow and any(item in disallow for item in items):
        raise BoundaryError(f"{field} must not repeat primary network")
    return items


def _validate_forwarded_env_keys(value: object, env_keys: Collection[str]) -> tuple[str, ...]:
    keys = tuple(
        _validate_key_str(item, field="forwarded_env_keys")
        for item in _require_tuple(value, field="forwarded_env_keys")
    )
    if len(set(keys)) != len(keys):
        raise BoundaryError("forwarded_env_keys must not contain duplicates")
    overlap = sorted(set(keys) & set(env_keys))
    if overlap:
        raise BoundaryError(
            "forwarded_env_keys must not overlap literal env: " + ", ".join(overlap)
        )
    return keys


def _validate_mounts(
    value: object, mount_type: type[_MountT], *, field: str
) -> tuple[_MountT, ...]:
    raw_items = _require_tuple(value, field=field)
    mounts: list[_MountT] = []
    for item in raw_items:
        if not isinstance(item, mount_type):
            raise BoundaryError(
                f"{field} items must be {mount_type.__name__}, got {type(item).__name__}"
            )
        mounts.append(item)
    return tuple(mounts)


@dataclass(frozen=True, slots=True)
class BindMount:
    """Immutable host-to-container bind mount specification."""

    source: str
    target: str
    readonly: bool = False

    def __post_init__(self) -> None:
        require_str_value(self.source, field="BindMount.source")
        require_str_value(self.target, field="BindMount.target")
        require_bool_value(self.readonly, field="BindMount.readonly")

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "target": self.target, "readonly": self.readonly}

    @classmethod
    def from_dict(cls, raw: object) -> BindMount:
        data = require_dict(raw, field="BindMount")
        _require_exact_keys(data, _BIND_MOUNT_KEYS, field="BindMount")
        return cls(source=data["source"], target=data["target"], readonly=data["readonly"])


@dataclass(frozen=True, slots=True)
class VolumeMount:
    """Immutable Docker named-volume mount specification."""

    source: str
    target: str

    def __post_init__(self) -> None:
        require_str_value(self.source, field="VolumeMount.source")
        require_str_value(self.target, field="VolumeMount.target")

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "target": self.target}

    @classmethod
    def from_dict(cls, raw: object) -> VolumeMount:
        data = require_dict(raw, field="VolumeMount")
        _require_exact_keys(data, _VOLUME_MOUNT_KEYS, field="VolumeMount")
        return cls(source=data["source"], target=data["target"])


@dataclass(frozen=True, slots=True, eq=False)
class SandboxSpec:
    """Immutable, typed Sandbox runtime specification."""

    image: str
    workspace_folder: str = sandbox_layout.WORK_DIR
    remote_user: str = "agent"
    agent_app: str = APP_NONE
    cli_policies: Mapping[str, str] = field(default_factory=dict)
    network: str = EGRESS_NETWORK
    extra_networks: tuple[str, ...] = ()
    egress: str = "proxy"
    memory: str = ""
    memory_swap: str = ""
    pids_limit: int = SESSION_PIDS_LIMIT
    init: bool = True
    cap_drop: tuple[str, ...] = ("ALL",)
    security_opt: tuple[str, ...] = ("no-new-privileges:true",)
    bind_mounts: tuple[BindMount, ...] = ()
    volume_mounts: tuple[VolumeMount, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    forwarded_env_keys: tuple[str, ...] = ()
    labels: Mapping[str, str] = field(default_factory=dict)
    post_create_command: str = ""
    post_start_command: str = ""

    @property
    def networks(self) -> tuple[str, ...]:
        """Primary network followed by any additional networks (e.g. license relay)."""
        return (self.network, *self.extra_networks)

    def __post_init__(self) -> None:
        require_str_value(self.image, field="image")
        require_str_value(self.workspace_folder, field="workspace_folder")
        require_str_value(self.remote_user, field="remote_user")
        require_str_value(self.network, field="network")
        require_str_value(self.memory, field="memory", allow_empty=True)
        require_str_value(self.memory_swap, field="memory_swap", allow_empty=True)
        require_str_value(self.post_create_command, field="post_create_command", allow_empty=True)
        require_str_value(self.post_start_command, field="post_start_command", allow_empty=True)
        if self.memory_swap and not self.memory:
            raise BoundaryError("memory_swap requires memory to be set")
        if self.agent_app not in SUPPORTED_APPS:
            raise BoundaryError(
                f"agent_app must be one of {SUPPORTED_APPS}, got {self.agent_app!r}"
            )
        if self.egress not in EGRESS_MODES:
            raise BoundaryError(f"egress must be one of {EGRESS_MODES}, got {self.egress!r}")
        if require_int(self.pids_limit, field="pids_limit") < 1:
            raise BoundaryError(f"pids_limit must be >= 1, got {self.pids_limit!r}")
        require_bool_value(self.init, field="init")

        _validate_str_tuple(
            self.extra_networks,
            field="extra_networks",
            unique=True,
            disallow=frozenset({self.network}),
        )
        _validate_str_tuple(self.cap_drop, field="cap_drop")
        _validate_str_tuple(self.security_opt, field="security_opt")
        _validate_mounts(self.bind_mounts, BindMount, field="bind_mounts")
        _validate_mounts(self.volume_mounts, VolumeMount, field="volume_mounts")

        frozen_cli = _validate_cli_policies(self.cli_policies)
        frozen_env = _validate_env(self.env)
        _validate_forwarded_env_keys(self.forwarded_env_keys, frozen_env)
        frozen_labels = _validate_labels(self.labels)

        object.__setattr__(self, "cli_policies", frozen_cli)
        object.__setattr__(self, "env", frozen_env)
        object.__setattr__(self, "labels", frozen_labels)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SandboxSpec):
            return NotImplemented
        return all(
            getattr(self, name) == getattr(other, name) for name in _SPEC_FIELD_ORDER
        ) and tuple(self.cli_policies.items()) == tuple(other.cli_policies.items())

    def __hash__(self) -> int:
        return hash(
            (
                *(
                    getattr(self, name)
                    for name in _SPEC_FIELD_ORDER
                    if name not in ("cli_policies", "env", "labels")
                ),
                tuple(self.cli_policies.items()),
                tuple(sorted(self.env.items())),
                tuple(sorted(self.labels.items())),
            )
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a canonical JSON-compatible dictionary."""
        return {
            "image": self.image,
            "workspace_folder": self.workspace_folder,
            "remote_user": self.remote_user,
            "agent_app": self.agent_app,
            "cli_policies": dict(self.cli_policies),
            "network": self.network,
            "extra_networks": list(self.extra_networks),
            "egress": self.egress,
            "memory": self.memory,
            "memory_swap": self.memory_swap,
            "pids_limit": self.pids_limit,
            "init": self.init,
            "cap_drop": list(self.cap_drop),
            "security_opt": list(self.security_opt),
            "bind_mounts": [mount.to_dict() for mount in self.bind_mounts],
            "volume_mounts": [mount.to_dict() for mount in self.volume_mounts],
            "env": dict(sorted(self.env.items())),
            "forwarded_env_keys": list(self.forwarded_env_keys),
            "labels": dict(sorted(self.labels.items())),
            "post_create_command": self.post_create_command,
            "post_start_command": self.post_start_command,
        }

    @classmethod
    def from_dict(cls, raw: object) -> SandboxSpec:
        """Deserialize strictly from a canonical dictionary."""
        data = require_dict(raw, field="SandboxSpec")
        _require_exact_keys(data, _SPEC_FIELD_NAMES, field="SandboxSpec")
        return cls(
            image=data["image"],
            workspace_folder=data["workspace_folder"],
            remote_user=data["remote_user"],
            agent_app=data["agent_app"],
            cli_policies=data["cli_policies"],
            network=data["network"],
            extra_networks=tuple(require_list(data["extra_networks"], field="extra_networks")),
            egress=data["egress"],
            memory=data["memory"],
            memory_swap=data["memory_swap"],
            pids_limit=data["pids_limit"],
            init=data["init"],
            cap_drop=tuple(require_list(data["cap_drop"], field="cap_drop")),
            security_opt=tuple(require_list(data["security_opt"], field="security_opt")),
            bind_mounts=tuple(
                BindMount.from_dict(item)
                for item in require_list(data["bind_mounts"], field="bind_mounts")
            ),
            volume_mounts=tuple(
                VolumeMount.from_dict(item)
                for item in require_list(data["volume_mounts"], field="volume_mounts")
            ),
            env=data["env"],
            forwarded_env_keys=tuple(
                require_list(data["forwarded_env_keys"], field="forwarded_env_keys")
            ),
            labels=data["labels"],
            post_create_command=data["post_create_command"],
            post_start_command=data["post_start_command"],
        )


_SPEC_FIELD_ORDER = tuple(item.name for item in fields(SandboxSpec))
_SPEC_FIELD_NAMES = frozenset(_SPEC_FIELD_ORDER)


def comparable(spec: SandboxSpec) -> SandboxSpec:
    """*spec* without what issuance derives from it: the digest variable and issuance labels."""
    return replace(
        spec,
        env={k: v for k, v in spec.env.items() if k != SPEC_DIGEST_ENV},
        labels={k: v for k, v in spec.labels.items() if k not in DERIVED_ISSUANCE_LABELS},
    )


def spec_digest(spec: SandboxSpec) -> str:
    """Deterministic SHA-256 hex digest excluding derived issuance labels and ``BOOLEY_SPEC_DIGEST``."""
    payload = comparable(spec).to_dict()
    payload["cli_policies"] = [[cli, policy] for cli, policy in spec.cli_policies.items()]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _mask_leaf(value: Any, *, mask: bool) -> Any:
    if mask and isinstance(value, str):
        return mask_credentials(value, to_end=True)
    if mask and isinstance(value, dict):
        return {k: _mask_leaf(v, mask=True) for k, v in value.items()}
    return value


def _flatten_spec_dict(data: Mapping[str, Any], *, mask: bool = False) -> list[str]:
    lines: list[str] = []
    for key in sorted(data):
        value = data[key]
        if isinstance(value, dict) and value:
            lines.extend(
                f"{key}.{k}: {json.dumps(_mask_leaf(v, mask=mask), sort_keys=True)}"
                for k, v in value.items()
            )
        elif isinstance(value, list) and value:
            lines.extend(
                f"{key}[]: {json.dumps(_mask_leaf(item, mask=mask), sort_keys=True)}"
                for item in value
            )
        else:
            lines.append(f"{key}: {json.dumps(_mask_leaf(value, mask=mask), sort_keys=True)}")
    return lines


def spec_differences(expected: SandboxSpec, actual: SandboxSpec) -> list[str]:
    """Structured field-level diff of two SandboxSpecs: ``-`` actual, ``+`` expected."""
    actual_dict, expected_dict = actual.to_dict(), expected.to_dict()
    old = _flatten_spec_dict(actual_dict)
    new = _flatten_spec_dict(expected_dict)
    masked = _flatten_spec_dict(actual_dict, mask=True) + _flatten_spec_dict(
        expected_dict, mask=True
    )
    shown = dict(zip(old + new, masked, strict=True))
    diff = difflib.unified_diff(old, new, n=0, lineterm="")
    return [
        line[0] + shown[line[1:]]
        for line in itertools.islice(diff, 2, None)
        if not line.startswith("@@")
    ]
