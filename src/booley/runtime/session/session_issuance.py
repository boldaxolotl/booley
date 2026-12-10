"""Host issuance and full validation of immutable Sandbox specs."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import posixpath
import re
import stat
import tempfile
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import NoReturn

from booley.audit.resource_policy import memory_swap_limit
from booley.config.agent import AGENT_CLIS, SandboxConfig, parse_agent_section
from booley.config.eda import toml_error_line
from booley.config.flow_enablement import FlowConfigError, flow_enabled
from booley.config.gateway import (
    GATEWAY_AUTH,
    GATEWAY_FORWARDED_ENV,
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
from booley.core.private_store import PrivateStore, ProjectStore
from booley.core.project_identity import project_label_id
from booley.core.sandbox_layout import (
    BOOLEY_DIR_TARGET,
    T3_BASE_DIR,
    T3_POLICY_TARGET,
    devcontainer_path,
)
from booley.core.sharing_retry import open_with_sharing_retry, replace_file, unlink_file
from booley.core.timefmt import detect_host_timezone
from booley.core.user_paths import config_dir
from booley.eda.provisioning import authority
from booley.eda.provisioning import session_requirements as eda_requirements
from booley.eda.provisioning.policies.vivado import CONTAINER_TARGET
from booley.runtime import auth_token, host_docker, sandbox_spec
from booley.runtime.compiler_cache import COMPILER_CACHE_ROOT_ENV, ISSUED_COMPILER_CACHE_ROOT
from booley.runtime.images import DockerImageError, probe_docker_host_memory
from booley.runtime.incontainer_git_identity import (
    GitIdentityError,
    git_identity_environment,
    load_git_identity,
)
from booley.runtime.paths import skills_dir
from booley.runtime.platform_paths import docker_mount_path, host_path_from_docker_mount
from booley.runtime.session import legacy_spec_file
from booley.runtime.session.private_store import session_store_repair
from booley.runtime.t3code_policy import narrowed_policy_with_status

STAMP_VERSION = 6
_SPEC_DIGEST_LABEL = "booley.spec-digest"
_EDA_POLICY_LABEL = "booley.eda-policy"
_EDA_INSTALLATION_LABEL = "booley.eda-installation"
_LICENSE_PROFILE_LABEL = "booley.license-profile"
# Not a derived issuance label, so ``sandbox_spec.spec_digest`` covers it.
_T3_POLICY_DIGEST_LABEL = "io.booley.t3-policy-sha256"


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


class SpecDriftError(RuntimeSpecError):
    """The issued spec differs from what the current generator and configuration build."""

    def __init__(self, message: str, differences: tuple[str, ...]) -> None:
        super().__init__(message)
        self.differences = differences


class IssuedImageMissingError(RuntimeSpecError):
    """The issued immutable Sandbox Image ID is absent from Docker (e.g., pruned)."""


class DockerUnavailableError(RuntimeSpecError):
    """Docker could not be contacted or failed to inspect the issued Sandbox Image."""


@dataclass(frozen=True)
class Issuance:
    """Host-observed inputs covered by one exact spec digest."""

    version: int
    project_root: str
    spec_sha256: str
    image: str
    image_id: str
    policy_revision: int
    installation: str | None
    license_profile: str | None
    wrapper_sha256: str | None
    relay_image_id: str | None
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


@dataclass(frozen=True, slots=True)
class IssuedSandboxSpec:
    """Validated host-issued Sandbox specification and its issuance metadata."""

    spec: sandbox_spec.SandboxSpec
    issuance: Issuance


@dataclass(frozen=True, slots=True)
class _PreparedSessionSpec:
    """Side-effect-free, pinned, unsealed prospective Sandbox specification."""

    digest: str
    inputs: _SessionSpecInputs
    prospective_issuance: Issuance
    sandbox_spec: sandbox_spec.SandboxSpec  # unsealed
    t3_policy: bytes | None = None
    t3_policy_sha256: str | None = None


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
    if set(values) - {"keeper_image"} != expected:
        raise RuntimeSpecError("host-issued spec stamp has unexpected or missing fields")
    try:
        issuance = Issuance(
            version=require_int(values.get("version"), field="issuance version"),
            project_root=require_str(values, "project_root"),
            spec_sha256=require_str(values, "spec_sha256"),
            image=require_str(values, "image"),
            image_id=require_str(values, "image_id"),
            policy_revision=require_int(
                values.get("policy_revision"), field="issuance policy_revision"
            ),
            installation=require_opt_str(values, "installation"),
            license_profile=require_opt_str(values, "license_profile"),
            wrapper_sha256=require_opt_str(values, "wrapper_sha256"),
            relay_image_id=require_opt_str(values, "relay_image_id"),
            project_data_source=require_opt_str(values, "project_data_source"),
            project_data_layout=require_str(values, "project_data_layout"),
        )
    except BoundaryError as exc:
        raise RuntimeSpecError(f"host-issued spec stamp is invalid: {exc}") from exc
    _validate_issuance_fields(issuance)
    return issuance


def _validate_issuance_fields(issuance: Issuance) -> None:
    if issuance.version != STAMP_VERSION:
        raise RuntimeSpecError("host-issued spec stamp has an unsupported version")
    if (
        not Path(issuance.project_root).is_absolute()
        or issuance.policy_revision < 0
        or re.fullmatch(r"[0-9a-f]{64}", issuance.spec_sha256) is None
        or not issuance.image_id.startswith("sha256:")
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
    return sandbox_spec.issued_spec_store(RuntimeSpecError, session_store_repair)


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


def stamp_is_refreshable(project_root: Path) -> bool:
    """True when the stamp is absent or a supported immediately-prior version for this Project."""
    root = str(project_root.resolve())
    try:
        raw = stamp_store().read(root)
    except RuntimeSpecError:
        return False
    if raw is None:
        return True
    if raw.get("project_root") != root:
        return False
    try:
        version = require_int(raw.get("version"), field="stamp version")
    except BoundaryError:
        return False
    return version == STAMP_VERSION - 1


def load_issued_snapshot(project_root: Path) -> Issuance:
    """Load structurally valid prior issuance without consulting current authority.

    Remedy selection reads the prior issuance through this view.  The current
    grant may legitimately have changed, while the sealed licence decision and
    Project identity still have to be trusted before Docker mutation.
    """
    project = project_root.resolve(strict=True)
    issuance = _load_stamp(project)
    return issuance


def pin_image(
    spec: sandbox_spec.SandboxSpec, *, expected_image_id: str | None = None
) -> sandbox_spec.SandboxSpec:
    """Replace a generated image reference with its immutable local image ID."""
    if expected_image_id is None:
        image_id = _resolve_image_id(spec.image)
    else:
        image_id = _resolve_image_id(expected_image_id)
        if image_id != expected_image_id:
            raise RuntimeSpecError(
                "reconciled Sandbox Image ID no longer resolves to the same artifact"
            )
    return replace(spec, image=image_id, env={**spec.env, SANDBOX_IMAGE_ID_ENV: image_id})


def _seal_with_requirements(
    project: Path,
    spec: sandbox_spec.SandboxSpec,
    project_data_path: Path,
    requirements: eda_requirements.SessionEdaRequirements,
    egress: str,
    t3_policy: bytes | None,
    t3_policy_sha256: str | None,
) -> sandbox_spec.SandboxSpec:
    """Add the seal's pins to *spec*, check its sealed form, and return it unsealed."""
    spec = _pin_git_identity(spec, project_data_path)
    network = requirements.private_network
    t3_label = {_T3_POLICY_DIGEST_LABEL: t3_policy_sha256} if t3_policy_sha256 else {}
    unsealed = replace(
        spec,
        extra_networks=(network,) if network is not None else (),
        labels={**spec.labels, **t3_label},
    )
    provisional = _issuance(
        project,
        unsealed,
        sandbox_spec.spec_digest(unsealed),
        requirements,
        relay_image_id=None,
        project_data_source=str(project_data_path),
    )
    _validate_sealed_spec(
        project,
        _seal_sandbox_spec(unsealed, provisional),
        provisional,
        requirements,
        egress,
        (t3_policy, t3_policy_sha256 is not None),
        published=False,
    )
    _validate_host_skill_sources(unsealed)
    return unsealed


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


