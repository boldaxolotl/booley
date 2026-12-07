"""Host issuance and full validation of immutable Sandbox specs."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any

from booley.audit.resource_policy import memory_swap_limit, parse_memory_limit
from booley.config.agent import AGENT_CLIS, SandboxConfig, parse_agent_section
from booley.config.eda import toml_error_line
from booley.config.flow_enablement import FlowConfigError, flow_enabled
from booley.config.gateway import (
    GATEWAY_AUTH,
    GATEWAY_FORWARDED_ENV,
    GATEWAY_TOKEN_COMMAND_ENV,
    GATEWAY_TOKEN_ENV,
    GATEWAY_URL_ENV,
    GatewayConfigError,
    gateway_forwarded_keys,
)
from booley.config.host_config import HostConfigError, load_host_policy
from booley.config.sandbox import project_sandbox_image
from booley.core import atomic_files, docker_cli
from booley.core.booley_layout import BooleyLayoutError, SymlinkedBooleyDirError
from booley.core.boundary import (
    BoundaryError,
    as_dict,
    as_str,
    as_str_list,
    require_dict,
    require_int,
    require_opt_str,
    require_str,
)
from booley.core.checkout_role import is_booley_qa_skill_path
from booley.core.config_paths import BooleyTomlError, resolve_toml
from booley.core.differences import format_differences
from booley.core.egress_modes import declared_egress
from booley.core.file_hash import file_sha256
from booley.core.private_store import PrivateStore, ProjectStore
from booley.core.project_identity import project_label_id
from booley.core.sandbox_layout import (
    DEVCONTAINER_TARGET,
    T3_BASE_DIR,
    T3_BASE_DIR_ENV,
    T3_POLICY_TARGET,
    devcontainer_path,
    t3_project_base_dir,
)
from booley.core.sharing_retry import open_with_sharing_retry, replace_file, unlink_file
from booley.core.timefmt import LOCAL_TIMEZONE_ENV, detect_host_timezone, is_iana_zone
from booley.core.user_paths import config_dir
from booley.eda.provisioning import authority
from booley.eda.provisioning import session_requirements as eda_requirements
from booley.eda.provisioning.policies.vivado import CONTAINER_TARGET
from booley.runtime import auth_token, host_docker, platform_paths, sandbox_spec
from booley.runtime.compiler_cache import COMPILER_CACHE_ROOT_ENV, ISSUED_COMPILER_CACHE_ROOT
from booley.runtime.images import DockerImageError, probe_docker_host_memory
from booley.runtime.incontainer_git_identity import (
    GitIdentity,
    GitIdentityError,
    git_identity_environment,
    load_git_identity,
)
from booley.runtime.mcp_config import DEVELOPER_AGENT_ENV
from booley.runtime.paths import skills_dir
from booley.runtime.platform_paths import docker_mount_path, host_path_from_docker_mount
from booley.runtime.session import devcontainer as dc
from booley.runtime.session.devcontainer import (
    BOOLEY_DIR_TARGET,
    INTERACTIVE_ROLE_LABEL,
    render_devcontainer_json,
)
from booley.runtime.session.private_store import session_store_repair
from booley.runtime.t3code_policy import narrowed_policy_with_status

_IS_WINDOWS = os.name == "nt"
STAMP_VERSION = 6
_ALLOWED_TOP_LEVEL_KEYS = frozenset(
    {
        "name",
        "image",
        "workspaceMount",
        "workspaceFolder",
        "remoteUser",
        "runArgs",
        "mounts",
        "remoteEnv",
        "containerEnv",
        "shutdownAction",
        "updateRemoteUserUID",
        "postCreateCommand",
        "postStartCommand",
        "initializeCommand",
    }
)
_ESCAPE_KEYS = frozenset({"dockerComposeFile", "service", "runServices", "workspaceFolder"})
_FIXED_REGISTRAR = "python -m booley.harness.incontainer_register"
_FIXED_GIT_IDENTITY = "python -m booley.runtime.incontainer_git_identity_cleanup"
_ACCEPTED_FIXED_START_TAILS = frozenset(
    {_FIXED_GIT_IDENTITY, f"{_FIXED_GIT_IDENTITY} && {_FIXED_REGISTRAR}"}
)
_SPEC_DIGEST_LABEL = "booley.spec-digest"
_EDA_POLICY_LABEL = "booley.eda-policy"
_EDA_INSTALLATION_LABEL = "booley.eda-installation"
_LICENSE_PROFILE_LABEL = "booley.license-profile"
# Outside ``_ISSUANCE_LABEL_PREFIXES`` so ``_spec_digest`` hashes it into ``spec_sha256``.
_T3_POLICY_DIGEST_LABEL = "io.booley.t3-policy-sha256"
_FIXED_RUN_ARGS = (
    "--init",
    "--network",
    host_docker.EGRESS_NETWORK,
    "--label",
    INTERACTIVE_ROLE_LABEL,
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges",
    "--pids-limit",
    "4096",
)
# Host ``[sandbox] egress = "unproxied"``: the routed network takes the slot.
_UNPROXIED_RUN_ARGS = tuple(
    host_docker.UNPROXIED_NETWORK if item == host_docker.EGRESS_NETWORK else item
    for item in _FIXED_RUN_ARGS
)
_AGENT_APPS = frozenset({"claude", "codex", "none"})
# Proxy environment: required and fixed under host egress "proxy", absent unproxied.
_PROXY_REMOTE_ENV = {
    "HTTP_PROXY": "http://booley-proxy:8080",
    "HTTPS_PROXY": "http://booley-proxy:8080",
    "http_proxy": "http://booley-proxy:8080",
    "https_proxy": "http://booley-proxy:8080",
    "NO_PROXY": "localhost,127.0.0.1",
}
_REQUIRED_REMOTE_ENV = frozenset(
    {DEVELOPER_AGENT_ENV, "BOOLEY_DIR", COMPILER_CACHE_ROOT_ENV, "BOOLEY_AGENT_APP"}
)
_ALLOWED_REMOTE_ENV = (
    _REQUIRED_REMOTE_ENV
    | set(_PROXY_REMOTE_ENV)
    | set(git_identity_environment(GitIdentity("Dev", "dev@localhost")))
    | {
        "ANTHROPIC_API_KEY",
        "BOOLEY_PRIMARY_AUTH",
        "BOOLEY_AGENT_CLIS",
        "BOOLEY_CREDENTIAL_SCHEMA",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        auth_token.WORKSPACE_ID_ENV,
        LOCAL_TIMEZONE_ENV,
    }
)
_FIXED_REMOTE_ENV = {
    DEVELOPER_AGENT_ENV: "1",
    "BOOLEY_DIR": BOOLEY_DIR_TARGET,
    COMPILER_CACHE_ROOT_ENV: ISSUED_COMPILER_CACHE_ROOT,
}


#: Issued container environment that names the pinned Sandbox Image for deep Doctor.
SANDBOX_IMAGE_ID_ENV = "BOOLEY_SANDBOX_IMAGE_ID"
NANGATE_PDK_TARGET = "/opt/pdk"


class RuntimeSpecError(RuntimeError):
    """A Sandbox spec is missing, drifted, or outside issued policy."""


class IssuanceUnavailableError(RuntimeSpecError):
    """The host cannot authenticate a predecessor for managed refresh."""


class HostPolicyError(RuntimeSpecError):
    """The host config.toml carrying the Sandbox Policy is invalid."""

    def __init__(self, error: HostConfigError) -> None:
        super().__init__(str(error))
        self.path = error.path


class ProjectConfigError(RuntimeSpecError):
    """The Project's booley.toml cannot be read or fails validation; refreshing cannot cure it."""

    def __init__(self, message: str, path: Path, line: int | None = None) -> None:
        super().__init__(message)
        self.path = path
        self.line = line

    @property
    def location(self) -> str:
        """The file, with its line when the parser reported one."""
        return f"{self.path} (line {self.line})" if self.line else str(self.path)


def _project_config_error(exc: Exception) -> ProjectConfigError | None:
    source = exc if isinstance(exc, BooleyTomlError) else exc.__cause__
    if isinstance(source, BooleyTomlError) and source.path is not None:
        return ProjectConfigError(str(exc), source.path, source.line)
    return None


class EgressDriftError(RuntimeSpecError):
    """A Sandbox spec was issued for the other host ``[sandbox] egress`` mode."""


@dataclass(frozen=True)
class Issuance:
    """Host-observed inputs covered by one exact spec digest."""

    version: int
    project_root: str
    spec_sha256: str
    image: str
    image_id: str
    keeper_image: str
    policy_revision: int
    installation: str | None
    license_profile: str | None
    wrapper_sha256: str | None
    relay_image_id: str | None
    validator_sha256: str
    file_sha256: str | None = None
    project_data_source: str | None = None
    project_data_layout: str = "legacy"


@dataclass(frozen=True, slots=True)
class _SessionSpecInputs:
    """Value-only host inputs supplied to a pure Runtime spec builder."""

    project_data_source: Path
    trusted_eda_mounts: tuple[tuple[str, str], ...]
    fixed_container_environment: tuple[tuple[str, str], ...]
    installation_name: str | None
    license_profile_name: str | None
    egress: str = "proxy"


class _Unset:
    pass


_UNSET = _Unset()


@dataclass(frozen=True, slots=True)
class IssuedSandboxSpec:
    """Validated host-issued Sandbox specification and its issuance metadata."""

    spec: sandbox_spec.SandboxSpec
    issuance: Issuance


@dataclass(frozen=True, slots=True)
class _PreparedSessionSpec:
    """Side-effect-free, pinned and sealed prospective Sandbox specification."""

    spec: dict[str, Any]
    digest: str
    inputs: _SessionSpecInputs
    prospective_issuance: Issuance
    t3_policy: bytes | None = None
    t3_policy_sha256: str | None = None
    t3_policy_file_sha256: str | None = None


def _read_spec_json(spec_path: Path) -> object:
    try:
        with open_with_sharing_retry(
            lambda: spec_path.open("r", encoding="utf-8"), spec_path
        ) as handle:
            return json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeSpecError(f"cannot read generated Sandbox spec: {exc}") from exc


def _run_arg_label(run_args: object, key: str) -> str | None:
    if not isinstance(run_args, list):
        return None
    prefix = f"{key}="
    matches = [
        run_args[i + 1].removeprefix(prefix)
        for i in range(len(run_args) - 1)
        if run_args[i] == "--label"
        and isinstance(run_args[i + 1], str)
        and run_args[i + 1].startswith(prefix)
    ]
    return matches[0] if len(matches) == 1 else None


def _authentication_differences(
    issuance: Issuance, project: Path, spec: dict[str, Any], spec_path: Path
) -> str | None:
    file_digest = _file_sha256(spec_path)
    disk_spec = _read_spec_json(spec_path)
    recorded: dict[str, object] = {
        "project_root": issuance.project_root,
        "file_sha256": issuance.file_sha256,
        "spec_sha256": issuance.spec_sha256,
        "spec_matches_file": True,
    }
    actual: dict[str, object] = {
        "project_root": str(project),
        "file_sha256": file_digest,
        "spec_sha256": _run_arg_label(spec.get("runArgs"), _SPEC_DIGEST_LABEL),
        "spec_matches_file": spec == disk_spec,
    }
    return format_differences(recorded, actual) if recorded != actual else None


def _issued_record_from_document(raw: object) -> IssuedSandboxSpec:
    try:
        values = require_dict(raw, field="host-issued spec stamp")
    except BoundaryError as exc:
        raise RuntimeSpecError(str(exc)) from exc
    if "sandbox_spec" not in values:
        raise RuntimeSpecError("host-issued spec stamp is missing sandbox_spec")
    issuance = issuance_from_document({k: v for k, v in values.items() if k != "sandbox_spec"})
    try:
        typed = sandbox_spec.SandboxSpec.from_dict(values["sandbox_spec"])
    except BoundaryError as exc:
        raise RuntimeSpecError(f"host-issued SandboxSpec is invalid: {exc}") from exc
    return IssuedSandboxSpec(typed, issuance)


def issuance_from_document(raw: object) -> Issuance:
    """Decode one complete persisted issuance using the stamp schema."""
    try:
        values = require_dict(raw, field="host-issued spec stamp")
    except BoundaryError as exc:
        raise RuntimeSpecError(str(exc)) from exc
    expected = {field.name for field in fields(Issuance)}
    if set(values) != expected:
        raise RuntimeSpecError("host-issued spec stamp has unexpected or missing fields")
    try:
        issuance = Issuance(
            version=require_int(values.get("version"), field="issuance version"),
            project_root=require_str(values, "project_root"),
            spec_sha256=require_str(values, "spec_sha256"),
            image=require_str(values, "image"),
            image_id=require_str(values, "image_id"),
            keeper_image=require_str(values, "keeper_image"),
            policy_revision=require_int(
                values.get("policy_revision"), field="issuance policy_revision"
            ),
            installation=require_opt_str(values, "installation"),
            license_profile=require_opt_str(values, "license_profile"),
            wrapper_sha256=require_opt_str(values, "wrapper_sha256"),
            relay_image_id=require_opt_str(values, "relay_image_id"),
            validator_sha256=require_str(values, "validator_sha256"),
            file_sha256=require_opt_str(values, "file_sha256"),
            project_data_source=require_opt_str(values, "project_data_source"),
            project_data_layout=require_str(values, "project_data_layout"),
        )
    except BoundaryError as exc:
        raise RuntimeSpecError(f"host-issued spec stamp is invalid: {exc}") from exc
    _validate_issuance_fields(issuance)
    return issuance


def _validate_issuance_fields(issuance: Issuance) -> None:
    digests = (issuance.spec_sha256, issuance.validator_sha256, issuance.file_sha256)
    if issuance.version != STAMP_VERSION:
        raise RuntimeSpecError("host-issued spec stamp has an unsupported version")
    if (
        not Path(issuance.project_root).is_absolute()
        or issuance.policy_revision < 0
        or any(value is None or re.fullmatch(r"[0-9a-f]{64}", value) is None for value in digests)
        or not issuance.image_id.startswith("sha256:")
        or re.fullmatch(r"booley-issued-[0-9a-f]{64}:session", issuance.keeper_image) is None
        or (
            issuance.wrapper_sha256 is not None
            and re.fullmatch(r"[0-9a-f]{64}", issuance.wrapper_sha256) is None
        )
        or (
            issuance.relay_image_id is not None
            and re.fullmatch(r"sha256:[0-9a-f]{64}", issuance.relay_image_id) is None
        )
        or issuance.project_data_source is None
        or issuance.project_data_layout not in {"legacy", "canonical-alias"}
    ):
        raise RuntimeSpecError("host-issued spec stamp contains invalid field types or values")


def stamp_path(project_root: Path) -> Path:
    """Private host path keyed by exact canonical Project identity."""
    return stamp_path_for_identity(str(project_root.resolve()))


def stamp_path_for_identity(project_root: str) -> Path:
    """Private host path for an already-canonical persisted Project identity."""
    return stamp_store().path(project_root)


def invalidate_project(project_root: str) -> None:
    """Remove the host-issued stamp for an already-canonical Project identity."""
    # Withdrawal also removes a stamp named by the pre-normalisation Windows
    # rule: removal is not migration, and it must not outlive a revoked Project.
    for path in stamp_store().paths(project_root):
        unlink_file(path, missing_ok=True)
    with contextlib.suppress(RuntimeSpecError, OSError):
        prune_orphan_t3_policies()


def stamp_store() -> ProjectStore:
    """The per-Project issuance stamps; Doctor scans it read-only."""
    private = PrivateStore(
        config_dir() / "runtime" / "session-specs",
        config_dir().parent,
        "host-issued Sandbox spec",
        RuntimeSpecError,
    )
    return ProjectStore(private, session_store_repair)


def t3_policy_store() -> PrivateStore:
    """Host-owned 0700 directory holding immutable 0644 T3 Code policy artifacts."""
    return PrivateStore(
        config_dir() / "t3code-policies", config_dir().parent, "T3 Code policy", RuntimeSpecError
    )


def t3_policy_file(policy_sha256: str) -> Path:
    """Path of one immutable digest-addressed T3 Code policy file."""
    if re.fullmatch(r"[0-9a-f]{64}", policy_sha256) is None:
        raise RuntimeSpecError("T3 Code policy digest must be a 64-hex SHA-256")
    return t3_policy_store().root / f"{policy_sha256}.json"


def _resolved_realpath(path: Path, subject: str) -> Path:
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise RuntimeSpecError(f"cannot resolve {subject} path {path}: {exc}") from exc