def _prepare_spec(
    project: Path,
    sources: SandboxSpecSources,
    requirements: eda_requirements.SessionEdaRequirements,
    *,
    expected_image_id: str | None,
) -> _PreparedSessionSpec:
    inputs = _session_spec_inputs(project, requirements)
    project_data_path = inputs.project_data_source
    spec = pin_image(sources._build(inputs), expected_image_id=expected_image_id)
    spec = _pin_project_data_mount(
        spec, docker_mount_path(project_data_path), project, project_data_path
    )
    t3_policy, t3_policy_sha256 = _issued_t3_policy(spec)
    t3_policy_file_sha256 = (
        hashlib.sha256(t3_policy).hexdigest() if t3_policy is not None else None
    )
    if t3_policy_file_sha256 is not None:
        spec = _mount_t3_policy(spec, t3_policy_file_sha256)
    unsealed = _seal_with_requirements(
        project, spec, project_data_path, requirements, inputs.egress, t3_policy, t3_policy_sha256
    )
    digest = sandbox_spec.spec_digest(unsealed)
    # The Booley Directory layout is derived from the sealed spec (and the pinned
    # image's alias capability), so it belongs to the prospective issuance, not
    # to the host inputs: `issue` compares the whole seal with an expected
    # preview, while a fresh authority snapshot can never observe a derived layout.
    prospective = _issuance(
        project,
        unsealed,
        digest,
        requirements,
        relay_image_id=None,
        project_data_source=str(project_data_path),
    )
    return _PreparedSessionSpec(digest, inputs, prospective, unsealed, t3_policy, t3_policy_sha256)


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

    spec: sandbox_spec.SandboxSpec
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


def _sealed(prepared: _PreparedSessionSpec) -> tuple[sandbox_spec.SandboxSpec, str, Issuance]:
    sealed = _seal_sandbox_spec(prepared.sandbox_spec, prepared.prospective_issuance)
    return sealed, prepared.digest, prepared.prospective_issuance


@contextlib.contextmanager
def _preview_errors() -> Iterator[None]:
    try:
        yield
    except (BooleyLayoutError, FlowConfigError, eda_requirements.SessionRequirementsError) as exc:
        raise RuntimeSpecError(str(exc)) from exc


def _prepared_issuance(
    request: IssuanceRequest,
) -> tuple[
    Path, SandboxSpecSources, eda_requirements.SessionEdaRequirements, _PreparedSessionSpec
]:
    project = request.project_root.resolve(strict=True)
    sources = _request_sources(request)
    with _preview_errors():
        requirements = eda_requirements.inspect_build_requirements(
            project, vivado_enabled=flow_enabled("fpga", project)
        )
        prepared = _prepare_spec(
            project, sources, requirements, expected_image_id=request.sandbox_image_id
        )
    return project, sources, requirements, prepared


def rebuild_sandbox_spec(
    request: IssuanceRequest,
) -> tuple[sandbox_spec.SandboxSpec, SandboxMounts]:
    """The unsealed spec `issue` would persist now, and its mounts, writing nothing.

    It reads ``devcontainer.json`` only while the issued record is version 5,
    and only bytes whose digest that record holds, to keep a legacy state volume.
    """
    _project, sources, _requirements, prepared = _prepared_issuance(request)
    return prepared.sandbox_spec, _mounts(sources)