def _validate_physical_disjointness(writable_sources: Iterable[Path]) -> None:
    protected = (
        ("PrivateStore", _resolved_realpath(stamp_store().private.root, "PrivateStore")),
        ("T3 Code policy directory", _resolved_realpath(t3_policy_store().root, "T3 Code policy")),
    )
    for source in writable_sources:
        writable_real = _resolved_realpath(source, "writable Sandbox bind source")
        for label, protected_real in protected:
            if protected_real.is_relative_to(writable_real) or writable_real.is_relative_to(
                protected_real
            ):
                raise RuntimeSpecError(
                    f"{label} ({protected_real}) must be physically disjoint from writable "
                    f"Sandbox bind source ({writable_real})"
                )


def validate_auth_reseed_storage(project_root: Path) -> None:
    """Admit Project-owned and conditional issuance storage without mutation."""
    from booley.config.eda import EdaConfigError
    from booley.eda.provisioning import authority
    from booley.eda.provisioning.configuration import load_eda_config

    project = project_root.resolve(strict=True)
    project_data = authorized_project_data_source(project)
    _validate_physical_disjointness((project, project_data))
    store = stamp_store().private
    # Validate each existing prefix even if the final stamp/policy directory is absent.
    for private in (
        PrivateStore(config_dir(), store.anchor, store.subject, store.error_type),
        PrivateStore(store.root.parent, store.anchor, store.subject, store.error_type),
        store,
        t3_policy_store(),
    ):
        private.validate_existing_directory()
    try:
        enabled = flow_enabled("fpga", project)
        eda_requirements.inspect_build_requirements(project, vivado_enabled=enabled)
        if enabled and "vivado" in load_eda_config(project):
            authority.validate_existing_issuance_storage()
    except (
        FlowConfigError,
        EdaConfigError,
        eda_requirements.SessionRequirementsError,
        authority.AuthorityError,
    ) as exc:
        raise RuntimeSpecError(str(exc)) from exc


def stamp_is_absent(project_root: Path) -> bool:
    """True when no stamp exists (never issued or withdrawn); a misnamed stamp is not absent."""
    try:
        return stamp_store().locate(str(project_root.resolve())) is None
    except RuntimeSpecError:
        return False


def load_issued_snapshot(project_root: Path) -> Issuance:
    """Load structurally valid prior issuance without consulting current authority.

    Remedy selection reads the prior issuance through this view.  The current
    grant may legitimately have changed, while the sealed licence decision and
    Project identity still have to be trusted before Docker mutation.
    """
    project = project_root.resolve(strict=True)
    issuance = _load_stamp(project)
    _require_project_keeper(project, issuance)
    return issuance


def keeper_image(project_root: Path) -> str:
    """Private Docker tag retaining the image bytes for one Project issuance."""
    return keeper_image_for_identity(str(project_root.resolve()))


def _require_project_keeper(project: Path, issuance: Issuance) -> str:
    """Return this Project's keeper tag after proving *issuance* names it."""
    expected = keeper_image(project)
    if issuance.keeper_image != expected:
        raise RuntimeSpecError("Sandbox Image keeper differs from this Project")
    return expected


def _require_retained_keeper(project: Path, issuance: Issuance) -> None:
    """Prove the Project's keeper tag still retains the issued image bytes."""
    keeper = _require_project_keeper(project, issuance)
    retained_id = _keeper_image_id(keeper)  # a Docker failure raises, naming the keeper
    if retained_id is None:
        raise RuntimeSpecError("issued Sandbox Image keeper is missing")
    if retained_id != issuance.image_id:
        raise RuntimeSpecError("issued Sandbox Image keeper points at different bytes")


def keeper_image_for_identity(project_root: str) -> str:
    """Retain bytes for an already canonical stored Project identity."""
    identity = hashlib.sha256(project_root.encode()).hexdigest()
    return f"booley-issued-{identity}:session"


def initialize_command(executable: str = "booley") -> list[str]:
    """Fixed host hook that refuses external devcontainer launchers."""
    return [executable, "session", "prepare", "--project", "${localWorkspaceFolder}"]


def pin_image(spec: dict[str, Any], *, expected_image_id: str | None = None) -> str:
    """Replace a generated image reference with its immutable local image ID."""
    if expected_image_id is None:
        image_id = _resolve_image_id(_require_string(spec, "image"))
    else:
        image_id = _resolve_image_id(expected_image_id)
        if image_id != expected_image_id:
            raise RuntimeSpecError(
                "reconciled Sandbox Image ID no longer resolves to the same artifact"
            )
    spec["image"] = image_id
    spec.setdefault("containerEnv", {})[SANDBOX_IMAGE_ID_ENV] = image_id
    return image_id


@contextlib.contextmanager
def _issuance_requirements(
    project_root: Path, spec: dict[str, Any], prior: Issuance | None = None
) -> Iterator[eda_requirements.SessionEdaRequirements]:
    """Resolve EDA authority only when the runtime has an active consumer.

    A Project without an active Vivado Flow requests neither a host install nor
    a licence.  Its runtime remains fully host-issued, but validating that
    issuance must not create or open the separate writable EDA authority store.
    """
    try:
        container_env = require_dict(spec.get("containerEnv", {}), field="containerEnv")
    except BoundaryError as exc:
        raise RuntimeSpecError(f"devcontainer.json {exc}") from exc
    license_marker = "XILINXD_LICENSE_FILE" in container_env
    prior_eda = license_marker or (
        prior is not None and (prior.installation is not None or prior.license_profile is not None)
    )
    try:
        vivado_enabled = flow_enabled("fpga", project_root)
    except BooleyLayoutError as exc:
        raise RuntimeSpecError(str(exc)) from exc
    with eda_requirements.lease_requirements(
        project_root, vivado_enabled=vivado_enabled, prior_eda=prior_eda
    ) as leased:
        yield eda_requirements.with_relay_identity(leased, runner=host_docker.relay_docker)


def _seal_with_requirements(
    project: Path,
    spec: dict[str, Any],
    project_data_path: Path,
    requirements: eda_requirements.SessionEdaRequirements,
    egress: str,
    t3_policy_sha256: str | None = None,
    t3_policy_file_sha256: str | _Unset | None = _UNSET,
) -> str:
    _validate_egress_mode(spec, egress)
    _pin_git_identity(spec, project_data_path)
    run_args = spec.get("runArgs")
    if not isinstance(run_args, list) or any(not isinstance(item, str) for item in run_args):
        raise RuntimeSpecError("devcontainer.json runArgs must be a string list")
    if any(_is_issuance_label(item) for item in run_args):
        raise RuntimeSpecError("generated Sandbox spec is already sealed")
    if requirements.private_network is not None:
        run_args += ["--network", requirements.private_network]
    if t3_policy_sha256 is not None:
        run_args += ["--label", f"{_T3_POLICY_DIGEST_LABEL}={t3_policy_sha256}"]
    unsealed = _sandbox_spec_from_spec(
        project,
        spec,
        egress=egress,
        private_network=requirements.private_network,
        t3_policy_sha256=t3_policy_sha256,
    )
    digest = sandbox_spec.spec_digest(unsealed)
    provisional = _issuance(
        project,
        spec,
        digest,
        requirements,
        file_sha256=None,
        project_data_source=str(project_data_path),
    )
    for label in labels(provisional):
        run_args += ["--label", label]
    _validate_generated_spec(
        project,
        spec,
        requirements,
        provisional,
        egress,
        t3_policy_sha256=t3_policy_sha256,
        t3_policy_file_sha256=t3_policy_file_sha256,
    )
    return digest


def requested_license(
    project_root: Path, *, expected_name: str | None = ""
) -> authority.LicenseProfile | None:
    """Return the host-selected License Profile, when the runtime requests one.

    ``expected_name=None`` is the validated no-licence runtime path: it avoids
    opening the EDA authority store. Omitting the argument retains discovery
    for ``booley init``, before a Sandbox issuance exists.
    """
    try:
        return eda_requirements.requested_license(
            project_root,
            vivado_enabled=flow_enabled("fpga", project_root),
            expected_name=expected_name,
        )
    except (FlowConfigError, eda_requirements.SessionRequirementsError) as exc:
        raise RuntimeSpecError(str(exc)) from exc


def _prepared_document(project: Path, prepared: _PreparedSessionSpec) -> Path:
    """The issued ``devcontainer.json`` when it holds exactly the prepared spec."""
    path = devcontainer_path(project)
    if not path.is_file():
        raise RuntimeSpecError("prepared Sandbox specification is missing")
    try:
        actual = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeSpecError("prepared Sandbox specification cannot be read") from exc
    if actual != render_devcontainer_json(prepared.spec):
        raise RuntimeSpecError("devcontainer.json differs from the prepared specification")
    return path


def _prepare_spec(
    project: Path,
    sources: SandboxSpecSources,
    requirements: eda_requirements.SessionEdaRequirements,
    *,
    expected_image_id: str | None,
) -> _PreparedSessionSpec:
    inputs = _session_spec_inputs(project, requirements)
    project_data_path = inputs.project_data_source
    spec = sources._build(inputs)
    pin_image(spec, expected_image_id=expected_image_id)
    _pin_initialize_command(project, spec)
    _pin_project_data_mount(spec, docker_mount_path(project_data_path), project, project_data_path)
    _pin_devcontainer_mount(spec, project)
    t3_policy, t3_policy_sha256 = _issued_t3_policy(spec)
    t3_policy_file_sha256 = (
        hashlib.sha256(t3_policy).hexdigest() if t3_policy is not None else None
    )
    if t3_policy_file_sha256 is not None:
        _mount_t3_policy(spec, t3_policy_file_sha256)
    digest = _seal_with_requirements(
        project,
        spec,
        project_data_path,
        requirements,
        inputs.egress,
        t3_policy_sha256,
        t3_policy_file_sha256,
    )
    # The Booley Directory layout is derived from the sealed spec (and the pinned
    # image's alias capability), so it belongs to the prospective issuance, not
    # to the host inputs: `issue` compares the whole seal with an expected
    # preview, while a fresh authority snapshot can never observe a derived layout.
    prospective = _issuance(
        project,
        spec,
        digest,
        requirements,
        file_sha256=None,
        project_data_source=str(project_data_path),
    )
    return _PreparedSessionSpec(
        spec, digest, inputs, prospective, t3_policy, t3_policy_sha256, t3_policy_file_sha256
    )


def _session_spec_inputs(
    project: Path, requirements: eda_requirements.SessionEdaRequirements
) -> _SessionSpecInputs:
    installation = requirements.installation
    license_environment = (
        {"XILINXD_LICENSE_FILE": requirements.license_environment}
        if requirements.license_environment is not None
        else {}
    )
    return _SessionSpecInputs(
        project_data_source=authorized_project_data_source(project),
        trusted_eda_mounts=(
            ((installation.source, CONTAINER_TARGET),) if installation is not None else ()
        ),
        fixed_container_environment=tuple(
            sorted(
                {
                    **license_environment,
                    COMPILER_CACHE_ROOT_ENV: ISSUED_COMPILER_CACHE_ROOT,
                    **_project_identity_environment(authorized_project_data_source(project)),
                }.items()
            )
        ),
        installation_name=installation.name if installation else None,
        license_profile_name=(
            requirements.license_profile.name if requirements.license_profile else None
        ),
        egress=_host_egress_mode(),
    )


def _host_egress_mode() -> str:
    """Return host ``[sandbox] egress``; an invalid host config refuses issuance."""
    try:
        return load_host_policy().egress
    except HostConfigError as exc:
        raise HostPolicyError(exc) from exc


@dataclass(frozen=True, slots=True)
class IssuanceRequest:
    """The narrow inputs one Sandbox Issuance preview or issue reads."""

    project_root: Path
    sandbox_image_id: str | None
    nangate_pdk_root: Path | None = None
    agent_app: str | None = None


@dataclass(frozen=True, slots=True)
class SandboxMounts:
    """What a sealed spec mounts, for the Harness to report."""

    agent_app: str
    host_skills: tuple[str, ...]
    mask_paths: tuple[str, ...]
    mask_paths_warning: str


@dataclass(frozen=True, slots=True)
class IssuancePreview:
    """The sealed spec Runtime would issue, and whether the issued one already is it."""

    spec: dict[str, Any]
    digest: str
    prospective_issuance: Issuance
    issued: Issuance | None
    mismatch: str
    mounts: SandboxMounts


@dataclass(frozen=True, slots=True)
class IssuedSandbox:
    issuance: Issuance
    mounts: SandboxMounts


def _request_sources(request: IssuanceRequest) -> SandboxSpecSources:
    return current_sandbox_spec_sources(
        request.project_root,
        request.sandbox_image_id,
        agent_app=request.agent_app,
        nangate_pdk_root=request.nangate_pdk_root,
    )


def _mounts(sources: SandboxSpecSources) -> SandboxMounts:
    return SandboxMounts(
        agent_app=sources.app,
        host_skills=tuple(name for name, _ in sources.host_skills),
        mask_paths=sources.mask_paths,
        mask_paths_warning=sources.mask_paths_warning,
    )


def _sealed(prepared: _PreparedSessionSpec) -> tuple[dict[str, Any], str, Issuance]:
    return prepared.spec, prepared.digest, prepared.prospective_issuance


def preview_issuance(request: IssuanceRequest) -> IssuancePreview:
    """Build the sealed spec and judge the issued one against it, writing nothing."""
    project = request.project_root.resolve(strict=True)
    sources = _request_sources(request)
    try:
        requirements = eda_requirements.inspect_build_requirements(
            project, vivado_enabled=flow_enabled("fpga", project)
        )
        prepared = _prepare_spec(
            project, sources, requirements, expected_image_id=request.sandbox_image_id
        )
        issued, mismatch = _issued_match(project, prepared, requirements)
    except (BooleyLayoutError, FlowConfigError, eda_requirements.SessionRequirementsError) as exc:
        raise RuntimeSpecError(str(exc)) from exc
    return IssuancePreview(
        prepared.spec,
        prepared.digest,
        prepared.prospective_issuance,
        issued,
        mismatch,
        _mounts(sources),
    )


def _issued_match(
    project: Path,
    prepared: _PreparedSessionSpec,
    requirements: eda_requirements.SessionEdaRequirements,
) -> tuple[Issuance | None, str]:
    """The issued stamp when it matches *prepared*, else why not, without the EDA lease."""
    try:
        path = _prepared_document(project, prepared)
        stamp = authenticate(project, prepared.spec, path)
        with _authority_errors(prepared.spec):
            relayed = eda_requirements.with_relay_identity(
                requirements, runner=host_docker.relay_docker
            )
            _validate_issued(project, prepared.spec, stamp, relayed, prepared.inputs.egress)
    except RuntimeSpecError as exc:
        return None, str(exc)
    return stamp, ""


def issue(
    request: IssuanceRequest, *, force: bool = False, expected: IssuancePreview | None = None
) -> IssuedSandbox:
    """Prepare, revalidate and persist the Sandbox spec of the inputs at issue time.

    *expected* is compared with the freshly prepared spec and never issued: a
    difference refuses the issuance.
    """
    project = request.project_root.resolve(strict=True)
    reject_external_booley_dir(project)
    try:
        with eda_requirements.lease_requirements(
            project, vivado_enabled=flow_enabled("fpga", project)
        ) as leased:
            sources = _request_sources(request)
            prepared = _prepare_spec(
                project, sources, leased, expected_image_id=request.sandbox_image_id
            )
            if expected is not None and _sealed(prepared) != (
                expected.spec,
                expected.digest,
                expected.prospective_issuance,
            ):
                raise RuntimeSpecError("Sandbox inputs changed after specification preparation")
            requirements = eda_requirements.prepare_runtime_dependencies(
                leased, runner=host_docker.relay_docker, force_relay=force
            )
            issuance = _persist_prepared(project, prepared, requirements=requirements)
    except (BooleyLayoutError, FlowConfigError, eda_requirements.SessionRequirementsError) as exc:
        raise RuntimeSpecError(str(exc)) from exc
    return IssuedSandbox(issuance, _mounts(sources))