def preview_issuance(request: IssuanceRequest) -> IssuancePreview:
    """Build the sealed spec and judge the issued one against it, writing nothing."""
    project, sources, requirements, prepared = _prepared_issuance(request)
    with _preview_errors():
        issued, mismatch = _issued_match(project, prepared, requirements)
    return IssuancePreview(*_sealed(prepared), issued, mismatch, _mounts(sources))


def _issued_match(
    project: Path,
    prepared: _PreparedSessionSpec,
    requirements: eda_requirements.SessionEdaRequirements,
) -> tuple[Issuance | None, str]:
    """The issued stamp when it matches *prepared*, else why not, without the EDA lease."""
    try:
        record = load_issued_record(project)
        stamp = record.issuance
        if stamp.spec_sha256 != prepared.digest:
            differences = format_differences(
                {"spec_sha256": stamp.spec_sha256}, {"spec_sha256": prepared.digest}
            )
            raise RuntimeSpecError(
                f"Sandbox spec differs from its host-issued record: {differences}"
            )
        with _authority_errors(prepared.sandbox_spec):
            _validate_image_identity_value(prepared.sandbox_spec.image, stamp)
            relayed = eda_requirements.with_relay_identity(
                requirements, runner=host_docker.relay_docker
            )
            _validate_grant_identity(stamp, relayed)
            current = replace(prepared.prospective_issuance, relay_image_id=relayed.relay_image_id)
            expected = IssuedSandboxSpec(
                _seal_sandbox_spec(prepared.sandbox_spec, current), current
            )
            if record != expected:
                raise RuntimeSpecError(
                    "host-issued record differs from what issuance would write now"
                )
            _validate_sealed_spec(
                project,
                record.spec,
                stamp,
                relayed,
                prepared.inputs.egress,
                (prepared.t3_policy, prepared.t3_policy_sha256 is not None),
                published=True,
            )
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
    v5_spec_digest = _prior_v5_spec_digest(project)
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
    if v5_spec_digest is not None:
        legacy_spec_file.remove_v5_spec_file(project, v5_spec_digest)
    return IssuedSandbox(issuance, _mounts(sources))


def _persist_prepared(
    project_root: Path,
    prepared: _PreparedSessionSpec,
    *,
    requirements: eda_requirements.SessionEdaRequirements,
) -> Issuance:
    """Persist and issue one prepared spec, restoring its predecessor on failure."""
    project = project_root.resolve(strict=True)
    project_data = authorized_project_data_source(project)
    snapshots = _issued_record_snapshot(project)
    t3_policy = prepared.t3_policy
    _create_mask_source(prepared.sandbox_spec)
    published_policy: Path | None = None
    published_created = False
    try:
        if t3_policy is not None:
            published_policy, published_created = _publish_t3_policy(t3_policy)
        issuance = _issue_document_with_requirements(
            project,
            prepared.sandbox_spec,
            requirements,
            str(project_data),
            t3_policy=t3_policy,
            t3_policy_sha256=prepared.t3_policy_sha256,
        )
    except Exception:
        for issued_file, snapshot in snapshots.items():
            _restore_file(issued_file, *snapshot)
        if published_policy is not None and published_created:
            unlink_file(published_policy, missing_ok=True)
        with contextlib.suppress(RuntimeSpecError, OSError):
            prune_orphan_t3_policies()
        raise
    with contextlib.suppress(RuntimeSpecError, OSError):
        prune_orphan_t3_policies()
    return issuance


def _issued_record_snapshot(project: Path) -> dict[Path, tuple[bytes | None, int]]:
    """Snapshot the record issuance rewrites, refusing a symlinked one first.

    A corrupt record has no snapshot: rollback leaves what issuance wrote.
    """
    stamp_store().private.validate_existing_directory()
    stamp = stamp_path_for_identity(str(project))
    if stamp.is_symlink():
        # Checked before the snapshot so rollback never replaces or unlinks the link.
        raise RuntimeSpecError(f"refusing to write through symlinked {stamp}")
    try:
        prior_doc = stamp_store().read(str(project))
    except RuntimeSpecError as exc:
        if isinstance(
            exc.__cause__, (UnicodeDecodeError, json.JSONDecodeError)
        ) or "does not name a Project Root" in str(exc):
            return {}
        raise
    stamp_bytes = (
        (json.dumps(prior_doc, indent=2) + "\n").encode("utf-8") if prior_doc is not None else None
    )
    return {stamp: (stamp_bytes, 0o600)}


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


def _issued_t3_policy(spec: sandbox_spec.SandboxSpec) -> tuple[bytes | None, str | None]:
    """The pinned image's policy narrowed to *spec*'s Agent CLIs, and its digest when changed."""
    t3_policy, policy_changed = _narrowed_t3_policy_for_record(spec.image, spec.cli_policies)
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


def _issue_document_with_requirements(
    project: Path,
    unsealed: sandbox_spec.SandboxSpec,
    requirements: eda_requirements.SessionEdaRequirements,
    project_data_source: str,
    *,
    t3_policy: bytes | None,
    t3_policy_sha256: str | None,
) -> Issuance:
    egress = _host_egress_mode()
    issuance = _issuance(
        project,
        unsealed,
        sandbox_spec.spec_digest(unsealed),
        requirements,
        relay_image_id=requirements.relay_image_id,
        project_data_source=project_data_source,
    )
    sealed = _seal_sandbox_spec(unsealed, issuance)
    _require_host_egress(sealed, egress)
    _validate_sealed_spec(
        project,
        sealed,
        issuance,
        requirements,
        egress,
        (t3_policy, t3_policy_sha256 is not None),
        published=True,
    )
    image = unsealed.image
    if image != _resolve_image_id(image):
        raise RuntimeSpecError(
            "Sandbox spec image is mutable; regenerate it through `booley init`"
        )
    if requirements.installation is not None:
        _validate_image_contract(image)
    _write_issued_record(project, issuance, sealed)
    return issuance