def _persist_prepared(
    project_root: Path,
    prepared: _PreparedSessionSpec,
    *,
    requirements: eda_requirements.SessionEdaRequirements,
) -> Issuance:
    """Persist and issue one prepared spec, restoring its predecessor on failure."""
    from booley.runtime.session import devcontainer

    project = project_root.resolve(strict=True)
    project_data = authorized_project_data_source(project)
    path = devcontainer.devcontainer_path(project)
    snapshots = _issued_file_snapshots(project, path)
    t3_policy = prepared.t3_policy or _narrowed_t3_policy(prepared.spec)[0]
    previous_issuance = None
    with contextlib.suppress(RuntimeSpecError):
        previous_issuance = _load_stamp(project)
    previous_keeper_id = (
        previous_issuance.image_id if previous_issuance else _current_keeper_id(project)
    )
    _create_mask_source(prepared.spec)
    published_policy: Path | None = None
    published_created = False
    try:
        written = devcontainer.write_devcontainer(project, prepared.spec)
        if t3_policy is not None:
            published_policy, published_created = _publish_t3_policy(t3_policy)
        issuance = _issue_document_with_requirements(
            project,
            prepared.spec,
            written,
            requirements,
            str(project_data),
            t3_policy_sha256=prepared.t3_policy_sha256,
            t3_policy_file_sha256=prepared.t3_policy_file_sha256,
        )
    except Exception:
        for issued_file, snapshot in snapshots.items():
            _restore_file(issued_file, *snapshot)
        _restore_keeper(project, previous_keeper_id)
        if published_policy is not None and published_created:
            unlink_file(published_policy, missing_ok=True)
        with contextlib.suppress(RuntimeSpecError, OSError):
            prune_orphan_t3_policies()
        raise
    with contextlib.suppress(RuntimeSpecError, OSError):
        prune_orphan_t3_policies()
    return issuance


def _issued_file_snapshots(project: Path, path: Path) -> dict[Path, tuple[bytes | None, int]]:
    """Snapshot the files issuance rewrites, refusing symlinked or unsafe targets first."""
    if (project / ".devcontainer").is_symlink():
        raise RuntimeSpecError(
            f"cannot protect .devcontainer: {project / '.devcontainer'} is a symlink"
        )
    stamp_store().private.validate_existing_directory()
    stamp = stamp_path_for_identity(str(project))
    for target in (path, stamp):
        if target.is_symlink():
            # Checked before the snapshot so rollback never replaces or unlinks the link.
            raise RuntimeSpecError(f"refusing to write through symlinked {target}")
    snapshots: dict[Path, tuple[bytes | None, int]] = {
        path: _file_snapshot(path, default_mode=0o644)
    }
    try:
        prior_doc = stamp_store().read(str(project))
    except RuntimeSpecError as exc:
        if isinstance(
            exc.__cause__, (UnicodeDecodeError, json.JSONDecodeError)
        ) or "does not name a Project Root" in str(exc):
            return snapshots
        raise
    stamp_bytes = (
        (json.dumps(prior_doc, indent=2) + "\n").encode("utf-8") if prior_doc is not None else None
    )
    snapshots[stamp] = (stamp_bytes, 0o600)
    return snapshots


def _narrowed_t3_policy_for_record(
    image_id: str, record: Mapping[str, str]
) -> tuple[bytes | None, bool]:
    if not record:
        return None, False
    base = _image_t3_policy(image_id)
    try:
        return narrowed_policy_with_status(base, record)
    except ValueError as exc:
        raise RuntimeSpecError(
            f"Sandbox Image T3 Code policy {T3_POLICY_TARGET} is unusable: {exc}"
        ) from exc


def _narrowed_t3_policy(spec: dict[str, Any]) -> tuple[bytes | None, bool]:
    """The policy the spec mounts: the pinned image's, narrowed to its Agent CLIs."""
    return _narrowed_t3_policy_for_record(spec["image"], _spec_cli_record(spec))


def _issued_t3_policy(spec: dict[str, Any]) -> tuple[bytes | None, str | None]:
    """Return ``(policy_bytes, sha256)`` for *spec* (digest when policy changed)."""
    t3_policy, policy_changed = _narrowed_t3_policy(spec)
    if t3_policy is None or not policy_changed:
        return t3_policy, None
    return t3_policy, hashlib.sha256(t3_policy).hexdigest()


def _image_t3_policy(image_id: str) -> bytes:
    """Read the T3 Code policy out of the pinned Sandbox Image."""
    with tempfile.TemporaryDirectory(prefix="booley-t3-policy-") as raw:
        copy = Path(raw) / "policy.json"
        _copy_from_image(
            image_id,
            {T3_POLICY_TARGET: copy},
            refusal="Sandbox Image has no T3 Code policy at {source}; "
            "build it FROM the Booley Sandbox Image",
        )
        return copy.read_bytes()


def _file_snapshot(path: Path, *, default_mode: int) -> tuple[bytes | None, int]:
    if not path.is_file():
        return None, default_mode
    return path.read_bytes(), stat.S_IMODE(path.stat().st_mode)


def _restore_file(path: Path, content: bytes | None, mode: int) -> None:
    if content is None:
        unlink_file(path, missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temporary)
    try:
        if os.name != "nt":
            os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _current_keeper_id(project: Path) -> str | None:
    from booley.runtime import host_docker as docker

    try:
        return docker.image_id(keeper_image(project))
    except RuntimeError as exc:
        raise RuntimeSpecError(
            f"cannot snapshot the prior Sandbox Image keeper before issuance: {exc}"
        ) from exc


def _restore_keeper(project: Path, image_id: str | None) -> None:
    from booley.runtime import host_docker as docker

    keeper = keeper_image(project)
    try:
        if image_id is None:
            docker.remove_image_tag(keeper)
            return
        docker.tag_image(image_id, keeper)
    except RuntimeError as exc:
        raise RuntimeSpecError(
            "failed issuance also prevented restoration of the prior Sandbox Image keeper"
        ) from exc
    if _keeper_image_id(keeper) != image_id:
        raise RuntimeSpecError(
            "failed issuance restored the prior stamp but not its Sandbox Image keeper"
        )


def _issue_document_with_requirements(
    project: Path,
    spec: dict[str, Any],
    spec_path: Path,
    requirements: eda_requirements.SessionEdaRequirements,
    project_data_source: str,
    *,
    t3_policy_sha256: str | _Unset | None = _UNSET,
    t3_policy_file_sha256: str | _Unset | None = _UNSET,
) -> Issuance:
    egress = _host_egress_mode()
    _validate_egress_mode(spec, egress)
    unsealed = _sandbox_spec_from_spec(
        project,
        spec,
        egress=egress,
        private_network=requirements.private_network,
        t3_policy_sha256=t3_policy_sha256,
    )
    issuance = _issuance(
        project,
        spec,
        sandbox_spec.spec_digest(unsealed),
        requirements,
        file_sha256=_file_sha256(spec_path),
        project_data_source=project_data_source,
    )
    _validate_generated_spec(
        project,
        spec,
        requirements,
        issuance,
        egress,
        t3_policy_sha256=t3_policy_sha256,
        t3_policy_file_sha256=t3_policy_file_sha256,
    )
    _validate_bind_sources(spec["mounts"])
    image = _require_string(spec, "image")
    if image != _resolve_image_id(image):
        raise RuntimeSpecError(
            "Sandbox spec image is mutable; regenerate it through `booley init`"
        )
    if requirements.installation is not None:
        _validate_image_contract(image)
    _retain_issued_image(issuance)
    _write_issued_record(project, issuance, _seal_sandbox_spec(unsealed, issuance))
    return issuance


def _validate_image_identity_value(project: Path, image: object, stamp: Issuance) -> None:
    expected = {"image": stamp.image, "image_id": stamp.image_id}
    actual = {"image": image, "image_id": _resolve_image_id(stamp.image)}
    if expected != actual:
        raise RuntimeSpecError(
            "Sandbox Image tag/digest has drifted since issuance: "
            + format_differences(expected, actual)
        )
    _require_retained_keeper(project, stamp)


def _validate_image_identity(project: Path, spec: dict[str, Any], stamp: Issuance) -> None:
    _validate_image_identity_value(project, spec.get("image"), stamp)


def _validate_grant_identity(
    stamp: Issuance, requirements: eda_requirements.SessionEdaRequirements
) -> None:
    expected = {
        "installation": requirements.installation.name if requirements.installation else None,
        "license_profile": (
            requirements.license_profile.name if requirements.license_profile else None
        ),
    }
    recorded = {"installation": stamp.installation, "license_profile": stamp.license_profile}
    if recorded != expected:
        raise RuntimeSpecError(
            "Project grant differs from the issued Sandbox spec: "
            + format_differences(recorded, expected)
        )
    if stamp.policy_revision != requirements.policy_revision:
        raise RuntimeSpecError("Sandbox EDA policy revision has drifted")
    if stamp.relay_image_id != requirements.relay_image_id:
        raise RuntimeSpecError("FlexNet relay image has drifted since spec issuance")
    if stamp.wrapper_sha256 != requirements.wrapper_sha256:
        raise RuntimeSpecError("Booley Vivado wrapper has changed since spec issuance")


def validate(project_root: Path, spec: dict[str, Any], spec_path: Path) -> Issuance:
    """Validate every authority-bearing field against the current host issuance."""
    project = project_root.resolve(strict=True)
    if devcontainer_tracked(project):
        raise RuntimeSpecError(
            ".devcontainer/ is tracked by git, so a checkout can replace issued files; "
            "remove it from git and keep it untracked"
        )
    egress = _host_egress_mode()
    stamp = authenticate(project, spec, spec_path)
    _reject_external_issued_source(project, stamp.project_data_source)
    with _authority_errors(spec), _issuance_requirements(project, spec, stamp) as requirements:
        _validate_issued(project, spec, stamp, requirements, egress)
        return stamp


@contextlib.contextmanager
def _authority_errors(spec: dict[str, Any]) -> Iterator[None]:
    """Report host authority and configuration failures as ``RuntimeSpecError``."""
    try:
        yield
    except (
        FlowConfigError,
        authority.AuthorityError,
        eda_requirements.SessionRequirementsError,
    ) as exc:
        raise _project_config_error(exc) or _runtime_authority_error(spec, exc) from exc


def _validate_issued(
    project: Path,
    spec: dict[str, Any],
    stamp: Issuance,
    requirements: eda_requirements.SessionEdaRequirements,
    egress: str,
) -> None:
    expected_t3_policy = _validate_generated_spec(project, spec, requirements, stamp, egress)
    _validate_bind_sources(spec["mounts"])
    _validate_image_identity(project, spec, stamp)
    _validate_t3_policy_file(spec, expected=expected_t3_policy)
    _validate_grant_identity(stamp, requirements)