def _validate_image_identity_value(image: object, stamp: Issuance) -> None:
    try:
        resolved_id = host_docker.image_id(stamp.image)
    except host_docker.ImageInspectError as exc:
        raise DockerUnavailableError(str(exc)) from exc
    if resolved_id is None:
        raise IssuedImageMissingError(
            f"issued Sandbox Image {stamp.image_id} is missing from Docker "
            "(it may have been pruned)"
        )
    expected = {"image": stamp.image, "image_id": stamp.image_id}
    actual = {"image": image, "image_id": resolved_id}
    if expected != actual:
        raise RuntimeSpecError(
            "Sandbox Image tag/digest has drifted since issuance: "
            + format_differences(expected, actual)
        )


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


@contextlib.contextmanager
def _authority_errors(spec: sandbox_spec.SandboxSpec) -> Iterator[None]:
    """Report host authority and configuration failures as ``RuntimeSpecError``."""
    try:
        yield
    except (
        FlowConfigError,
        authority.AuthorityError,
        eda_requirements.SessionRequirementsError,
    ) as exc:
        raise _project_config_error(exc) or _runtime_authority_error(spec, exc) from exc


def _validate_t3_policy_artifact(path: Path, expected: bytes) -> None:
    store = t3_policy_store()
    if not store.validate_existing_directory():
        raise RuntimeSpecError(f"T3 Code policy directory is missing: {store.root}")
    digest = hashlib.sha256(expected).hexdigest()
    if path.parent != store.root or path.name != f"{digest}.json":
        raise RuntimeSpecError(f"T3 Code policy path is not digest-addressed: {path}")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    descriptor = -1
    try:
        # Windows raises EACCES from os.open on a directory before fstat can inspect it.
        lstat_info = path.lstat()
        if stat.S_ISLNK(lstat_info.st_mode):
            raise RuntimeSpecError(f"T3 Code policy file must not be a symlink: {path}")
        if not stat.S_ISREG(lstat_info.st_mode):
            raise RuntimeSpecError(f"T3 Code policy must be a regular file: {path}")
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
    try:
        version = require_int(document.get("version"), field="stamp version")
    except BoundaryError:
        return None
    if version < STAMP_VERSION:
        return set()
    raw_spec = document.get("sandbox_spec")
    bind_mounts = raw_spec.get("bind_mounts") if isinstance(raw_spec, dict) else None
    if version > STAMP_VERSION or not isinstance(bind_mounts, list):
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


def _issuance(
    project: Path,
    spec: sandbox_spec.SandboxSpec,
    digest: str,
    requirements: eda_requirements.SessionEdaRequirements,
    *,
    relay_image_id: str | None,
    project_data_source: str | None = None,
) -> Issuance:
    image = spec.image
    return Issuance(
        version=STAMP_VERSION,
        project_root=str(project),
        spec_sha256=digest,
        image=image,
        image_id=_resolve_image_id(image),
        policy_revision=requirements.policy_revision,
        installation=(requirements.installation.name if requirements.installation else None),
        license_profile=(
            requirements.license_profile.name if requirements.license_profile else None
        ),
        wrapper_sha256=requirements.wrapper_sha256,
        relay_image_id=relay_image_id,
        project_data_source=project_data_source,
        project_data_layout=spec_project_data_layout(spec),
    )


def expected_vivado_mount(installation: authority.Installation) -> str:
    """Fixed read-only bind for the built-in Vivado policy."""
    return f"source={installation.source},target={CONTAINER_TARGET},type=bind,readonly"


def expected_t3_policy_mount(policy_sha256: str) -> str:
    """Read-only bind of the Sandbox's digest-addressed T3 Code policy over the image's own."""
    source = docker_mount_path(t3_policy_file(policy_sha256))
    return f"source={source},target={T3_POLICY_TARGET},type=bind,readonly"


def _require_t3_policy_mount(mounts: list[str], policy_sha256: str) -> None:
    """Require the read-only digest-addressed policy bind."""
    _require_exact_readonly_mount(mounts, expected_t3_policy_mount(policy_sha256))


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


def _project_identity_environment(project_data: Path) -> dict[str, str]:
    try:
        return git_identity_environment(load_git_identity(project_data))
    except GitIdentityError as exc:
        raise ProjectConfigError(
            f"invalid [agent.git] identity: {exc}", project_data / "booley.toml"
        ) from exc


def _pin_git_identity(
    spec: sandbox_spec.SandboxSpec, project_data: Path
) -> sandbox_spec.SandboxSpec:
    return replace(spec, env={**spec.env, **_project_identity_environment(project_data)})


def _validate_seed_targets(mounts: list[str], record: dict[str, str]) -> None:
    """Refuse any bind mount under ``AGENT_HOME`` except host skills and Codex's API-key seed."""
    codex_token_allowed = auth_token.APP_CODEX in record and auth_token.uses_stored_credential(
        auth_token.APP_CODEX, record[auth_token.APP_CODEX]
    )
    codex_token_target = sandbox_spec.APP_TOKEN_SEED_TARGET[auth_token.APP_CODEX]
    skills_prefix = f"{sandbox_spec.HOST_SKILLS_SIDECAR}/"
    home_prefix = f"{sandbox_spec.AGENT_HOME}/"
    for raw in mounts:
        fields = _mount_fields(raw)
        if fields.get("type") != "bind":
            continue
        target = fields.get("target", "")
        if target != sandbox_spec.AGENT_HOME and not target.startswith(home_prefix):
            continue
        if target.startswith(skills_prefix):
            continue
        if target == codex_token_target and codex_token_allowed:
            continue
        raise RuntimeSpecError(
            "Sandbox credential seed violates Project auth policy; refresh the Sandbox"
        )