def devcontainer_tracked(project_root: Path) -> bool:
    """Whether Git tracks anything under the Project's ``.devcontainer/``.

    An unanswerable probe (no Git, not a repository, a timeout) counts as untracked.
    """
    try:
        result = platform_paths.run_captured_bounded(
            # Listing the index needs no file-system monitor.
            ["git", "-c", "core.fsmonitor=false", "ls-files", "--", ".devcontainer"],
            timeout=10,
            cwd=project_root,
            errors="strict",
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def _validate_t3_policy_artifact(path: Path, expected: bytes) -> None:
    store = t3_policy_store()
    if not store.validate_existing_directory():
        raise RuntimeSpecError(f"T3 Code policy directory is missing: {store.root}")
    digest = hashlib.sha256(expected).hexdigest()
    if path.parent != store.root or path.name != f"{digest}.json":
        raise RuntimeSpecError(f"T3 Code policy path is not digest-addressed: {path}")
    if path.is_symlink():
        raise RuntimeSpecError(f"T3 Code policy file must not be a symlink: {path}")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    descriptor = -1
    try:
        descriptor = open_with_sharing_retry(lambda: os.open(path, flags), path)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeSpecError(f"T3 Code policy must be a regular file: {path}")
        if os.name != "nt" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o644):
            raise RuntimeSpecError(f"T3 Code policy must be host-owned and mode 0644: {path}")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            actual = handle.read()
    except OSError as exc:
        raise RuntimeSpecError(f"cannot read T3 Code policy {path}: {exc}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if actual != expected:
        raise RuntimeSpecError(f"{path} differs from the issued T3 Code policy")


def _publish_t3_policy(policy_bytes: bytes) -> tuple[Path, bool]:
    t3_policy_store().ensure_directory()
    path = t3_policy_file(hashlib.sha256(policy_bytes).hexdigest())
    try:
        info = path.lstat()
    except FileNotFoundError:
        info = None
    if info is not None:
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeSpecError(f"refusing to write through symlinked T3 Code policy: {path}")
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeSpecError(f"T3 Code policy path must be a regular file: {path}")
        if os.name != "nt" and info.st_uid != os.getuid():
            raise RuntimeSpecError(f"T3 Code policy file is not owned by current user: {path}")
        with contextlib.suppress(RuntimeSpecError):
            _validate_t3_policy_artifact(path, policy_bytes)
            return path, False
    atomic_files.atomic_replace_bytes(
        path, policy_bytes, mode=0o644, durability=atomic_files.Durability.FULL
    )
    _validate_t3_policy_artifact(path, policy_bytes)
    return path, info is None


def _entry_t3_policy_digests(document: Mapping[str, object]) -> set[str] | None:
    version = document.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version > STAMP_VERSION:
        return None
    if version < STAMP_VERSION:
        return set()
    raw_spec = document.get("sandbox_spec")
    bind_mounts = raw_spec.get("bind_mounts") if isinstance(raw_spec, dict) else None
    if not isinstance(bind_mounts, list):
        return None
    digests: set[str] = set()
    for mount in bind_mounts:
        if not isinstance(mount, dict):
            return None
        if mount.get("target") != T3_POLICY_TARGET:
            continue
        source = mount.get("source")
        if not isinstance(source, str):
            return None
        host = host_path_from_docker_mount(source)
        if host is not None and re.fullmatch(r"[0-9a-f]{64}\.json", host.name):
            digests.add(host.stem)
    return digests


def _referenced_t3_policy_digests() -> set[str] | None:
    try:
        entries, errors = stamp_store().scan_each()
    except RuntimeSpecError:
        return None
    if errors:
        return None
    referenced: set[str] = set()
    for entry in entries:
        entry_digests = _entry_t3_policy_digests(entry.document)
        if entry_digests is None:
            return None
        referenced |= entry_digests
    return referenced


def prune_orphan_t3_policies() -> tuple[Path, ...]:
    """Remove unreferenced digest-addressed T3 Code policy files safely."""
    store = t3_policy_store()
    if not store.validate_existing_directory():
        return ()
    referenced = _referenced_t3_policy_digests()
    if referenced is None:
        return ()
    removed: list[Path] = []
    for entry in sorted(store.root.iterdir()):
        if (
            re.fullmatch(r"[0-9a-f]{64}\.json", entry.name) is not None
            and entry.stem not in referenced
            and not entry.is_symlink()
            and entry.is_file()
        ):
            unlink_file(entry, missing_ok=True)
            removed.append(entry)
    return tuple(removed)


def _validate_t3_policy_file(spec: dict[str, Any], *, expected: bytes | None = None) -> None:
    """Require the mounted T3 Code policy to hold exactly what issuance writes."""
    if expected is None:
        expected, _ = _narrowed_t3_policy(spec)
    if expected is None:
        return
    _validate_t3_policy_artifact(t3_policy_file(hashlib.sha256(expected).hexdigest()), expected)


def authenticate(project_root: Path, spec: dict[str, Any], spec_path: Path) -> Issuance:
    """Authenticate immutable host issuance fields without trusting bind sources."""
    project = project_root.resolve(strict=True)
    stamp = _load_stamp(project)
    if differences := _authentication_differences(stamp, project, spec, spec_path):
        raise RuntimeSpecError(
            "devcontainer.json differs from its host-issued specification: " + differences
        )
    _validate_initialize_command(project, spec.get("initializeCommand"))
    validator = _initialize_executable(spec)
    if stamp.validator_sha256 != _file_sha256(validator):
        raise RuntimeSpecError("host Booley validator has changed since spec issuance")
    return stamp


def labels(issuance: Issuance) -> tuple[str, ...]:
    """Return exact resource labels for lifecycle, revoke, Doctor, and reaping."""
    values = {
        docker_cli.PROJECT_ID_LABEL: project_label_id(issuance.project_root),
        _SPEC_DIGEST_LABEL: issuance.spec_sha256,
        _EDA_POLICY_LABEL: str(issuance.policy_revision),
        _EDA_INSTALLATION_LABEL: issuance.installation or "none",
        _LICENSE_PROFILE_LABEL: issuance.license_profile or "none",
    }
    return tuple(f"{key}={value}" for key, value in values.items())


def missing_labels(issuance: Issuance, container_labels: Mapping[str, object]) -> tuple[str, ...]:
    """Issuance labels a container lacks or carries with another value."""
    pairs = (label.split("=", 1) for label in labels(issuance))
    return tuple(f"{key}={value}" for key, value in pairs if container_labels.get(key) != value)


def labels_cover(issuance: Issuance, container_labels: Mapping[str, object]) -> bool:
    """Whether a container's labels include every issuance label with its exact value."""
    return not missing_labels(issuance, container_labels)


_ISSUANCE_LABEL_PREFIXES = tuple(
    f"{key}="
    for key in (
        docker_cli.PROJECT_ID_LABEL,
        _SPEC_DIGEST_LABEL,
        _EDA_POLICY_LABEL,
        _EDA_INSTALLATION_LABEL,
        _LICENSE_PROFILE_LABEL,
    )
)


def _is_issuance_label(value: str) -> bool:
    return value.startswith(_ISSUANCE_LABEL_PREFIXES)


def without_issuance_labels(spec: dict[str, Any]) -> dict[str, Any]:
    """Copy *spec* without the ``--label`` pairs that describe its own issuance."""
    normalized = json.loads(json.dumps(spec))
    raw = normalized.get("runArgs")
    if not isinstance(raw, list):
        raise RuntimeSpecError("devcontainer.json runArgs must be a list")
    cleaned: list[object] = []
    index = 0
    while index < len(raw):
        if (
            raw[index] == "--label"
            and index + 1 < len(raw)
            and isinstance(raw[index + 1], str)
            and _is_issuance_label(raw[index + 1])
        ):
            index += 2
            continue
        cleaned.append(raw[index])
        index += 1
    normalized["runArgs"] = cleaned
    return normalized


def _spec_digest(spec: dict[str, Any]) -> str:
    """Digest the sealed spec excluding only its self-describing label pairs."""
    encoded = json.dumps(
        without_issuance_labels(spec), sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _issuance(
    project: Path,
    spec: dict[str, Any],
    digest: str,
    requirements: eda_requirements.SessionEdaRequirements,
    *,
    file_sha256: str | None,
    project_data_source: str | None = None,
) -> Issuance:
    image = _require_string(spec, "image")
    return Issuance(
        version=STAMP_VERSION,
        project_root=str(project),
        spec_sha256=digest,
        image=image,
        image_id=_resolve_image_id(image),
        keeper_image=keeper_image(project),
        policy_revision=requirements.policy_revision,
        installation=(requirements.installation.name if requirements.installation else None),
        license_profile=(
            requirements.license_profile.name if requirements.license_profile else None
        ),
        wrapper_sha256=requirements.wrapper_sha256,
        relay_image_id=requirements.relay_image_id if file_sha256 is not None else None,
        validator_sha256=_file_sha256(_initialize_executable(spec)),
        file_sha256=file_sha256,
        project_data_source=project_data_source,
        project_data_layout=spec_project_data_layout(spec),
    )


def expected_vivado_mount(installation: authority.Installation) -> str:
    """Fixed read-only bind for the built-in Vivado policy."""
    return f"source={installation.source},target={CONTAINER_TARGET},type=bind,readonly"


def expected_devcontainer_mount(project_root: Path) -> str:
    """Final nested read-only bind protecting future runtime creation."""
    source = docker_mount_path(project_root.resolve() / ".devcontainer")
    return f"source={source},target={DEVCONTAINER_TARGET},type=bind,readonly"


def expected_t3_policy_mount(policy_sha256: str) -> str:
    """Read-only bind of the Sandbox's digest-addressed T3 Code policy over the image's own."""
    source = docker_mount_path(t3_policy_file(policy_sha256))
    return f"source={source},target={T3_POLICY_TARGET},type=bind,readonly"


def _require_t3_policy_mount(mounts: list[str], policy_sha256: str) -> None:
    """Require the read-only digest-addressed policy bind."""
    _require_exact_readonly_mount(mounts, expected_t3_policy_mount(policy_sha256))


def _validate_spec_identity(spec: dict[str, Any]) -> str:
    expected_location = {"workspaceFolder": "/work", "remoteUser": "agent"}
    actual_location = {
        "workspaceFolder": spec.get("workspaceFolder"),
        "remoteUser": spec.get("remoteUser"),
    }
    if actual_location != expected_location:
        raise RuntimeSpecError(
            "devcontainer.json workspace/user policy has drifted: "
            + format_differences(expected_location, actual_location)
        )
    remote = spec.get("remoteEnv")
    app = remote.get("BOOLEY_AGENT_APP") if isinstance(remote, dict) else None
    if app not in _AGENT_APPS:
        raise RuntimeSpecError(
            "devcontainer.json Sandbox identity has drifted: "
            + format_differences({"app": sorted(_AGENT_APPS)}, {"app": app})
        )
    from booley.runtime.session import devcontainer as dc

    expected_name = dc.spec_name(list(_spec_cli_record(spec)), app)
    if spec.get("name") != expected_name:
        raise RuntimeSpecError(
            "devcontainer.json Sandbox identity has drifted: "
            + format_differences({"name": expected_name}, {"name": spec.get("name")})
        )
    return app


def _spec_cli_record(spec: dict[str, Any]) -> dict[str, str]:
    """The spec's allowed Agent CLIs and policies; a malformed record is a refusal."""
    from booley.runtime.session import devcontainer as dc

    try:
        return dc.spec_cli_policies(spec)
    except ValueError as exc:
        raise RuntimeSpecError(
            f"Sandbox Agent CLI record is malformed ({exc}); refresh the Sandbox"
        ) from exc


def _validate_generated_spec(
    project: Path,
    spec: dict[str, Any],
    requirements: eda_requirements.SessionEdaRequirements,
    issuance: Issuance,
    egress: str,
    *,
    t3_policy_sha256: str | _Unset | None = _UNSET,
    t3_policy_file_sha256: str | _Unset | None = _UNSET,
) -> bytes | None:
    unknown = set(spec) - _ALLOWED_TOP_LEVEL_KEYS
    if unknown or any(key in spec for key in _ESCAPE_KEYS - {"workspaceFolder"}):
        raise RuntimeSpecError(
            "devcontainer.json contains an unsupported escape surface: "
            + ", ".join(sorted(unknown))
        )
    _validate_egress_mode(spec, egress)
    app = _validate_spec_identity(spec)
    expected_workspace = "source=${localWorkspaceFolder},target=/work,type=bind"
    if spec.get("workspaceMount") != expected_workspace:
        raise RuntimeSpecError("devcontainer.json Project workspace mount has drifted")
    _validate_initialize_command(project, spec.get("initializeCommand"))
    if spec.get("shutdownAction") != "none":
        raise RuntimeSpecError("devcontainer.json shutdown policy has drifted")
    if spec.get("updateRemoteUserUID") is not False:
        raise RuntimeSpecError("devcontainer.json immutable user policy has drifted")
    _validate_lifecycle(spec)
    t3_policy, derived_label_sha = _validate_issued_mounts(
        project, spec, requirements, issuance, app, t3_policy_file_sha256=t3_policy_file_sha256
    )
    assert issuance.project_data_source is not None
    project_data = Path(issuance.project_data_source)
    _validate_git_identity_environment(spec, project_data)
    _validate_environment(spec, requirements.license_environment, egress, project)
    expected_t3_policy_sha256 = (
        derived_label_sha if isinstance(t3_policy_sha256, _Unset) else t3_policy_sha256
    )
    _validate_run_args(
        spec.get("runArgs"),
        expected_labels=labels(issuance),
        private_network=requirements.private_network,
        egress=egress,
        t3_policy_sha256=expected_t3_policy_sha256,
    )
    return t3_policy


def _writable_bind_sources(mounts: list[str]) -> list[Path]:
    sources: list[Path] = []
    for raw in mounts:
        parsed = _mount_fields(raw)
        if parsed.get("type") != "bind" or (
            raw.endswith(",readonly") and "readonly=false" not in raw
        ):
            continue
        source = parsed.get("source", "")
        host = host_path_from_docker_mount(source)
        if host is None:
            raise RuntimeSpecError(f"writable bind source has no native host mapping: {source}")
        sources.append(host)
    return sources


def _validate_issued_mounts(
    project: Path,
    spec: dict[str, Any],
    requirements: eda_requirements.SessionEdaRequirements,
    issuance: Issuance,
    app: str,
    *,
    t3_policy_file_sha256: str | _Unset | None = _UNSET,
) -> tuple[bytes | None, str | None]:
    """Check every mount against the host issuance and its EDA authorization."""
    mounts = spec.get("mounts")
    if not isinstance(mounts, list) or any(not isinstance(item, str) for item in mounts):
        raise RuntimeSpecError("devcontainer.json mounts must be a list of strings")
    if (project / ".devcontainer").is_symlink():
        raise RuntimeSpecError(
            f"cannot protect .devcontainer: {project / '.devcontainer'} is a symlink"
        )
    project_data = _require_project_data_source(issuance.project_data_source)
    project_data_workspace_target = _require_project_data_mount(
        mounts, issuance.project_data_source, project, layout=issuance.project_data_layout
    )
    if issuance.project_data_layout == "canonical-alias" and not _project_data_alias_capable(
        issuance.image_id
    ):
        raise RuntimeSpecError(
            "issued image no longer proves the canonical Booley Directory alias"
        )
    record = _spec_cli_record(spec)
    _validate_credential_policy(spec, project, project_data, app, record)
    _validate_state_volume(mounts, record, project)
    _require_exact_readonly_mount(mounts, expected_devcontainer_mount(project), last=True)
    t3_policy: bytes | None = None
    t3_label_sha: str | None = None
    if isinstance(t3_policy_file_sha256, _Unset):
        t3_policy, t3_label_sha = _issued_t3_policy(spec)
        policy_file_sha = hashlib.sha256(t3_policy).hexdigest() if t3_policy is not None else None
    else:
        policy_file_sha = t3_policy_file_sha256
    if record:
        assert policy_file_sha is not None
        _require_t3_policy_mount(mounts, policy_file_sha)
    vivado_mounts = [item for item in mounts if _mount_target(item) == CONTAINER_TARGET]
    if requirements.installation_mount is not None:
        _require_exact_readonly_mount(mounts, requirements.installation_mount)
    elif vivado_mounts:
        raise RuntimeSpecError("devcontainer.json exposes Vivado without host authorization")
    _validate_overlaps(mounts)
    _validate_mount_surfaces(mounts, project_data_workspace_target)
    _validate_physical_disjointness((project, *_writable_bind_sources(mounts)))
    return t3_policy, t3_label_sha


def _validate_egress_mode(spec: dict[str, Any], egress: str) -> None:
    """Refuse a spec issued for the other host egress mode before any shape check."""
    container = spec.get("containerEnv")
    actual = declared_egress(
        container.get("BOOLEY_EGRESS") if isinstance(container, dict) else None
    )
    if actual != egress:
        raise EgressDriftError(
            f"Sandbox spec egress mode '{actual}' differs from host [sandbox] egress = '{egress}'"
        )


def _validate_run_args(
    raw: object,
    *,
    expected_labels: tuple[str, ...],
    private_network: str | None,
    egress: str,
    t3_policy_sha256: str | None = None,
) -> None:
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise RuntimeSpecError("devcontainer.json runArgs must be a string list")
    forbidden = {"--privileged", "--pid=host", "--network=host", "--ipc=host", "--userns=host"}
    if any(item in forbidden for item in raw):
        raise RuntimeSpecError("devcontainer.json requests forbidden host authority")
    fixed = _FIXED_RUN_ARGS if egress == "proxy" else _UNPROXIED_RUN_ARGS
    cursor = len(fixed)
    if tuple(raw[:cursor]) != fixed:
        raise RuntimeSpecError(
            "devcontainer.json run arguments differ from fixed runtime hardening: "
            + format_differences(
                {"fixed_hardening": fixed}, {"fixed_hardening": tuple(raw[:cursor])}
            )
        )
    cursor = _validate_memory_args(raw, cursor)
    if private_network is not None:
        if raw[cursor : cursor + 2] != ["--network", private_network]:
            raise RuntimeSpecError("licensed Sandbox private network has drifted")
        cursor += 2
    if t3_policy_sha256 is not None:
        if raw[cursor : cursor + 2] != [
            "--label",
            f"{_T3_POLICY_DIGEST_LABEL}={t3_policy_sha256}",
        ]:
            raise RuntimeSpecError("devcontainer.json T3 Code policy digest label has drifted")
        cursor += 2
    expected_tail = [value for label in expected_labels for value in ("--label", label)]
    if raw[cursor:] != expected_tail:
        raise RuntimeSpecError(
            "devcontainer.json issuance labels differ from host authority: "
            + _issuance_label_differences(expected_labels, raw[cursor:])
        )


def _validate_memory_args(raw: list[str], cursor: int) -> int:
    """Check the optional ``--memory <v>`` and ``--memory-swap <v>``; return the next cursor."""
    if raw[cursor : cursor + 1] != ["--memory"]:
        return cursor
    pattern = r"[1-9][0-9]*(?:[kKmMgG])?"
    if cursor + 1 >= len(raw) or re.fullmatch(pattern, raw[cursor + 1]) is None:
        raise RuntimeSpecError("devcontainer.json memory limit is invalid")
    memory_bytes = parse_memory_limit(raw[cursor + 1]) or 0
    cursor += 2
    if raw[cursor : cursor + 1] == ["--memory-swap"]:
        swap_limit = raw[cursor + 1] if cursor + 1 < len(raw) else ""
        if re.fullmatch(pattern, swap_limit) is None or (
            (parse_memory_limit(swap_limit) or 0) < memory_bytes
        ):
            raise RuntimeSpecError("devcontainer.json swap limit is invalid")
        cursor += 2
    return cursor


def _issuance_label_differences(expected_labels: tuple[str, ...], tail: list[str]) -> str:
    expected = dict(label.split("=", 1) for label in expected_labels)
    actual = {
        item.split("=", 1)[0]: item.split("=", 1)[1]
        for flag, item in zip(tail[::2], tail[1::2], strict=False)
        if flag == "--label" and "=" in item and item.split("=", 1)[0] in expected
    }
    return format_differences(expected, actual)


def _project_identity_environment(project_data: Path) -> dict[str, str]:
    try:
        return git_identity_environment(load_git_identity(project_data))
    except GitIdentityError as exc:
        raise ProjectConfigError(
            f"invalid [agent.git] identity: {exc}", project_data / "booley.toml"
        ) from exc


def _pin_git_identity(spec: dict[str, Any], project_data: Path) -> None:
    environment = _project_identity_environment(project_data)
    for section in ("containerEnv", "remoteEnv"):
        spec[section] = {**require_dict(spec.get(section), field=section), **environment}


def _validate_git_identity_environment(spec: dict[str, Any], project_data: Path) -> None:
    expected = _project_identity_environment(project_data)
    container, remote = _environment_sections(spec)
    for section in (container, remote):
        if any(section.get(key) != value for key, value in expected.items()):
            raise RuntimeSpecError("[agent.git] Sandbox identity has drifted")


def _environment_sections(spec: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    container = spec.get("containerEnv", {})
    remote = spec.get("remoteEnv", {})
    if "BOOLEY_HOST_MCP_URL" in remote or "BOOLEY_HOST_MCP_URL" in container:
        raise RuntimeSpecError("Host MCP environment is forbidden")
    return container, remote


def _validate_remote_environment(
    remote: dict[str, Any], egress: str, record: dict[str, str]
) -> None:
    proxy_env = _PROXY_REMOTE_ENV if egress == "proxy" else {}
    required = _REQUIRED_REMOTE_ENV | set(proxy_env)
    allowed_remote = _ALLOWED_REMOTE_ENV - (set(_PROXY_REMOTE_ENV) - set(proxy_env))
    if record.get("codex") == GATEWAY_AUTH:
        allowed_remote |= set(GATEWAY_FORWARDED_ENV)
    fixed_remote = {**proxy_env, **_FIXED_REMOTE_ENV}
    if not required.issubset(remote):
        expected_presence = dict.fromkeys(sorted(required), "present")
        actual_presence = {key: "present" for key in sorted(required) if key in remote}
        raise RuntimeSpecError(
            "devcontainer.json is missing fixed Sandbox environment: "
            + format_differences(expected_presence, actual_presence)
        )
    if any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in remote.items()
    ):
        raise RuntimeSpecError("devcontainer.json environment must contain strings only")
    _validate_gateway_environment(remote, record)
    if set(remote) - allowed_remote:
        raise RuntimeSpecError(
            "devcontainer.json contains unsupported Sandbox environment: "
            + format_differences(
                {"unsupported_environment_keys": []},
                {"unsupported_environment_keys": sorted(set(remote) - allowed_remote)},
            )
        )
    if any(remote.get(key) != value for key, value in fixed_remote.items()):
        raise RuntimeSpecError(
            "devcontainer.json fixed Sandbox environment has drifted: "
            + format_differences(fixed_remote, {key: remote.get(key) for key in fixed_remote})
        )
    from booley.runtime import auth_token

    try:
        # The record is the single source of truth: `_validate_credential_policy` requires
        # it to list the CLI app, so an app absent from it earns no credential key.
        allowed = frozenset().union(
            *(auth_token.allowed_credential_keys(cli, p) for cli, p in record.items())
        )
    except ValueError as exc:
        raise RuntimeSpecError("invalid Sandbox credential policy; refresh the Sandbox") from exc
    for key in auth_token.CREDENTIAL_ENV_KEYS:
        if key in remote and (key not in allowed or remote[key] != f"${{localEnv:{key}}}"):
            raise RuntimeSpecError("devcontainer.json credential environment has drifted")


def _validate_gateway_environment(remote: dict[str, Any], record: dict[str, str]) -> None:
    """Gateway settings are forwarded as host references, and only for Codex on the gateway."""
    gateway_keys = {key for key in remote if key.startswith("BOOLEY_GATEWAY_")}
    if record.get("codex") != GATEWAY_AUTH:
        if gateway_keys:
            raise RuntimeSpecError(
                "devcontainer.json forwards gateway environment but Codex is not on the "
                "gateway policy; refresh the Sandbox"
            )
        return
    token_keys = gateway_keys & {GATEWAY_TOKEN_ENV, GATEWAY_TOKEN_COMMAND_ENV}
    if (
        GATEWAY_URL_ENV not in gateway_keys
        or len(token_keys) != 1
        or gateway_keys - set(GATEWAY_FORWARDED_ENV)
        or any(remote[key] != f"${{localEnv:{key}}}" for key in gateway_keys)
    ):
        raise RuntimeSpecError(
            "devcontainer.json gateway environment has drifted: expected the gateway URL and "
            "exactly one token source, each a host reference; refresh the Sandbox"
        )


def _format_cli_record(record: Mapping[str, str]) -> str:
    return ", ".join(f"{cli}={policy}" for cli, policy in record.items()) or "none"


def _validate_credential_policy(
    spec: dict[str, Any], project: Path, project_data: Path, app: str, record: dict[str, str]
) -> None:
    """Check the spec's CLI set, per-CLI policies and credential seeds against ``[agent]``."""
    from booley.config.agent import BackendConfigError, project_credential_policies
    from booley.runtime import auth_token

    try:
        found = project_credential_policies(project, booley_dir=project_data, selected=app)
    except BackendConfigError as exc:
        parsed = exc.__cause__
        line = toml_error_line(parsed) if isinstance(parsed, tomllib.TOMLDecodeError) else None
        raise ProjectConfigError(
            f"booley.toml [agent] is invalid: {exc}", resolve_toml(project_data), line
        ) from exc
    # The set is recorded in [agent] clis order, which also fixes the name and volume order.
    expected = dict(found.policies) if app in found.clis else {}
    if app in auth_token.CREDENTIALS and app not in found.clis:
        raise RuntimeSpecError(
            f"Sandbox Agent CLI {app} is not in the Project's Agent CLIs "
            f"({_format_cli_record(found.policies)}; without [agent] clis only [agent] "
            "default is allowed)"
        )
    if list(record.items()) != list(expected.items()):
        raise RuntimeSpecError(
            f"Sandbox Agent CLIs {_format_cli_record(record)} differ from [agent] clis "
            f"{_format_cli_record(expected)}"
        )
    remote = spec.get("remoteEnv", {})
    primary = record[app] if app in record else found.policies[found.default]
    if (
        remote.get("BOOLEY_PRIMARY_AUTH") != primary
        or remote.get("BOOLEY_CREDENTIAL_SCHEMA") != auth_token.CREDENTIAL_SCHEMA
    ):
        raise RuntimeSpecError("Sandbox credential policy/schema has drifted")
    _validate_seed_targets(spec, record)


def _validate_seed_targets(spec: dict[str, Any], record: dict[str, str]) -> None:
    """Refuse any bind mount under ``AGENT_HOME`` except host skills and Codex's API-key seed."""
    from booley.runtime import auth_token
    from booley.runtime.session import devcontainer as dc

    codex_token_allowed = auth_token.APP_CODEX in record and auth_token.uses_stored_credential(
        auth_token.APP_CODEX, record[auth_token.APP_CODEX]
    )
    codex_token_target = dc.APP_TOKEN_SEED_TARGET[auth_token.APP_CODEX]
    skills_prefix = f"{dc.HOST_SKILLS_SIDECAR}/"
    home_prefix = f"{dc.AGENT_HOME}/"
    for raw in spec.get("mounts", []):
        fields = _mount_fields(raw)
        if fields.get("type") != "bind":
            continue
        target = fields.get("target", "")
        if target != dc.AGENT_HOME and not target.startswith(home_prefix):
            continue
        if target.startswith(skills_prefix):
            continue
        if target == codex_token_target and codex_token_allowed:
            continue
        raise RuntimeSpecError(
            "Sandbox credential seed violates Project auth policy; refresh the Sandbox"
        )


def _validate_t3_base_dir(container: dict[str, Any], project: Path) -> None:
    """T3 Code's base directory spelling is the one of this Project."""
    from booley.runtime.session import devcontainer as dc

    if container.get(T3_BASE_DIR_ENV) != t3_project_base_dir(dc.canonical_project_id(project)):
        raise RuntimeSpecError("T3 Code base directory environment differs from the Project's")


def _validate_environment(
    spec: dict[str, Any], license_environment: str | None, egress: str, project: Path
) -> None:
    container, remote = _environment_sections(spec)
    # Checked before the exact key set so a Sandbox issued before the shared
    # compiler cache gets the actionable refresh hint, not a generic key diff.
    issued_roots = (container.get(COMPILER_CACHE_ROOT_ENV), remote.get(COMPILER_CACHE_ROOT_ENV))
    if issued_roots != (ISSUED_COMPILER_CACHE_ROOT, ISSUED_COMPILER_CACHE_ROOT):
        raise RuntimeSpecError("Compiler-cache root differs from fixed Sandbox policy")
    if container.get(SANDBOX_IMAGE_ID_ENV) != spec.get("image"):
        raise RuntimeSpecError("Sandbox Image identity environment differs from the pinned image")
    allowed_container = {
        COMPILER_CACHE_ROOT_ENV,
        SANDBOX_IMAGE_ID_ENV,
        *git_identity_environment(GitIdentity("Dev", "dev@localhost")),
    }
    if license_environment is not None:
        allowed_container.add("XILINXD_LICENSE_FILE")
    if egress == "unproxied":
        # Its value was already checked by _validate_egress_mode.
        allowed_container.add("BOOLEY_EGRESS")
    cli_record = _spec_cli_record(spec)
    if cli_record:  # T3 Code's state volume is issued; checked before the key set, as above
        _validate_t3_base_dir(container, project)
        allowed_container.add(T3_BASE_DIR_ENV)
    if "TZ" in container:
        zone = as_str(container["TZ"])
        if zone is None or not is_iana_zone(zone):
            raise RuntimeSpecError("devcontainer.json TZ is not an IANA zone name")
        allowed_container.add("TZ")
    if set(container) != allowed_container:
        raise RuntimeSpecError(
            "devcontainer.json contains unsupported container environment: "
            + format_differences(
                {"container_environment_keys": sorted(allowed_container)},
                {"container_environment_keys": sorted(container)},
            )
        )
    _validate_remote_environment(remote, egress, cli_record)
    expected = license_environment
    actual = container.get("XILINXD_LICENSE_FILE")
    if actual != expected:
        raise RuntimeSpecError("XILINXD_LICENSE_FILE differs from the host License Profile")


def _validate_lifecycle(spec: dict[str, Any]) -> None:
    for key in ("postCreateCommand", "postStartCommand"):
        if spec.get(key) not in _ACCEPTED_FIXED_START_TAILS:
            raise RuntimeSpecError(f"devcontainer.json {key} differs from fixed Booley policy")


def _validate_overlaps(mounts: list[str]) -> None:
    protected = {DEVCONTAINER_TARGET, CONTAINER_TARGET}
    for raw in mounts:
        target = _mount_target(raw)
        if not target:
            continue
        for root in protected:
            if target.startswith(root.rstrip("/") + "/"):
                raise RuntimeSpecError(f"mount overlaps protected target: {target}")


def _validate_mount_surfaces(mounts: list[str], project_data_workspace_target: str | None) -> None:
    """Reject broad authority mounts and writable host binds outside fixed state."""
    writable_targets = {BOOLEY_DIR_TARGET}
    if project_data_workspace_target is not None:
        writable_targets.add(project_data_workspace_target)
    forbidden = {"/", "/var/run/docker.sock", "/run/docker.sock", "/root", "/home"}
    for raw in mounts:
        fields = _mount_fields(raw)
        target = fields.get("target", "")
        kind = fields.get("type")
        if target in forbidden or target.startswith("/root/"):
            raise RuntimeSpecError(f"devcontainer.json exposes forbidden host authority: {target}")
        if kind == "bind" and target not in writable_targets and not raw.endswith(",readonly"):
            raise RuntimeSpecError(f"host bind must be read-only: {target}")
        if "readonly=false" in raw:
            raise RuntimeSpecError(f"host bind explicitly disables read-only policy: {target}")


def _validate_bind_sources(mounts: list[str]) -> None:
    """Reject an issued spec that Docker cannot instantiate on this host."""
    for raw in mounts:
        fields = _mount_fields(raw)
        if fields.get("type") != "bind":
            continue
        source = fields.get("source", "")
        target = fields.get("target", "")
        if not source:
            raise RuntimeSpecError(f"generated bind source for {target} is missing: {source!r}")
        if not target:
            raise RuntimeSpecError(f"generated bind target for {source} is missing: {target!r}")
        host_path = host_path_from_docker_mount(source)
        if host_path is None:
            raise RuntimeSpecError(
                f"generated bind source for {target} is unavailable: {source}: "
                "Docker path has no native host mapping"
            )
        try:
            host_path.stat()
        except FileNotFoundError:
            raise RuntimeSpecError(
                f"generated bind source for {target} is missing: {source}"
            ) from None
        except OSError as exc:
            raise RuntimeSpecError(
                f"generated bind source for {target} is unavailable: {source}: {exc}"
            ) from exc


def _is_external_booley_dir(project: Path, candidate: Path) -> bool:
    if candidate.absolute() == (project / ".booley").absolute():
        return False
    normalized = Path(os.path.normpath(candidate))
    if not normalized.is_relative_to(project):
        try:
            if candidate.name == ".booley" and candidate.parent.resolve() == project:
                return False
        except (OSError, RuntimeError):
            pass
        return True
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return True
    return not resolved.is_relative_to(project)


def reject_external_booley_dir(project_root: Path) -> None:
    """Refuse a host ``BOOLEY_DIR`` outside *project_root* before any image work."""
    project = project_root.resolve(strict=True)
    configured = os.environ.get("BOOLEY_DIR")
    if not configured:
        return
    candidate = Path(configured).expanduser()
    if not candidate.is_absolute():
        raise RuntimeSpecError("BOOLEY_DIR must be an absolute host path")
    if _is_external_booley_dir(project, candidate):
        raise RuntimeSpecError(
            f"Sandbox does not support an external host BOOLEY_DIR={configured} "
            f"(outside Project Root {project}); move the Booley Directory to "
            f"{project / '.booley'} and unset BOOLEY_DIR"
        )


def _reject_external_issued_source(project: Path, source: str | None) -> None:
    if source and _is_external_booley_dir(project, Path(source)):
        raise RuntimeSpecError(
            f"external Booley Directory {source} is outside Project Root {project}; "
            f"move the Booley Directory to {project / '.booley'} and reissue the Sandbox"
        )


def authorized_project_data_source(project_root: Path) -> Path:
    """Return the sole host-authorized Booley Directory for issuance."""
    project = project_root.resolve(strict=True)
    reject_external_booley_dir(project)
    _require_current_project_layout(project)
    configured = os.environ.get("BOOLEY_DIR")
    if configured:
        candidate = Path(configured).expanduser()
    else:
        candidate = project / ".booley"
    source = _validate_project_data_bind_source(project, candidate)
    if configured:
        _validate_selected_project_data(source)
    return source


def _load_sandbox_config(toml_path: Path) -> dict:
    """Read the ``[sandbox]`` table from booley.toml, or {} if unreadable."""
    if toml_path.is_file():
        try:
            with toml_path.open("rb") as f:
                return tomllib.load(f).get("sandbox", {}) or {}
        except (OSError, tomllib.TOMLDecodeError):
            return {}
    return {}


def _project_sandbox_config(
    project_root: Path, project_data_source: Path | None = None
) -> SandboxConfig:
    """Return the project's parsed ``[sandbox]`` table (defaults when absent).

    Parsed through ``parse_sandbox_config`` so legacy tier tables /
    ``memory_tiers`` keys get their retirement warning here too.
    """
    from booley.config.agent import parse_sandbox_config

    toml_path = resolve_toml(project_data_source or authorized_project_data_source(project_root))
    if not toml_path.is_file():
        return SandboxConfig()
    try:
        with toml_path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return SandboxConfig()
    return parse_sandbox_config(data)


def _project_mask_paths(
    project_root: Path, project_data_source: Path | None = None
) -> tuple[list[str], str]:
    """Validated ``[sandbox].mask_paths`` — workspace subtrees to hide.

    Workspace-root-relative POSIX paths the Sandbox must NOT see
    (oracle artifacts, competing lanes, private notes): each becomes a
    read-only bind of an always-empty host dir over the path's container view
    (both views, for a ``.booley/`` subtree — see
    :func:`booley.runtime.session.devcontainer._mask_mounts`). An invalid knob is
    reported (as the returned warning) and ignored AS A WHOLE. A partially applied
    mask list would leave the user believing a path is hidden when it is not,
    which is worse than masking nothing loudly.
    """
    toml_path = resolve_toml(project_data_source or authorized_project_data_source(project_root))
    raw = _load_sandbox_config(toml_path).get("mask_paths")
    error = dc.mask_paths_error(raw)
    if error:
        return [], f"{error} — no paths will be masked from the container"
    return list(raw or []), ""


def _mask_source_dir() -> Path:
    """Host path of the always-empty dir ``mask_paths`` binds over targets.

    Lives under Booley's per-user config dir (beside the ``booley auth``
    store) so it is host-global, never inside a workspace, and can never
    accumulate content of its own. Pure path math: issuing a spec that binds it
    creates it (:func:`_create_mask_source`), because docker's ``--mount`` (unlike
    ``-v``) refuses a missing bind source at container create.
    """
    return config_dir() / "empty-mask"


def _select_agent_app(project_root: Path, project_data_source: Path | None = None) -> str:
    """Return the project's declared agent app, never one inferred from the host."""
    config_path = resolve_toml(project_data_source or authorized_project_data_source(project_root))
    if config_path.is_file():
        with config_path.open("rb") as config_file:
            config = tomllib.load(config_file)
        agent = config.get("agent", {})
        provider = parse_agent_section(agent if isinstance(agent, dict) else {}).default
        if provider in AGENT_CLIS:
            return provider
    return dc.APP_NONE


def _resolve_host_skills_sources(
    project_root: Path, project_data_source: Path | None = None
) -> list[tuple[str, str]]:
    """Return ``(name, docker_source)`` pairs for the user's HOST agent skills.

    Gated on ``[sandbox] mount_host_skills``. Scans the two host skill dirs an
    agent app reads — ``~/.claude/skills`` (Claude) and ``~/.agents/skills``
    (Codex) — and, for every entry that resolves to a real skill directory
    (has a ``SKILL.md``), returns its REAL path for a read-only bind. Symlinks
    are resolved on the host here precisely because the container never mounts
    their targets: binding ``~/.claude/skills`` (all symlinks in a typical
    install) verbatim would dangle every entry.

    Booley's own built-ins are excluded two ways — by name and by resolved
    path under the packaged skills dir — so the in-image copy is never shadowed
    by a stale host symlink, and the container's built-ins always win. Entries
    are de-duplicated by skill name (first dir scanned wins) and by real path.
    """
    raw = _load_sandbox_config(
        resolve_toml(project_data_source or authorized_project_data_source(project_root))
    )
    if not bool(raw.get("mount_host_skills", False)):
        return []

    home = Path.home()
    builtin_dir = skills_dir().resolve() if skills_dir().is_dir() else None
    builtin_names = {d.name for d in skills_dir().iterdir()} if builtin_dir else set()

    pairs: list[tuple[str, str]] = []
    seen_names: set[str] = set(builtin_names)
    seen_paths: set[Path] = set()
    # Claude's dir first, then Codex's — a name in both resolves to Claude's copy.
    for skills_dir_host in (home / ".claude" / "skills", home / ".agents" / "skills"):
        if not skills_dir_host.is_dir():
            continue
        for entry in sorted(skills_dir_host.iterdir()):
            if entry.name in seen_names:
                continue
            try:
                real = entry.resolve(strict=True)  # follows symlinks; skips dangling
            except (OSError, RuntimeError):
                continue
            if not real.is_dir() or not (real / "SKILL.md").is_file():
                continue
            # A host link into the packaged skills dir is a built-in already baked
            # into the image — never re-mount it from the host.
            if builtin_dir and (real == builtin_dir or builtin_dir in real.parents):
                continue
            if is_booley_qa_skill_path(real):
                continue
            if real in seen_paths:
                continue
            seen_names.add(entry.name)
            seen_paths.add(real)
            pairs.append((entry.name, docker_mount_path(real)))
    return pairs


@dataclass(frozen=True, slots=True)
class SandboxSpecSources:
    project_root: Path
    app: str
    nangate_pdk_root: Path | None
    runtime_image_id: str | None
    credential_plans: tuple[auth_token.CredentialPlan, ...]
    host_skills: tuple[tuple[str, str], ...]
    mask_paths: tuple[str, ...]
    project_data_source: Path
    memory: str
    memory_swap: str
    timezone: str
    legacy_subscription_clis: frozenset[str] = frozenset()
    mask_paths_warning: str = ""

    def _build(self, inputs: _SessionSpecInputs) -> dict:
        if inputs.project_data_source != self.project_data_source:
            raise RuntimeError(
                "authorized Booley Directory changed during specification preparation"
            )
        trusted_eda_mounts = list(inputs.trusted_eda_mounts)
        if isinstance(self.nangate_pdk_root, Path):
            trusted_eda_mounts.append(
                (docker_mount_path(self.nangate_pdk_root), NANGATE_PDK_TARGET)
            )
        return dc.build_devcontainer_spec(
            self.app,
            cli_seeds=[_cli_seeds(plan) for plan in self.credential_plans],
            image=self.runtime_image_id or project_sandbox_image(self.project_root),
            booley_dir_source=docker_mount_path(inputs.project_data_source),
            project_id=dc.canonical_project_id(self.project_root),
            mcp_start_command=dc.mcp_post_start_command(),
            memory=self.memory,
            memory_swap=self.memory_swap,
            host_skills=list(self.host_skills),
            trusted_eda_mounts=trusted_eda_mounts,
            protected_devcontainer_source=docker_mount_path(
                self.project_root.resolve() / ".devcontainer"
            ),
            fixed_container_env=dict(inputs.fixed_container_environment) or None,
            mask_paths=list(self.mask_paths),
            mask_source=docker_mount_path(_mask_source_dir()) if self.mask_paths else "",
            local_timezone=self.timezone,
            egress=inputs.egress,
            legacy_clis=self.legacy_subscription_clis,
        )


def _legacy_subscription_clis(project_root: Path) -> frozenset[str]:
    """The CLIs whose on-disk spec mounts the pre-shared ``-subscription`` state volume.

    A missing, unreadable or non-JSON spec has none.
    """
    try:
        spec = json.loads(dc.devcontainer_path(project_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset()
    mounts = as_str_list((as_dict(spec, default={}) or {}).get("mounts"))
    return dc.legacy_subscription_clis(mounts, dc.canonical_project_id(project_root))


def _cli_seeds(plan: auth_token.CredentialPlan) -> dc.CliSeeds:
    """The docker-path sources behind one Agent CLI's credential plan."""
    return dc.CliSeeds(
        plan,
        token_source=docker_mount_path(plan.token_seed) if plan.token_seed else None,
        gateway_env=_gateway_env_keys(plan),
    )


def _gateway_env_keys(plan: auth_token.CredentialPlan) -> tuple[str, ...]:
    """The host gateway variables a Codex-on-the-gateway plan forwards; none otherwise."""
    if plan.app != "codex" or plan.policy != GATEWAY_AUTH:
        return ()
    try:
        return gateway_forwarded_keys(os.environ)
    except GatewayConfigError as exc:
        raise RuntimeSpecError(
            f"Codex uses the gateway: {exc}; export the gateway settings before issuing the Sandbox"
        ) from exc


def _credential_plans(
    app: str, project_root: Path, source: Path
) -> tuple[auth_token.CredentialPlan, ...]:
    """One plan per Agent CLI the Project allows, each under its own ``[agent.auth]`` policy.

    ``none`` gets its single plan under the default policy, which only carries that
    policy into the spec. A CLI whose host credentials conflict with its policy
    fails the whole issuance, naming it.
    """
    from booley.config.agent import project_credential_policies

    found = project_credential_policies(project_root, booley_dir=source, selected=app)
    if app in auth_token.CREDENTIALS and app not in found.clis:
        raise RuntimeSpecError(
            f"{app} is not in [agent] clis {list(found.clis)}; add it there or choose a listed CLI"
        )
    # ``none`` seeds nothing, so its single plan only carries the default policy.
    clis = found.clis if app in found.clis else (app,)
    plans = []
    for cli in clis:
        policy = found.policies.get(cli, found.policies[found.default])
        try:
            plans.append(auth_token.credential_plan(cli, policy, include_login_file=False))
        except ValueError as exc:
            raise RuntimeSpecError(
                f"{cli} credentials conflict with auth = '{policy}': {exc}; remove the conflict"
            ) from exc
    return tuple(plans)


def current_sandbox_spec_sources(
    project_root: Path,
    image_id: str | None,
    *,
    agent_app: str | None = None,
    nangate_pdk_root: Path | None = None,
) -> SandboxSpecSources:
    """The sources a Sandbox spec is built from today, for one Project Root and image.

    ``agent_app=None`` selects the ``[agent]`` default. ``nangate_pdk_root`` is the
    Nangate cache to mount; ``None`` mounts none.
    """
    source = authorized_project_data_source(project_root)
    app = agent_app or _select_agent_app(project_root, source)
    sandbox = _project_sandbox_config(project_root, source)
    mask_paths, mask_paths_warning = _project_mask_paths(project_root, source)
    memory_swap = ""
    if sandbox.memory:
        try:
            host = probe_docker_host_memory(image_id or project_sandbox_image(project_root))
        except DockerImageError as exc:
            raise RuntimeSpecError(str(exc)) from exc
        memory_swap = memory_swap_limit(sandbox.memory, sandbox.swap, host.swap_bytes)
    return SandboxSpecSources(
        credential_plans=_credential_plans(app, project_root, source),
        project_root=project_root,
        app=app,
        nangate_pdk_root=nangate_pdk_root,
        runtime_image_id=image_id,
        host_skills=tuple(_resolve_host_skills_sources(project_root, source)),
        mask_paths=tuple(mask_paths),
        project_data_source=source,
        memory=sandbox.memory,
        memory_swap=memory_swap,
        timezone=detect_host_timezone(),
        legacy_subscription_clis=_legacy_subscription_clis(project_root),
        mask_paths_warning=mask_paths_warning,
    )


def _validate_project_data_bind_source(project: Path, candidate: Path) -> Path:
    try:
        return _validate_project_data_source(project, candidate)
    except RuntimeSpecError as exc:
        source = docker_mount_path(candidate)
        raise RuntimeSpecError(
            f"generated bind source for {BOOLEY_DIR_TARGET} could not be validated: {source}: {exc}"
        ) from exc


def _require_current_project_layout(project: Path) -> None:
    from booley.core.booley_layout import BooleyLayoutError, require_current_layout

    try:
        require_current_layout(project)
    except BooleyLayoutError as exc:
        raise RuntimeSpecError(str(exc)) from exc


def _validate_selected_project_data(source: Path) -> None:
    from booley.core.booley_layout import BooleyLayoutError, validate_selection

    try:
        validate_selection(source)
    except BooleyLayoutError as exc:
        raise RuntimeSpecError(str(exc)) from exc


def _validate_project_data_source(project: Path, candidate: Path) -> Path:
    if not candidate.is_absolute():
        raise RuntimeSpecError("BOOLEY_DIR must be an absolute host path")
    _reject_external_issued_source(project, str(candidate))
    if any(char == "," or ord(char) < 32 for char in str(candidate)):
        raise RuntimeSpecError("Booley Directory path contains unsafe Docker mount grammar")
    if any(p.is_symlink() for p in candidate.parents):
        raise RuntimeSpecError(
            "Booley Directory mount source or its ancestry must not be a symlink"
        )
    if candidate.is_symlink():
        if candidate.absolute() == (project / ".booley").absolute():
            raise RuntimeSpecError(str(SymlinkedBooleyDirError(candidate)))
        raise RuntimeSpecError(
            "Booley Directory mount source or its ancestry must not be a symlink"
        )
    try:
        source = candidate.resolve(strict=True)
        info = source.stat()
    except (OSError, RuntimeError) as exc:  # Python < 3.13 reports a link loop as RuntimeError
        raise RuntimeSpecError(
            f"Booley Directory mount source is unavailable: {candidate}: {exc}"
        ) from exc
    if not source.is_dir():
        raise RuntimeSpecError(f"Booley Directory mount source is not a directory: {source}")
    home = Path.home().resolve()
    broad = source == Path(source.anchor) or source == home or source.parent == Path(source.anchor)
    local = source == project / ".booley"
    overlaps = (
        source == project or source in project.parents or (project in source.parents and not local)
    )
    if broad or overlaps:
        raise RuntimeSpecError(
            f"Booley Directory mount source is too broad or overlaps the Project: {source}"
        )
    if os.name != "nt" and info.st_uid != os.getuid():
        raise RuntimeSpecError(
            f"Booley Directory mount source is not owned by the host user: {source}"
        )
    return source


def _pin_project_data_mount(
    spec: dict[str, Any], expected_source: str, project: Path, project_data: Path
) -> None:
    mounts = spec.get("mounts")
    if not isinstance(mounts, list) or any(not isinstance(item, str) for item in mounts):
        raise RuntimeSpecError("devcontainer.json mounts must be a list of strings")
    # The builder binds the authorized source as its one Booley Directory mount;
    # `index` raises ValueError if that stops holding.
    index = mounts.index(f"source={expected_source},target={BOOLEY_DIR_TARGET},type=bind")
    shadow_target = _project_data_shadow_target(project, project_data)
    assert shadow_target is not None
    shadow_source = expected_source
    mounts.insert(index + 1, f"source={shadow_source},target={shadow_target},type=bind")
    if _project_data_alias_capable(_resolve_image_id(str(spec.get("image", "")))):
        mounts[:] = [
            raw
            for raw in mounts
            if _mount_target(raw) != BOOLEY_DIR_TARGET
            and not str(_mount_target(raw)).startswith(f"{BOOLEY_DIR_TARGET}/")
        ]


def _pin_devcontainer_mount(spec: dict[str, Any], project: Path) -> None:
    """Canonicalize the protected definition bind to Docker's host path form."""
    mounts = spec.get("mounts")
    if not isinstance(mounts, list) or any(not isinstance(item, str) for item in mounts):
        raise RuntimeSpecError("devcontainer.json mounts must be a list of strings")
    source = project.resolve() / ".devcontainer"
    if source.is_symlink():
        raise RuntimeSpecError(f"cannot protect .devcontainer: {source} is a symlink")
    indexes = [
        index for index, raw in enumerate(mounts) if _mount_target(raw) == DEVCONTAINER_TARGET
    ]
    if len(indexes) != 1:
        raise RuntimeSpecError(
            f"trusted target {DEVCONTAINER_TARGET} must have one exact read-only bind"
        )
    index = indexes[0]
    canonical = expected_devcontainer_mount(project)
    allowed = {f"source={source},target={DEVCONTAINER_TARGET},type=bind,readonly", canonical}
    if mounts[index] not in allowed:
        raise RuntimeSpecError(
            f"trusted target {DEVCONTAINER_TARGET} must have one exact read-only bind"
        )
    mounts[index] = canonical


def _mount_t3_policy(spec: dict[str, Any], policy_sha256: str) -> None:
    """Mount the digest-addressed T3 Code policy before the final mount."""
    spec["mounts"].insert(-1, expected_t3_policy_mount(policy_sha256))


def _project_data_shadow_target(project: Path, source: Path) -> str | None:
    try:
        relative = source.relative_to(project)
    except ValueError:
        return None
    return f"/work/{relative.as_posix()}"


def _pin_initialize_command(project: Path, spec: dict[str, Any]) -> None:
    executable = _find_trusted_validator(project)
    if executable is None:
        raise RuntimeSpecError(
            "cannot resolve the trusted host Booley executable; restore the "
            "canonical installed Booley launcher or add its scripts directory to PATH"
        )
    spec["initializeCommand"] = initialize_command(str(executable))


def _validate_initialize_command(project: Path, raw: object) -> None:
    if not isinstance(raw, list) or len(raw) != 5 or raw[1:] != initialize_command()[1:]:
        raise RuntimeSpecError("devcontainer.json has no fixed host validation command")
    executable = Path(raw[0]) if isinstance(raw[0], str) else Path()
    if not _trusted_validator(executable, project):
        raise RuntimeSpecError("host Booley executable is not a trusted absolute path")


def _initialize_executable(spec: dict[str, Any]) -> Path:
    raw = spec.get("initializeCommand")
    if not isinstance(raw, list) or not raw or not isinstance(raw[0], str):
        raise RuntimeSpecError("devcontainer.json has no fixed host validation command")
    return Path(raw[0])


def _validator_script_directories() -> tuple[Path, ...]:
    """Supported interpreter-owned script directories outside ``PATH``."""
    directories = [Path(sysconfig.get_path("scripts"))]
    try:
        user_scheme = sysconfig.get_preferred_scheme("user")
        directories.append(Path(sysconfig.get_path("scripts", scheme=user_scheme)))
    except (KeyError, TypeError, ValueError):
        pass
    return tuple(dict.fromkeys(directory.resolve() for directory in directories))


def _invoked_validator_candidate() -> Path | None:
    """Return the invoked ``booley`` launcher, restoring its Windows suffix."""
    invoked = Path(sys.argv[0])
    name = invoked.name.casefold()
    if not invoked.is_absolute() or name not in {"booley", "booley.exe"}:
        return None
    if _IS_WINDOWS and name == "booley" and not invoked.exists():
        return invoked.with_suffix(".exe")
    return invoked


def _path_validator_candidates() -> tuple[Path, ...]:
    """Return every ``booley`` location represented by ``PATH`` in order."""
    names = ("booley.exe", "booley") if os.name == "nt" else ("booley",)
    return tuple(
        dict.fromkeys(
            Path(directory) / name
            for directory in os.environ.get("PATH", "").split(os.pathsep)
            if directory
            for name in names
        )
    )


def _is_executable_file(candidate: Path) -> bool:
    """Return whether a candidate exists and could win command resolution."""
    try:
        return candidate.is_file() and os.access(candidate, os.X_OK)
    except OSError:
        return False


def _find_trusted_validator(project: Path) -> Path | None:
    """Select the first trusted installed ``booley``, including off-PATH installs."""
    invoked = _invoked_validator_candidate()
    if invoked is not None:
        return _resolve_trusted_validator(invoked, project)
    path_candidates = _path_validator_candidates()
    for candidate in path_candidates:
        canonical = _resolve_trusted_validator(candidate, project)
        if canonical is not None:
            return canonical
    shell_candidate = shutil.which("booley")
    if shell_candidate:
        canonical = _resolve_trusted_validator(Path(shell_candidate), project)
        if canonical is not None:
            return canonical
    if shell_candidate or any(_is_executable_file(candidate) for candidate in path_candidates):
        return None
    for directory in _validator_script_directories():
        candidate = directory / ("booley.exe" if os.name == "nt" else "booley")
        canonical = _resolve_trusted_validator(candidate, project)
        if canonical is not None:
            return canonical
    return None


def _resolve_trusted_validator(executable: Path, project: Path) -> Path | None:
    """Canonicalize a discovered launcher, then validate the executable it names."""
    try:
        canonical = executable.resolve(strict=True)
    except OSError:
        return None
    return canonical if _trusted_validator(canonical, project) else None


def _trusted_validator(executable: Path, project: Path) -> bool:
    """Require a canonical executable under a host-owned installation prefix."""
    try:
        canonical = executable.resolve(strict=True)
    except OSError:
        return False
    if (
        not executable.is_absolute()
        or canonical != executable
        or not canonical.is_file()
        or not os.access(canonical, os.X_OK)
        or project == canonical
        or project in canonical.parents
    ):
        return False
    prefix_anchors = _validator_prefix_anchors()
    anchor = next(
        (
            trusted_anchor
            for prefix, trusted_anchor in prefix_anchors.items()
            if canonical.parent == prefix and project not in prefix.parents
        ),
        None,
    )
    if anchor is None:
        return False
    if os.name == "nt":
        return True
    return _secure_validator_ancestry(canonical, anchor)


def _validator_prefix_anchors() -> dict[Path, Path]:
    home = Path.home().resolve()
    environment = Path(sys.prefix).resolve()
    environment_anchor = (
        home if environment == home or home in environment.parents else environment
    )
    anchors = {
        (home / ".local" / "bin").resolve(): home,
        Path("/usr/local/bin").resolve(): Path("/usr").resolve(),
        Path("/usr/bin").resolve(): Path("/usr").resolve(),
        Path("/bin").resolve(): Path("/usr").resolve(),
        (environment / ("Scripts" if os.name == "nt" else "bin")).resolve(): environment_anchor,
    }
    for directory in _validator_script_directories():
        if directory == home or home in directory.parents:
            anchors[directory] = home
    return anchors


def _secure_validator_ancestry(executable: Path, anchor: Path) -> bool:
    """Reject validator replacement by an untrusted owner or writable ancestry."""
    current_uid = os.geteuid()
    path = executable
    while True:
        try:
            info = path.stat(follow_symlinks=False)
        except OSError:
            return False
        mode = stat.S_IMODE(info.st_mode)
        if info.st_uid not in {0, current_uid} or mode & stat.S_IWOTH:
            return False
        if mode & stat.S_IWGRP and not _private_primary_group(info.st_gid, current_uid):
            return False
        if path == anchor:
            return True
        if anchor not in path.parents:
            return False
        path = path.parent


def _private_primary_group(group_id: int, user_id: int) -> bool:
    """Return whether *group_id* is the current user's exclusive primary group."""
    import grp
    import pwd

    try:
        account = pwd.getpwuid(user_id)
        group = grp.getgrgid(group_id)
        primary_users = {entry.pw_name for entry in pwd.getpwall() if entry.pw_gid == group_id}
    except (KeyError, OSError):
        return False
    return (
        group_id == account.pw_gid
        and primary_users == {account.pw_name}
        and set(group.gr_mem).issubset({account.pw_name})
    )


def _require_project_data_source(source: str | None) -> Path:
    """Return the host-authorized Booley Directory mount source, or refuse its absence."""
    if not source:
        raise RuntimeSpecError("host issuance lacks an authorized Booley Directory mount source")
    return Path(source)


def _require_project_data_mount(
    mounts: list[str], source: str | None, project_root: Path, *, layout: str = "legacy"
) -> str:
    project = _require_project_data_source(source)
    canonical = _validate_project_data_bind_source(project_root, project)
    if canonical != project:
        raise RuntimeSpecError("issued Booley Directory mount source is no longer canonical")
    expected_source = docker_mount_path(project)
    expected = f"source={expected_source},target={BOOLEY_DIR_TARGET},type=bind"
    matches = [item for item in mounts if _mount_target(item) == BOOLEY_DIR_TARGET]
    if layout == "canonical-alias":
        if project != project_root / ".booley":
            raise RuntimeSpecError(
                "canonical alias layout requires checkout-local Booley Directory"
            )
        if any(
            _mount_target(raw) == BOOLEY_DIR_TARGET
            or str(_mount_target(raw)).startswith(f"{BOOLEY_DIR_TARGET}/")
            for raw in mounts
        ):
            raise RuntimeSpecError("canonical alias layout forbids alias-subtree mounts")
    elif layout != "legacy" or matches != [expected]:
        raise RuntimeSpecError("Booley Directory target must have one exact host-authorized bind")
    shadow_target = _project_data_shadow_target(project_root, project)
    assert shadow_target is not None
    expected_shadow = f"source={expected_source},target={shadow_target},type=bind"
    shadows = [item for item in mounts if _mount_target(item) == shadow_target]
    if shadows != [expected_shadow] or (
        layout != "canonical-alias" and mounts.index(expected_shadow) < mounts.index(expected)
    ):
        raise RuntimeSpecError(
            "Booley Directory workspace view must be pinned by the exact host-authorized bind"
        )
    return shadow_target


def _validate_state_volume(mounts: list[str], record: dict[str, str], project: Path) -> None:
    """One state volume per allowed CLI, in record order, then T3 Code's when any is allowed.

    No other volume is mounted, and nothing else at or under a state dir.
    """
    from booley.runtime.session import devcontainer as dc

    project_id = dc.canonical_project_id(project)
    legacy = dc.legacy_subscription_clis(mounts, project_id)
    expected = [
        str(dc.state_volume_mount(cli, project_id, policy, legacy=cli in legacy))
        for cli, policy in record.items()
    ]
    targets = {f"{dc.AGENT_HOME}/.claude", f"{dc.AGENT_HOME}/.codex", T3_BASE_DIR}
    if record:
        expected.append(dc.t3_state_volume_mount(project_id))
    # A volume other than an expected one may hold a login copied for a dropped CLI or
    # another Project; a bind at or under a state dir would shadow what the volume owns.
    stray = [
        raw
        for raw in mounts
        if raw not in expected
        and (
            # ``docker run --mount`` treats a mount with no type as a volume.
            _mount_fields(raw).get("type", "volume") == "volume"
            or any(_mount_target(raw).startswith(f"{t}/") for t in targets)
        )
    ]
    actual = [raw for raw in mounts if _mount_target(raw) in targets]
    if actual != expected or stray:
        raise RuntimeSpecError("persistent agent state is not scoped to the canonical Project")


def _require_exact_readonly_mount(mounts: list[str], expected: str, *, last: bool = False) -> None:
    target = _mount_target(expected)
    matches = [item for item in mounts if _mount_target(item) == target]
    if matches != [expected] or "readonly=false" in expected:
        raise RuntimeSpecError(f"trusted target {target} must have one exact read-only bind")
    if last and mounts[-1] != expected:
        raise RuntimeSpecError(f"trusted target {target} must be the final mount")


def _mount_target(raw: str) -> str:
    return _mount_fields(raw).get("target", "")


def _mount_fields(raw: str) -> dict[str, str]:
    """Parse Booley's unquoted lowercase Docker mount grammar without ambiguity."""
    fields = {}
    for field in raw.split(","):
        key, separator, value = field.partition("=")
        if '"' in field or key != key.lower():
            raise RuntimeSpecError("mount fields must use canonical lowercase unquoted grammar")
        if not separator:
            continue
        if key == "src":
            key = "source"
        if key in {"target", "dst", "destination"}:
            key = "target"
            value = posixpath.normpath("/" + value.lstrip("/")) if value.startswith("/") else value
        if key in fields:
            raise RuntimeSpecError("mount has conflicting or repeated fields")
        fields[key] = value
    if fields.get("type", "") != fields.get("type", "").lower():
        raise RuntimeSpecError("mount type must use canonical lowercase grammar")
    return fields


def _create_mask_source(spec: dict[str, Any]) -> None:
    """Create the empty mask source when *spec* binds it, before the spec is written."""
    empty = _mask_source_dir()
    bound = docker_mount_path(empty)
    if not any(_mount_fields(raw).get("source") == bound for raw in spec.get("mounts", ())):
        return
    try:
        stamp_store().private.ensure_directory()  # private config chain first: mkdir would open it up
        empty.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeSpecError(f"cannot create the empty mask source {empty}: {exc}") from exc


def _runtime_authority_error(spec: dict[str, Any], exc: Exception) -> RuntimeSpecError:
    """Add sealed bind context when Vivado authority fails before mount validation."""
    cause = exc.__cause__ if exc.__cause__ is not None else exc
    mounts = spec.get("mounts")
    if isinstance(cause, authority.InstallationValidationError) and isinstance(mounts, list):
        sources = [
            fields.get("source", "")
            for raw in mounts
            if isinstance(raw, str)
            and (fields := _mount_fields(raw)).get("type") == "bind"
            and fields.get("target") == CONTAINER_TARGET
        ]
        if len(sources) == 1 and sources[0]:
            return RuntimeSpecError(
                f"generated bind source for {CONTAINER_TARGET} could not be validated: "
                f"{sources[0]}: {cause}"
            )
    return RuntimeSpecError(str(exc))


def _resolve_image_id(image: str) -> str:
    from booley.runtime import host_docker as docker

    try:
        value = docker.image_id(image)
    except docker.ImageInspectError as exc:
        raise RuntimeSpecError(str(exc)) from exc
    if not value:
        raise RuntimeSpecError(f"cannot resolve Sandbox Image to an immutable ID: {image}")
    return value


def _keeper_image_id(keeper: str) -> str | None:
    """Return the keeper tag's image ID, ``None`` when the keeper is absent.

    Unlike :func:`_resolve_image_id`, absence returns ``None`` instead of raising.
    A Docker failure is never read as "absent": it raises ``RuntimeSpecError``
    naming the keeper, so callers cannot report a missing keeper or retag one
    because Docker was unreachable.
    """
    from booley.runtime import host_docker as docker

    try:
        return docker.image_id(keeper)
    except docker.ImageInspectError as exc:
        raise RuntimeSpecError(
            f"cannot inspect issued Sandbox Image keeper {keeper}: {exc}"
        ) from exc


def _retain_issued_image(issuance: Issuance) -> None:
    """Make the issuance survive container deletion and Docker image pruning.

    The keeper is project-scoped and intentionally mutable: reissuing a project
    moves this one private tag to the newly approved immutable ID. Runtime specs
    and stamps continue to use the ID itself as their authority boundary.
    """
    from booley.runtime import host_docker as docker

    retained_id = _keeper_image_id(issuance.keeper_image)
    if retained_id == issuance.image_id:
        return
    try:
        docker.tag_image(issuance.image_id, issuance.keeper_image)
    except RuntimeError as exc:
        raise RuntimeSpecError(str(exc)) from exc
    if _keeper_image_id(issuance.keeper_image) != issuance.image_id:
        raise RuntimeSpecError("issued Sandbox Image keeper could not be verified")


def _validate_image_contract(image_id: str) -> None:
    """Inspect the fixed compatibility contract without executing image code."""
    with tempfile.TemporaryDirectory(prefix="booley-image-contract-") as raw:
        root = Path(raw)
        _copy_from_image(
            image_id,
            {
                "/usr/local/bin/vivado": root / "vivado-wrapper",
                "/usr/lib/x86_64-linux-gnu/libudev.so.1": root / "libudev.so.1",
                "/usr/lib/x86_64-linux-gnu/libpixman-1.so.0": root / "libpixman-1.so.0",
                "/usr/lib/locale/locale-archive": root / "locale-archive",
            },
            refusal="Sandbox Image does not satisfy the built-in "
            "Vivado compatibility contract ({source} is unavailable)",
        )
        try:
            eda_requirements.validate_image_observations(root)
        except eda_requirements.SessionRequirementsError as exc:
            raise RuntimeSpecError(str(exc)) from exc


def _copy_from_image(image_id: str, sources: Mapping[str, Path], *, refusal: str) -> None:
    """Copy files out of an image through an inert container, running no image code.

    *refusal* is the message for a file that cannot be copied; ``{source}`` names it.
    """
    from booley.runtime import host_docker as docker

    created = docker.run_docker(
        [
            "container",
            "create",
            "--network",
            "none",
            "--read-only",
            "--user",
            "65534:65534",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--entrypoint",
            "/bin/false",
            image_id,
        ],
        timeout=60,
    )
    container = created.stdout.strip()
    if created.returncode != 0 or not container:
        raise RuntimeSpecError("cannot create inert container for Sandbox Image inspection")
    try:
        for source, destination in sources.items():
            copied = docker.run_docker(
                ["container", "cp", "-L", f"{container}:{source}", str(destination)], timeout=60
            )
            if copied.returncode != 0:
                raise RuntimeSpecError(refusal.format(source=source))
    finally:
        removed = docker.run_docker(["container", "rm", "-f", container], timeout=30)
        if removed.returncode != 0:
            raise RuntimeSpecError(
                f"inert Sandbox Image inspection container could not be removed: {container}"
            )


def _require_string(spec: dict[str, Any], key: str) -> str:
    value = spec.get(key)
    if not isinstance(value, str) or not value:
        raise RuntimeSpecError(f"devcontainer.json {key!r} must be a non-empty string")
    return value


def _file_sha256(path: Path) -> str:
    try:
        return file_sha256(path, retry_sharing=True)
    except OSError as exc:
        raise RuntimeSpecError(f"cannot hash generated Sandbox spec: {exc}") from exc


def _load_issued_record(project: Path) -> IssuedSandboxSpec:
    try:
        raw = stamp_store().read(str(project))
    except RuntimeSpecError as exc:
        if isinstance(
            exc.__cause__, (OSError, UnicodeDecodeError, json.JSONDecodeError)
        ) or "does not name a Project Root" in str(exc):
            raise IssuanceUnavailableError(f"host-issued spec stamp is corrupt: {exc}") from (
                exc.__cause__ or exc
            )
        raise
    if raw is None:
        raise IssuanceUnavailableError(
            "Sandbox issuance was withdrawn (EDA grant change, invalidation or Project forget)"
        ) from FileNotFoundError(stamp_path_for_identity(str(project)))
    try:
        record = _issued_record_from_document(raw)
    except RuntimeSpecError as exc:
        raise IssuanceUnavailableError(f"host-issued spec stamp is corrupt: {exc}") from exc
    if record.issuance.project_root != str(project):
        raise RuntimeSpecError("host-issued spec stamp belongs to a different Project")
    return record


def _load_stamp(project: Path) -> Issuance:
    return _load_issued_record(project).issuance


def _write_issued_record(
    project: Path, issuance: Issuance, typed_spec: sandbox_spec.SandboxSpec
) -> None:
    payload: dict[str, object] = dict(sorted(asdict(issuance).items()))
    payload["sandbox_spec"] = typed_spec.to_dict()
    stamp_store().write(str(project), json.dumps(payload, indent=2) + "\n")


def _extract_memory_limits(run_args: object) -> tuple[str, str]:
    if not isinstance(run_args, list):
        return "", ""
    memory = swap = ""
    for idx, item in enumerate(run_args[:-1]):
        if item == "--memory" and isinstance(run_args[idx + 1], str):
            memory = run_args[idx + 1]
        elif item == "--memory-swap" and isinstance(run_args[idx + 1], str):
            swap = run_args[idx + 1]
    return memory, swap


def _spec_env_and_mounts(
    project: Path, spec: dict[str, Any]
) -> tuple[
    dict[str, str],
    tuple[str, ...],
    tuple[sandbox_spec.BindMount, ...],
    tuple[sandbox_spec.VolumeMount, ...],
]:
    container_env = require_dict(spec.get("containerEnv", {}), field="containerEnv")
    remote_env = require_dict(spec.get("remoteEnv", {}), field="remoteEnv")
    literal_env: dict[str, str] = {}
    forwarded: list[str] = []
    for key, value in remote_env.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise RuntimeSpecError("devcontainer.json environment must contain strings only")
        if value == f"${{localEnv:{key}}}":
            if key not in forwarded:
                forwarded.append(key)
        else:
            literal_env[key] = value
    for key, value in container_env.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise RuntimeSpecError("devcontainer.json environment must contain strings only")
        literal_env[key] = value
    binds = [sandbox_spec.BindMount(source=docker_mount_path(project), target="/work")]
    volumes: list[sandbox_spec.VolumeMount] = []
    raw_mounts = spec.get("mounts", [])
    if not isinstance(raw_mounts, list) or any(not isinstance(raw, str) for raw in raw_mounts):
        raise RuntimeSpecError("devcontainer.json mounts must be a list of strings")
    for raw in raw_mounts:
        parsed = _mount_fields(raw)
        kind = parsed.get("type", "volume")
        if kind == "bind":
            ro = raw.endswith(",readonly") and "readonly=false" not in raw
            binds.append(
                sandbox_spec.BindMount(parsed.get("source", ""), parsed.get("target", ""), ro)
            )
        elif kind == "volume":
            volumes.append(
                sandbox_spec.VolumeMount(parsed.get("source", ""), parsed.get("target", ""))
            )
        else:
            raise RuntimeSpecError(f"unsupported mount type in Sandbox spec: {kind!r}")
    return literal_env, tuple(forwarded), tuple(binds), tuple(volumes)


def _sandbox_spec_from_spec(
    project: Path,
    spec: dict[str, Any],
    *,
    egress: str,
    private_network: str | None,
    t3_policy_sha256: str | _Unset | None = _UNSET,
) -> sandbox_spec.SandboxSpec:
    memory, memory_swap = _extract_memory_limits(spec.get("runArgs"))
    spec_labels = {
        docker_cli.ROLE_LABEL: "interactive",
        docker_cli.PROJECT_ID_LABEL: project_label_id(str(project)),
    }
    label_sha = (
        _run_arg_label(spec.get("runArgs"), _T3_POLICY_DIGEST_LABEL)
        if isinstance(t3_policy_sha256, _Unset)
        else t3_policy_sha256
    )
    if label_sha is not None:
        spec_labels[_T3_POLICY_DIGEST_LABEL] = label_sha
    try:
        literal_env, forwarded, binds, volumes = _spec_env_and_mounts(project, spec)
        return sandbox_spec.SandboxSpec(
            image=_require_string(spec, "image"),
            workspace_folder=_require_string(spec, "workspaceFolder"),
            remote_user=_require_string(spec, "remoteUser"),
            agent_app=_require_string(literal_env, "BOOLEY_AGENT_APP"),
            cli_policies=_spec_cli_record(spec),
            network=host_docker.EGRESS_NETWORK
            if egress == "proxy"
            else host_docker.UNPROXIED_NETWORK,
            extra_networks=(private_network,) if private_network is not None else (),
            egress=egress,
            memory=memory,
            memory_swap=memory_swap,
            pids_limit=sandbox_spec.SESSION_PIDS_LIMIT,
            init=True,
            cap_drop=("ALL",),
            security_opt=("no-new-privileges:true",),
            bind_mounts=binds,
            volume_mounts=volumes,
            env=literal_env,
            forwarded_env_keys=forwarded,
            labels=spec_labels,
            post_create_command=str(spec.get("postCreateCommand", "")),
            post_start_command=str(spec.get("postStartCommand", "")),
        )
    except BoundaryError as exc:
        raise RuntimeSpecError(f"cannot build typed SandboxSpec: {exc}") from exc


def _seal_sandbox_spec(
    unsealed: sandbox_spec.SandboxSpec, issuance: Issuance
) -> sandbox_spec.SandboxSpec:
    issued_labels = dict(item.split("=", 1) for item in labels(issuance))
    return replace(
        unsealed,
        env={**unsealed.env, sandbox_spec.SPEC_DIGEST_ENV: issuance.spec_sha256},
        labels={**unsealed.labels, **issued_labels},
    )


@contextlib.contextmanager
def _typed_issuance_requirements(
    project_root: Path, spec: sandbox_spec.SandboxSpec, prior: Issuance
) -> Iterator[eda_requirements.SessionEdaRequirements]:
    prior_eda = (
        "XILINXD_LICENSE_FILE" in spec.env
        or prior.installation is not None
        or prior.license_profile is not None
    )
    try:
        vivado_enabled = flow_enabled("fpga", project_root)
    except BooleyLayoutError as exc:
        raise RuntimeSpecError(str(exc)) from exc
    with eda_requirements.lease_requirements(
        project_root, vivado_enabled=vivado_enabled, prior_eda=prior_eda
    ) as leased:
        yield eda_requirements.with_relay_identity(leased, runner=host_docker.relay_docker)


def _validate_typed_core(
    spec: sandbox_spec.SandboxSpec,
    requirements: eda_requirements.SessionEdaRequirements,
    egress: str,
) -> None:
    expected_net = (
        host_docker.EGRESS_NETWORK if egress == "proxy" else host_docker.UNPROXIED_NETWORK
    )
    expected_extra = (requirements.private_network,) if requirements.private_network else ()
    if (
        spec.workspace_folder != "/work"
        or spec.remote_user != "agent"
        or not spec.init
        or spec.cap_drop != ("ALL",)
        or spec.security_opt != ("no-new-privileges:true",)
        or spec.pids_limit != sandbox_spec.SESSION_PIDS_LIMIT
        or spec.network != expected_net
        or spec.extra_networks != expected_extra
    ):
        raise RuntimeSpecError("issued SandboxSpec core policy or hardening has drifted")
    if spec.memory:
        pattern = r"[1-9][0-9]*(?:[kKmMgG])?"
        mem_bytes = parse_memory_limit(spec.memory) or 0
        if re.fullmatch(pattern, spec.memory) is None or mem_bytes <= 0:
            raise RuntimeSpecError("issued SandboxSpec memory limit is invalid")
        if spec.memory_swap and (
            re.fullmatch(pattern, spec.memory_swap) is None
            or (parse_memory_limit(spec.memory_swap) or 0) < mem_bytes
        ):
            raise RuntimeSpecError("issued SandboxSpec swap limit is invalid")
    if (
        spec.post_create_command not in _ACCEPTED_FIXED_START_TAILS
        or spec.post_start_command not in _ACCEPTED_FIXED_START_TAILS
    ):
        raise RuntimeSpecError("issued SandboxSpec lifecycle command differs from fixed policy")


def _normalize_typed_mount_target(source: str, target: str) -> str:
    if any(c in ',"' or ord(c) < 32 for v in (source, target) for c in v):
        raise RuntimeSpecError("issued SandboxSpec mount contains forbidden characters")
    if not target.startswith("/"):
        raise RuntimeSpecError(f"issued SandboxSpec mount target must be absolute: {target!r}")
    return posixpath.normpath("/" + target.lstrip("/"))


def _typed_mounts_to_raw(project: Path, spec: sandbox_spec.SandboxSpec) -> list[str]:
    if (project / ".devcontainer").is_symlink():
        raise RuntimeSpecError(
            f"cannot protect .devcontainer: {project / '.devcontainer'} is a symlink"
        )
    expected_work = sandbox_spec.BindMount(docker_mount_path(project), "/work", False)
    expected_dc = sandbox_spec.BindMount(
        docker_mount_path(project / ".devcontainer"), DEVCONTAINER_TARGET, True
    )
    if (
        not spec.bind_mounts
        or spec.bind_mounts[0] != expected_work
        or spec.bind_mounts[-1] != expected_dc
    ):
        raise RuntimeSpecError("issued SandboxSpec workspace or .devcontainer bind has drifted")
    seen: set[str] = set()
    for mount in (*spec.bind_mounts, *spec.volume_mounts):
        norm = _normalize_typed_mount_target(mount.source, mount.target)
        if norm in seen:
            raise RuntimeSpecError(f"issued SandboxSpec has duplicate mount target: {norm}")
        seen.add(norm)
    raw_mounts = [f"source={v.source},target={v.target},type=volume" for v in spec.volume_mounts]
    raw_mounts.extend(
        f"source={b.source},target={b.target},type=bind{',readonly' if b.readonly else ''}"
        for b in spec.bind_mounts[1:]
    )
    return raw_mounts


def _validate_typed_mounts(
    project: Path,
    spec: sandbox_spec.SandboxSpec,
    requirements: eda_requirements.SessionEdaRequirements,
    stamp: Issuance,
) -> tuple[str, str | None]:
    raw_mounts = _typed_mounts_to_raw(project, spec)
    shadow = _require_project_data_mount(
        raw_mounts, stamp.project_data_source, project, layout=stamp.project_data_layout
    )
    assert stamp.project_data_source is not None
    primary = _validate_typed_agent_config(project, Path(stamp.project_data_source), spec)
    if stamp.project_data_layout == "canonical-alias" and not _project_data_alias_capable(
        stamp.image_id
    ):
        raise RuntimeSpecError(
            "issued image no longer proves the canonical Booley Directory alias"
        )
    _validate_state_volume(raw_mounts, dict(spec.cli_policies), project)
    _validate_seed_targets({"mounts": raw_mounts}, dict(spec.cli_policies))
    _require_exact_readonly_mount(raw_mounts, expected_devcontainer_mount(project), last=True)
    if requirements.installation_mount is not None:
        _require_exact_readonly_mount(raw_mounts, requirements.installation_mount)
    elif any(_mount_target(m) == CONTAINER_TARGET for m in raw_mounts):
        raise RuntimeSpecError("issued SandboxSpec exposes Vivado without host authorization")
    t3_policy, changed = _narrowed_t3_policy_for_record(spec.image, spec.cli_policies)
    t3_label_sha: str | None = None
    if t3_policy is not None:
        digest = hashlib.sha256(t3_policy).hexdigest()
        _require_t3_policy_mount(raw_mounts, digest)
        _validate_t3_policy_artifact(t3_policy_file(digest), t3_policy)
        t3_label_sha = digest if changed else None
    elif any(_mount_target(m) == T3_POLICY_TARGET for m in raw_mounts):
        raise RuntimeSpecError("unexpected T3 Code policy mount without allowed Agent CLIs")
    _validate_overlaps(raw_mounts)
    _validate_mount_surfaces(raw_mounts, shadow)
    _validate_physical_disjointness((project, *_writable_bind_sources(raw_mounts)))
    _validate_bind_sources(raw_mounts)
    return primary, t3_label_sha


def _validate_typed_forwarded_and_labels(
    spec: sandbox_spec.SandboxSpec, stamp: Issuance, t3_label_sha: str | None
) -> None:
    allowed_fwd = frozenset().union(
        *(auth_token.allowed_credential_keys(c, p) for c, p in spec.cli_policies.items())
    )
    if spec.cli_policies.get("codex") == GATEWAY_AUTH:
        allowed_fwd |= frozenset(GATEWAY_FORWARDED_ENV)
        gw = set(spec.forwarded_env_keys) & set(GATEWAY_FORWARDED_ENV)
        if (
            GATEWAY_URL_ENV not in gw
            or len(gw & {GATEWAY_TOKEN_ENV, GATEWAY_TOKEN_COMMAND_ENV}) != 1
        ):
            raise RuntimeSpecError("issued SandboxSpec gateway environment has drifted")
    if not set(spec.forwarded_env_keys).issubset(allowed_fwd):
        raise RuntimeSpecError("issued SandboxSpec forwards disallowed environment keys")
    expected_labels = {
        docker_cli.ROLE_LABEL: "interactive",
        **dict(item.split("=", 1) for item in labels(stamp)),
    }
    if t3_label_sha is not None:
        expected_labels[_T3_POLICY_DIGEST_LABEL] = t3_label_sha
    if dict(spec.labels) != expected_labels:
        raise RuntimeSpecError("issued SandboxSpec labels differ from host authority")


def _validate_typed_agent_config(
    project: Path, project_data: Path, spec: sandbox_spec.SandboxSpec
) -> str:
    from booley.config.agent import BackendConfigError, project_credential_policies

    try:
        found = project_credential_policies(
            project, booley_dir=project_data, selected=spec.agent_app
        )
    except BackendConfigError as exc:
        parsed = exc.__cause__
        line = toml_error_line(parsed) if isinstance(parsed, tomllib.TOMLDecodeError) else None
        raise ProjectConfigError(
            f"booley.toml [agent] is invalid: {exc}", resolve_toml(project_data), line
        ) from exc
    if spec.agent_app in auth_token.CREDENTIALS and spec.agent_app not in found.clis:
        raise RuntimeSpecError(
            f"Sandbox Agent CLI {spec.agent_app!r} is not allowed by [agent] clis"
        )
    expected_clis = dict(found.policies) if spec.agent_app in found.clis else {}
    if list(spec.cli_policies.items()) != list(expected_clis.items()):
        raise RuntimeSpecError("Sandbox Agent CLIs differ from [agent] clis")
    return spec.cli_policies.get(spec.agent_app, found.policies[found.default])


def _validate_typed_env_and_labels(
    project: Path,
    spec: sandbox_spec.SandboxSpec,
    requirements: eda_requirements.SessionEdaRequirements,
    stamp: Issuance,
    egress: str,
    primary: str,
    t3_label_sha: str | None,
) -> None:
    assert stamp.project_data_source is not None
    project_data = Path(stamp.project_data_source)
    if "BOOLEY_HOST_MCP_URL" in spec.env or "BOOLEY_HOST_MCP_URL" in spec.forwarded_env_keys:
        raise RuntimeSpecError("Host MCP environment is forbidden")
    expected_env: dict[str, str] = {
        **_FIXED_REMOTE_ENV,
        **(_PROXY_REMOTE_ENV if egress == "proxy" else {"BOOLEY_EGRESS": "unproxied"}),
        **_project_identity_environment(project_data),
        "BOOLEY_AGENT_APP": spec.agent_app,
        "BOOLEY_PRIMARY_AUTH": primary,
        "BOOLEY_CREDENTIAL_SCHEMA": auth_token.CREDENTIAL_SCHEMA,
        SANDBOX_IMAGE_ID_ENV: spec.image,
        sandbox_spec.SPEC_DIGEST_ENV: stamp.spec_sha256,
    }
    if spec.cli_policies:
        expected_env[dc.AGENT_CLIS_ENV] = dc.encode_cli_policies(spec.cli_policies)
        expected_env[T3_BASE_DIR_ENV] = t3_project_base_dir(dc.canonical_project_id(project))
    if requirements.license_environment is not None:
        expected_env["XILINXD_LICENSE_FILE"] = requirements.license_environment
    if "TZ" in spec.env and not is_iana_zone(spec.env["TZ"]):
        raise RuntimeSpecError("issued SandboxSpec TZ is not an IANA zone name")
    extra_keys = set(spec.env) - set(expected_env) - {LOCAL_TIMEZONE_ENV, "TZ"}
    if extra_keys or any(spec.env.get(k) != v for k, v in expected_env.items()):
        raise RuntimeSpecError("issued SandboxSpec environment has drifted")
    _validate_typed_forwarded_and_labels(spec, stamp, t3_label_sha)


def validate_issued(project_root: Path) -> IssuedSandboxSpec:
    """Validate the persisted v6 SandboxSpec in ProjectStore against live host authority."""
    project = project_root.resolve(strict=True)
    egress = _host_egress_mode()
    record = _load_issued_record(project)
    spec, stamp = record.spec, record.issuance
    if (
        sandbox_spec.spec_digest(spec) != stamp.spec_sha256
        or spec.env.get(sandbox_spec.SPEC_DIGEST_ENV) != stamp.spec_sha256
        or spec.labels.get(sandbox_spec.SPEC_DIGEST_LABEL) != stamp.spec_sha256
    ):
        raise RuntimeSpecError("host-issued SandboxSpec digest does not match issuance metadata")
    _reject_external_issued_source(project, stamp.project_data_source)
    if spec.egress != egress or declared_egress(spec.env.get("BOOLEY_EGRESS")) != egress:
        raise EgressDriftError(
            f"Sandbox spec egress mode '{spec.egress}' differs from host [sandbox] egress = '{egress}'"
        )
    assert stamp.project_data_source is not None
    raw_binds = [
        f"source={b.source},target={b.target},type=bind{',readonly' if b.readonly else ''}"
        for b in spec.bind_mounts
    ]
    with (
        _authority_errors({"mounts": raw_binds}),
        _typed_issuance_requirements(project, spec, stamp) as requirements,
    ):
        _validate_typed_core(spec, requirements, egress)
        primary, t3_label_sha = _validate_typed_mounts(project, spec, requirements, stamp)
        _validate_typed_env_and_labels(
            project, spec, requirements, stamp, egress, primary, t3_label_sha
        )
        _validate_image_identity_value(project, spec.image, stamp)
        _validate_grant_identity(stamp, requirements)
    return record


def spec_project_data_layout(spec: dict[str, Any]) -> str:
    """Return the Booley Directory layout the spec mounts: `legacy` or `canonical-alias`."""
    mounts = spec.get("mounts", [])
    return (
        "legacy"
        if any(_mount_target(raw) == BOOLEY_DIR_TARGET for raw in mounts)
        else "canonical-alias"
    )


def _project_data_alias_capable(image_id: str) -> bool:
    from booley.runtime.images import DockerImageError, project_data_alias_capable

    if not isinstance(image_id, str):
        raise RuntimeSpecError("Sandbox image identity is unavailable for Booley Directory proof")
    try:
        return project_data_alias_capable(image_id)
    except DockerImageError as exc:
        raise RuntimeSpecError(str(exc)) from exc