def _validate_overlaps(mounts: list[str]) -> None:
    for raw in mounts:
        target = _mount_target(raw)
        if target.startswith(f"{CONTAINER_TARGET}/"):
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
            raise RuntimeSpecError(
                f"issued Sandbox spec exposes forbidden host authority: {target}"
            )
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
    :func:`booley.runtime.sandbox_spec.build_sandbox_spec`). An invalid knob is
    reported (as the returned warning) and ignored AS A WHOLE. A partially applied
    mask list would leave the user believing a path is hidden when it is not,
    which is worse than masking nothing loudly.
    """
    toml_path = resolve_toml(project_data_source or authorized_project_data_source(project_root))
    raw = _load_sandbox_config(toml_path).get("mask_paths")
    error = sandbox_spec.mask_paths_error(raw)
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
    return sandbox_spec.APP_NONE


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

    def _build(self, inputs: _SessionSpecInputs) -> sandbox_spec.SandboxSpec:
        if inputs.project_data_source != self.project_data_source:
            raise RuntimeError(
                "authorized Booley Directory changed during specification preparation"
            )
        trusted_eda_mounts = list(inputs.trusted_eda_mounts)
        if isinstance(self.nangate_pdk_root, Path):
            trusted_eda_mounts.append(
                (docker_mount_path(self.nangate_pdk_root), NANGATE_PDK_TARGET)
            )
        root = self.project_root.resolve(strict=True)
        try:
            return sandbox_spec.build_sandbox_spec(
                self.app,
                cli_seeds=[_cli_seeds(plan) for plan in self.credential_plans],
                image=self.runtime_image_id or project_sandbox_image(self.project_root),
                workspace_source=docker_mount_path(root),
                booley_dir_source=docker_mount_path(inputs.project_data_source),
                project_id=sandbox_spec.canonical_project_id(root),
                project_label=project_label_id(str(root)),
                memory=self.memory,
                memory_swap=self.memory_swap,
                host_skills=self.host_skills,
                trusted_eda_mounts=trusted_eda_mounts,
                fixed_env=dict(inputs.fixed_container_environment),
                mask_paths=self.mask_paths,
                mask_source=docker_mount_path(_mask_source_dir()) if self.mask_paths else "",
                local_timezone=self.timezone,
                egress=inputs.egress,
                legacy_clis=self.legacy_subscription_clis,
            )
        except BoundaryError as exc:
            raise RuntimeSpecError(f"cannot build typed SandboxSpec: {exc}") from exc


def _legacy_subscription_clis(project_root: Path) -> frozenset[str]:
    """The CLIs that keep this Project's pre-shared ``-subscription`` state volume.

    The issued record names it; while the record is version 5, the spec file that
    record vouches for does. Without either there is none.
    """
    root = project_root.resolve()
    try:
        raw = stamp_store().read(str(root))
        if raw is None:
            return frozenset()
        if raw.get("version") == STAMP_VERSION:
            mounts = [
                f"source={volume.source},target={volume.target},type=volume"
                for volume in _issued_record_from_document(raw).spec.volume_mounts
            ]
        else:
            mounts = _v5_spec_mounts(raw, root)
    except RuntimeSpecError:
        return frozenset()
    return sandbox_spec.legacy_subscription_clis(
        mounts, sandbox_spec.canonical_project_id(project_root)
    )


def _v5_spec_file_digest(record: Mapping[str, object]) -> str | None:
    """The spec-file digest a version-5 *record* holds, else ``None``."""
    digest = record.get("file_sha256")
    if (
        record.get("version") != STAMP_VERSION - 1
        or not isinstance(digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", digest) is None
    ):
        return None
    return digest


def _prior_v5_spec_digest(project: Path) -> str | None:
    """The spec-file digest of the Project's version-5 record, before issuance replaces it."""
    try:
        record = stamp_store().read(str(project))
    except RuntimeSpecError:
        return None
    return None if record is None else _v5_spec_file_digest(record)


def _v5_spec_mounts(record: Mapping[str, object], project: Path) -> list[str]:
    """The mounts of the spec file *record* vouches for, else none.

    The file sits in the Project directory, so only a regular file whose bytes
    match the recorded digest is read, without following a link or blocking.
    """
    digest = _v5_spec_file_digest(record)
    if digest is None:
        return []
    flags = os.O_RDONLY
    for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC", "O_BINARY"):
        flags |= getattr(os, name, 0)
    try:
        descriptor = os.open(devcontainer_path(project), flags)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return []
            with os.fdopen(descriptor, "rb", closefd=False) as handle:
                content = handle.read()
        finally:
            os.close(descriptor)
        if hashlib.sha256(content).hexdigest() != digest:
            return []
        spec = json.loads(content)
    except (OSError, ValueError):
        return []
    return as_str_list((as_dict(spec, default={}) or {}).get("mounts"))


def _cli_seeds(plan: auth_token.CredentialPlan) -> sandbox_spec.CliSeeds:
    """The docker-path sources behind one Agent CLI's credential plan."""
    return sandbox_spec.CliSeeds(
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
    spec: sandbox_spec.SandboxSpec, expected_source: str, project: Path, project_data: Path
) -> sandbox_spec.SandboxSpec:
    binds = list(spec.bind_mounts)
    # The builder binds the authorized source as its one Booley Directory mount;
    # `index` raises ValueError if that stops holding.
    index = binds.index(sandbox_spec.BindMount(expected_source, BOOLEY_DIR_TARGET))
    shadow_target = _project_data_shadow_target(project, project_data)
    assert shadow_target is not None
    binds.insert(index + 1, sandbox_spec.BindMount(expected_source, shadow_target))
    if _project_data_alias_capable(_resolve_image_id(spec.image)):
        binds = [
            bind
            for bind in binds
            if bind.target != BOOLEY_DIR_TARGET
            and not bind.target.startswith(f"{BOOLEY_DIR_TARGET}/")
        ]
    return replace(spec, bind_mounts=tuple(binds))


def _mount_t3_policy(
    spec: sandbox_spec.SandboxSpec, policy_sha256: str
) -> sandbox_spec.SandboxSpec:
    """Mount the digest-addressed T3 Code policy."""
    source = docker_mount_path(t3_policy_file(policy_sha256))
    policy = sandbox_spec.BindMount(source, T3_POLICY_TARGET, readonly=True)
    return replace(spec, bind_mounts=(*spec.bind_mounts, policy))


def _project_data_shadow_target(project: Path, source: Path) -> str | None:
    try:
        relative = source.relative_to(project)
    except ValueError:
        return None
    return f"/work/{relative.as_posix()}"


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
    project_id = sandbox_spec.canonical_project_id(project)
    legacy = sandbox_spec.legacy_subscription_clis(mounts, project_id)
    expected = [
        str(sandbox_spec.state_volume_mount(cli, project_id, policy, legacy=cli in legacy))
        for cli, policy in record.items()
    ]
    targets = {
        f"{sandbox_spec.AGENT_HOME}/.claude",
        f"{sandbox_spec.AGENT_HOME}/.codex",
        T3_BASE_DIR,
    }
    if record:
        expected.append(sandbox_spec.t3_state_volume_mount(project_id))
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


def _require_exact_readonly_mount(mounts: list[str], expected: str) -> None:
    target = _mount_target(expected)
    matches = [item for item in mounts if _mount_target(item) == target]
    if matches != [expected] or "readonly=false" in expected:
        raise RuntimeSpecError(f"trusted target {target} must have one exact read-only bind")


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


def _create_mask_source(spec: sandbox_spec.SandboxSpec) -> None:
    """Create the empty mask source when *spec* binds it, before the spec is written."""
    empty = _mask_source_dir()
    bound = docker_mount_path(empty)
    if not any(mount.source == bound for mount in spec.bind_mounts):
        return
    try:
        stamp_store().private.ensure_directory()  # private config chain first: mkdir would open it up
        empty.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeSpecError(f"cannot create the empty mask source {empty}: {exc}") from exc


def _runtime_authority_error(spec: sandbox_spec.SandboxSpec, exc: Exception) -> RuntimeSpecError:
    """Add sealed bind context when Vivado authority fails before mount validation."""
    cause = exc.__cause__ if exc.__cause__ is not None else exc
    if isinstance(cause, authority.InstallationValidationError):
        sources = [mount.source for mount in spec.bind_mounts if mount.target == CONTAINER_TARGET]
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
        # -v also removes the anonymous volumes an image's VOLUME paths get.
        removed = docker.run_docker(["container", "rm", "-f", "-v", container], timeout=30)
        if removed.returncode != 0:
            raise RuntimeSpecError(
                f"inert Sandbox Image inspection container could not be removed: {container}"
            )


def load_issued_record(project_root: Path) -> IssuedSandboxSpec:
    """Load the structurally valid issued record without consulting current authority."""
    project = project_root.resolve(strict=True)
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
    return load_issued_record(project).issuance


def _write_issued_record(
    project: Path, issuance: Issuance, typed_spec: sandbox_spec.SandboxSpec
) -> None:
    payload: dict[str, object] = dict(sorted(asdict(issuance).items()))
    payload["sandbox_spec"] = typed_spec.to_dict()
    stamp_store().write(str(project), json.dumps(payload, indent=2) + "\n")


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
    project_root: Path, spec: sandbox_spec.SandboxSpec, prior: Issuance, *, read_only: bool
) -> Iterator[eda_requirements.SessionEdaRequirements]:
    """Resolve EDA authority only when the runtime has an active consumer.

    Validating the issuance of a Project that requests neither a host install nor
    a licence must not create or open the writable EDA authority store.
    """
    prior_eda = (
        "XILINXD_LICENSE_FILE" in spec.env
        or prior.installation is not None
        or prior.license_profile is not None
    )
    try:
        vivado_enabled = flow_enabled("fpga", project_root)
    except BooleyLayoutError as exc:
        raise RuntimeSpecError(str(exc)) from exc
    if read_only:
        yield eda_requirements.inspect_build_requirements(
            project_root, vivado_enabled=vivado_enabled, prior_eda=prior_eda
        )
        return
    with eda_requirements.lease_requirements(
        project_root, vivado_enabled=vivado_enabled, prior_eda=prior_eda
    ) as leased:
        yield leased


def _validate_typed_core(
    spec: sandbox_spec.SandboxSpec,
    requirements: eda_requirements.SessionEdaRequirements,
    egress: str,
) -> None:
    """The fixed hardening and networks, checked without the generator."""
    expected_net = (
        host_docker.EGRESS_NETWORK if egress == "proxy" else host_docker.UNPROXIED_NETWORK
    )
    expected_extra = (requirements.private_network,) if requirements.private_network else ()
    if (
        spec.remote_user != "agent"
        or not spec.init
        or spec.cap_drop != ("ALL",)
        or spec.security_opt != ("no-new-privileges:true",)
        or spec.pids_limit != sandbox_spec.SESSION_PIDS_LIMIT
        or spec.network != expected_net
        or spec.extra_networks != expected_extra
    ):
        raise RuntimeSpecError("issued SandboxSpec core policy or hardening has drifted")


def _normalize_typed_mount_target(source: str, target: str) -> str:
    if any(c in ',"' or ord(c) < 32 for v in (source, target) for c in v):
        raise RuntimeSpecError("issued SandboxSpec mount contains forbidden characters")
    if not target.startswith("/"):
        raise RuntimeSpecError(f"issued SandboxSpec mount target must be absolute: {target!r}")
    return posixpath.normpath("/" + target.lstrip("/"))


def _typed_mounts_to_raw(project: Path, spec: sandbox_spec.SandboxSpec) -> list[str]:
    expected_work = sandbox_spec.BindMount(docker_mount_path(project), "/work", False)
    if not spec.bind_mounts or spec.bind_mounts[0] != expected_work:
        raise RuntimeSpecError("issued SandboxSpec workspace bind has drifted")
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


def _bind_source_authorized(target: str, source: str) -> bool:
    """Whether *source* is the one fixed host location a bind at *target* may read."""
    for app, seed_target in sandbox_spec.APP_TOKEN_SEED_TARGET.items():
        if target == seed_target:
            return source == docker_mount_path(auth_token.token_path(app))
    skills_prefix = f"{sandbox_spec.HOST_SKILLS_SIDECAR}/"
    if target.startswith(skills_prefix):
        # The source is checked where a spec is issued or a container starts.
        return _is_host_skill_name(target.removeprefix(skills_prefix))
    if target == NANGATE_PDK_TARGET:
        return _is_nangate_cache_source(source)
    if target.startswith(("/work/", f"{BOOLEY_DIR_TARGET}/")):
        return source == docker_mount_path(_mask_source_dir())
    return False


def _is_host_skill_name(name: str) -> bool:
    """Whether *name* is one path component, the shape of a host skill entry."""
    return bool(name) and "/" not in name and name not in {".", ".."}


def _is_host_skill_source(name: str, source: str) -> bool:
    """Whether *source* is the real directory of the host skill *name*."""
    host = host_path_from_docker_mount(source)
    if host is None or not _is_host_skill_name(name):
        return False
    home = Path.home()
    for root in (home / ".claude" / "skills", home / ".agents" / "skills"):
        try:
            real = (root / name).resolve(strict=True)
            if os.path.normcase(real) == os.path.normcase(host) and (real / "SKILL.md").is_file():
                return True
        except (OSError, RuntimeError):
            continue
    return False


def _validate_host_skill_sources(spec: sandbox_spec.SandboxSpec) -> None:
    """Refuse a host-skill bind whose source is not that skill's current real directory.

    Issuance and a container start call this; attach and Doctor rely on the container
    matching the spec this check passed when it started.
    """
    skills_prefix = f"{sandbox_spec.HOST_SKILLS_SIDECAR}/"
    for bind in spec.bind_mounts:
        target = posixpath.normpath(bind.target)
        name = target.removeprefix(skills_prefix)
        if target.startswith(skills_prefix) and not _is_host_skill_source(name, bind.source):
            _refuse_bind_source(target, bind.source)


def _refuse_bind_source(target: str, source: str) -> NoReturn:
    """Refuse the bind at *target*: its source is missing or not one it may read."""
    host = host_path_from_docker_mount(source)
    if host is not None and not host.exists():
        raise RuntimeSpecError(f"generated bind source for {target} is missing: {source}")
    raise RuntimeSpecError(f"issued SandboxSpec binds an unauthorized host source at {target}")


def _is_nangate_cache_source(source: str) -> bool:
    """Whether *source* is a directory under the Booley config directory's ``pdk`` folder."""
    host = host_path_from_docker_mount(source)
    if host is None or ".." in host.parts:
        return False
    pdk = config_dir().absolute() / "pdk"
    candidate = Path(os.path.normpath(host))
    return candidate != pdk and candidate.is_relative_to(pdk)


def _validate_bind_source_authority(
    spec: sandbox_spec.SandboxSpec, checked_targets: frozenset[str]
) -> None:
    """Refuse a bind that reads a host path its target is not authorized for.

    *checked_targets* are the targets whose exact source other checks already pin.
    """
    for bind in spec.bind_mounts:
        target = posixpath.normpath(bind.target)
        if target not in checked_targets and not _bind_source_authorized(target, bind.source):
            _refuse_bind_source(target, bind.source)


def _validate_typed_mounts(
    project: Path,
    spec: sandbox_spec.SandboxSpec,
    requirements: eda_requirements.SessionEdaRequirements,
    stamp: Issuance,
    t3_policy: tuple[bytes | None, bool] | None,
    *,
    published: bool,
) -> None:
    raw_mounts = _typed_mounts_to_raw(project, spec)
    shadow = _require_project_data_mount(
        raw_mounts, stamp.project_data_source, project, layout=stamp.project_data_layout
    )
    assert stamp.project_data_source is not None
    _validate_allowed_cli_policies(project, Path(stamp.project_data_source), spec)
    if stamp.project_data_layout == "canonical-alias" and not _project_data_alias_capable(
        stamp.image_id
    ):
        raise RuntimeSpecError(
            "issued image no longer proves the canonical Booley Directory alias"
        )
    _validate_state_volume(raw_mounts, dict(spec.cli_policies), project)
    _validate_seed_targets(raw_mounts, dict(spec.cli_policies))
    if requirements.installation_mount is not None:
        _require_exact_readonly_mount(raw_mounts, requirements.installation_mount)
    elif any(_mount_target(m) == CONTAINER_TARGET for m in raw_mounts):
        raise RuntimeSpecError("issued SandboxSpec exposes Vivado without host authorization")
    policy, _changed = t3_policy or _narrowed_t3_policy_for_record(spec.image, spec.cli_policies)
    if policy is not None:
        digest = hashlib.sha256(policy).hexdigest()
        _require_t3_policy_mount(raw_mounts, digest)
        if published:
            _validate_t3_policy_artifact(t3_policy_file(digest), policy)
    elif any(_mount_target(m) == T3_POLICY_TARGET for m in raw_mounts):
        raise RuntimeSpecError("unexpected T3 Code policy mount without allowed Agent CLIs")
    _validate_overlaps(raw_mounts)
    _validate_mount_surfaces(raw_mounts, shadow)
    _validate_physical_disjointness((project, *_writable_bind_sources(raw_mounts)))
    if published:
        _validate_bind_sources(raw_mounts)
    _validate_bind_source_authority(
        spec, frozenset({"/work", BOOLEY_DIR_TARGET, shadow, CONTAINER_TARGET, T3_POLICY_TARGET})
    )


def _validate_forwarded_credentials(spec: sandbox_spec.SandboxSpec) -> None:
    """No Host MCP endpoint, and no forwarded key beyond what the Agent CLI policies allow."""
    if "BOOLEY_HOST_MCP_URL" in spec.env or "BOOLEY_HOST_MCP_URL" in spec.forwarded_env_keys:
        raise RuntimeSpecError("Host MCP environment is forbidden")
    allowed_fwd = frozenset().union(
        *(auth_token.allowed_credential_keys(c, p) for c, p in spec.cli_policies.items())
    )
    if spec.cli_policies.get("codex") == GATEWAY_AUTH:
        allowed_fwd |= frozenset(GATEWAY_FORWARDED_ENV)
    if not set(spec.forwarded_env_keys).issubset(allowed_fwd):
        raise RuntimeSpecError("issued SandboxSpec forwards disallowed environment keys")


def _validate_allowed_cli_policies(
    project: Path, project_data: Path, spec: sandbox_spec.SandboxSpec
) -> None:
    """Refuse an Agent CLI policy the current ``[agent]`` section does not list."""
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
    if any(found.policies.get(cli) != policy for cli, policy in spec.cli_policies.items()):
        raise RuntimeSpecError("issued Sandbox Agent CLI policies exceed [agent] clis")


def _validate_sealed_spec(
    project: Path,
    spec: sandbox_spec.SandboxSpec,
    stamp: Issuance,
    requirements: eda_requirements.SessionEdaRequirements,
    egress: str,
    t3_policy: tuple[bytes | None, bool] | None,
    *,
    published: bool,
) -> None:
    """Admission's deny list and host-authority checks of one sealed spec.

    *t3_policy* is the narrowed T3 Code policy and whether it differs from the
    image's, or ``None`` to read it from the spec's image. *published* adds the
    checks of the host files issuance creates (the published policy file and the
    bind sources), which preparation lacks.
    """
    _validate_typed_core(spec, requirements, egress)
    _validate_typed_mounts(project, spec, requirements, stamp, t3_policy, published=published)
    _validate_forwarded_credentials(spec)


def _require_host_egress(spec: sandbox_spec.SandboxSpec, egress: str) -> None:
    """Refuse a spec issued for the other host egress mode."""
    declared = declared_egress(spec.env.get("BOOLEY_EGRESS"))
    if spec.egress != egress or declared != egress:
        actual = declared if declared != egress else spec.egress
        raise EgressDriftError(
            f"Sandbox spec egress mode '{actual}' differs from host [sandbox] egress = '{egress}'"
        )


def validate_issued(project_root: Path, *, read_only: bool = False) -> IssuedSandboxSpec:
    """Validate the persisted v6 SandboxSpec in ProjectStore against live host authority.

    *read_only* reads EDA authority without taking its lock, so inspection
    creates no host state; a caller about to start the Sandbox leaves it off.
    """
    project = project_root.resolve(strict=True)
    egress = _host_egress_mode()
    record = load_issued_record(project)
    spec, stamp = record.spec, record.issuance
    if (
        sandbox_spec.spec_digest(spec) != stamp.spec_sha256
        or spec.env.get(sandbox_spec.SPEC_DIGEST_ENV) != stamp.spec_sha256
        or spec.labels.get(sandbox_spec.SPEC_DIGEST_LABEL) != stamp.spec_sha256
    ):
        raise RuntimeSpecError("host-issued SandboxSpec digest does not match issuance metadata")
    # The container is labelled from the spec, and every issuance label must reach it; the
    # digest ignores the derived ones.
    sealing = (item.split("=", 1) for item in labels(stamp))
    if any(spec.labels.get(key) != value for key, value in sealing):
        raise RuntimeSpecError("issued SandboxSpec sealing labels differ from its issuance")
    _reject_external_issued_source(project, stamp.project_data_source)
    _require_host_egress(spec, egress)
    with (
        _authority_errors(spec),
        _typed_issuance_requirements(project, spec, stamp, read_only=read_only) as leased,
    ):
        _validate_image_identity_value(spec.image, stamp)
        requirements = eda_requirements.with_relay_identity(
            leased, runner=host_docker.relay_docker
        )
        _validate_sealed_spec(project, spec, stamp, requirements, egress, None, published=True)
        _validate_grant_identity(stamp, requirements)
    return record


def require_current_spec(project_root: Path, issued: IssuedSandboxSpec) -> None:
    """Refuse an issued spec that issuing now would not reproduce; never re-issues.

    The rebuild reads the Nangate cache from the issued bind, because the Runtime
    layer cannot ask the Harness which cache is ready.
    """
    spec = issued.spec
    nangate = next((b.source for b in spec.bind_mounts if b.target == NANGATE_PDK_TARGET), None)
    request = IssuanceRequest(
        project_root,
        spec.image if spec.image.startswith("sha256:") else None,
        nangate_pdk_root=host_path_from_docker_mount(nangate) if nangate else None,
    )
    try:
        rebuilt, _mounts = rebuild_sandbox_spec(request)
    except RuntimeSpecError:
        raise
    except (RuntimeError, OSError, ValueError) as exc:
        raise RuntimeSpecError(f"cannot rebuild the Sandbox spec: {exc}") from exc
    if sandbox_spec.spec_digest(rebuilt) != issued.issuance.spec_sha256:
        raise SpecDriftError(
            "Sandbox spec is out of date with the Project configuration (- issued, + current)",
            tuple(sandbox_spec.bounded_spec_differences(rebuilt, sandbox_spec.comparable(spec))),
        )
    # Docker runs the stored spec, so its host skills are checked as stored.
    _validate_host_skill_sources(spec)


def spec_project_data_layout(spec: sandbox_spec.SandboxSpec) -> str:
    """Return the Booley Directory layout the spec mounts: `legacy` or `canonical-alias`."""
    return (
        "legacy"
        if any(bind.target == BOOLEY_DIR_TARGET for bind in spec.bind_mounts)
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
