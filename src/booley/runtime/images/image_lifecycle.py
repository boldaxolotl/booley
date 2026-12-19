"""Authoritative provenance and ancestry reconciliation for Sandbox Images."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from booley.core import docker_cli
from booley.core.booley_dir import BooleyPaths
from booley.core.booley_dir_parts import BOOLEY_TOML, PROJECT_DOCKER
from booley.core.boundary import (
    BoundaryError,
    is_str_list,
    require_dict,
    require_opt_str,
    require_str,
    require_str_value,
)
from booley.core.file_hash import file_sha256
from booley.runtime import host_docker
from booley.runtime.images import image_inspection, project_image
from booley.runtime.images.build_stamp import (
    embedded_wheel_source_fingerprint,
    resolve_wheel_source_fingerprint,
)
from booley.runtime.images.image_build_contracts import (
    ImageBuildContractMetadataError,
    ImageBuildContracts,
    expected_image_build_contracts,
)
from booley.runtime.images.image_contract import (
    IMAGE_SCHEMA,
    LABEL_IMAGE_PARENT_ID,
    LABEL_IMAGE_SCHEMA,
    ImageContractError,
    ImageContractMetadata,
    ImageLayer,
    LayerInputs,
    OwnershipKind,
    ParentIdKind,
    SandboxFlavor,
    classify_configured_image,
    collect_context_digests,
    compute_input_hash,
    decode_image_contract,
    packaged_layer_inputs,
    repo_layer_inputs,
)
from booley.runtime.images.image_identity import ImageMetadata
from booley.runtime.images.image_provenance import (
    ENV_SANDBOX_FLAVOR,
    LABEL_RUNTIME_BASE_CONTRACT,
    LABEL_STANDARD_SUBSTRATE_CONTRACT,
    LABEL_WHEEL_SHA256,
    LABEL_WHEEL_SOURCE_FINGERPRINT,
    is_local_image_id,
    normalize_registry_digest,
)
from booley.runtime.paths import docker_data_dir
from booley.runtime.platform_paths import run_captured_bounded

BASE_IMAGE = "booley-sandbox"
STABLE_RUNTIME_BASE_IMAGE = "booley-runtime-base:local"
STANDARD_SUBSTRATE_IMAGE = "booley-sandbox-standard-substrate:local"
RISCV_SUBSTRATE_IMAGE = "booley-sandbox-riscv-substrate:local"
FLAVOR_RECIPES = {"booley-sandbox-riscv": "Dockerfile.riscv"}
# Published images mark only the RISC-V flavor; the standard image sets no marker.
FLAVOR_MARKERS = {"booley-sandbox-riscv": "riscv"}
PUBLISHED_REGISTRY = "ghcr.io/boldaxolotl"
# Docker prints this for an absent repository or tag (digest-only and dangling
# images). Reference grammar forbids "<" and ">", so it is never a real name.
_DOCKER_MISSING_NAME = "<none>"
_STABLE_RELEASE_TAG = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)")


class Intent(StrEnum):
    """Caller intent for one image-lifecycle reconciliation."""

    CHECK = "check"
    ENSURE = "ensure"
    REFRESH = "refresh"


class ArtifactPolicy(StrEnum):
    """Ordered acquisition policy for Booley-shipped Sandbox Images."""

    LOCAL_ONLY = "local-only"
    VERIFIED_RELEASE_ONLY = "verified-release-only"
    VERIFIED_RELEASE_THEN_LOCAL = "verified-release-then-local"


class Status(StrEnum):
    """Observable outcome of image-lifecycle reconciliation."""

    CURRENT = "current"
    STALE = "stale"
    CHANGED = "changed"
    EXTERNAL = "external"


class ImageRole(StrEnum):
    """One independently compatible node in the managed Sandbox Image graph."""

    RUNTIME_BASE = "runtime-base"
    STANDARD_SUBSTRATE = "standard-substrate"
    RISCV_SUBSTRATE = "riscv-substrate"
    PROJECT_SUBSTRATE = "project-substrate"
    PROJECT_OVERLAY = "project-overlay"
    WHEEL_OVERLAY = "wheel-overlay"
    EXTERNAL = "external"


class PlanAction(StrEnum):
    """The mutation, if any, needed to converge one image node."""

    REUSE = "reuse"
    BUILD = "build"
    PULL = "pull"


class ImageLifecycleError(RuntimeError):
    """A managed Sandbox Image could not be reconciled or verified."""


class InstalledImageContractError(ImageLifecycleError):
    """An installed Booley artifact lacks valid image compatibility metadata."""


@dataclass(frozen=True, slots=True)
class ProjectImageScope:
    """One Project's selected Sandbox Image."""

    project_root: Path


@dataclass(frozen=True, slots=True)
class HostImageScope:
    """The daemon-wide host chain (runtime base, standard substrate, ``booley-sandbox``).

    Host Bootstrap owns it. The installation's artifact policy decides the plan: a
    local chain, or the published ``booley-sandbox`` on an official release.
    """


@dataclass(frozen=True)
class Diagnostic:
    """Typed lifecycle fact for presentation by a caller."""

    code: str
    message: str


@dataclass(frozen=True, slots=True)
class ImageReference:
    """One exact local Docker reference and its immutable artifact ID."""

    reference: str
    image_id: str


@dataclass(frozen=True, slots=True)
class ImageCleanup:
    """Release-tag cleanup facts produced by one lifecycle reconciliation."""

    pending: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    retained_required: tuple[str, ...] = ()


@dataclass(frozen=True)
class LifecycleResult:
    """Stable facts returned across the image-lifecycle seam."""

    selected_reference: str
    selected_id: str | None
    status: Status
    changed_images: tuple[str, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()
    payload_fingerprint: str | None = None
    cleanup: ImageCleanup = field(default_factory=ImageCleanup)
    wheel_source_fingerprint: str | None = None
    wheel_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class PlanStep:
    """One deterministic lifecycle decision and its stable reason code."""

    reference: str
    role: ImageRole
    action: PlanAction
    reason: Diagnostic
    source_reference: str | None = None
    source_image_id: str | None = None


@dataclass(frozen=True, slots=True)
class LifecyclePlan:
    """Pure, ordered convergence decision for one selected Sandbox Image."""

    nodes: tuple[ImageNode, ...]
    steps: tuple[PlanStep, ...]
    selected_reference: str
    project_root: Path | None  # None marks the host plan
    acquisition_policy: ArtifactPolicy = ArtifactPolicy.LOCAL_ONLY


@dataclass(frozen=True, slots=True)
class PreparedImage:
    """Verified transaction-scoped artifact and its realized ancestry.

    ``source_reference`` is the reference or image ID it was staged or reused as.
    """

    reference: str
    source_reference: str
    image_id: str
    parent_artifact: str | None
    wheel_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class TagSnapshot:
    """Managed tag identity captured before transaction commit."""

    reference: str
    image_id: str | None


@dataclass(frozen=True, slots=True)
class PreparedConvergence:
    """Staged or reused images, verified, not yet adopted onto managed tags."""

    plan: LifecyclePlan
    candidates: tuple[PreparedImage, ...]
    prior_tags: tuple[TagSnapshot, ...]


@dataclass(frozen=True)
class ImageNode:
    reference: str
    recipe: Path
    version: str = ""
    parent: str | None = None
    role: ImageRole | None = None
    wheel_source_fingerprint: str | None = None
    runtime_base_contract: str | None = None
    standard_substrate_contract: str | None = None
    acquisition_policy: ArtifactPolicy = ArtifactPolicy.LOCAL_ONLY
    published_reference: str | None = None
    manual_parent: str | None = None
    generated_files: tuple[tuple[str, str], ...] = ()
    flavor: SandboxFlavor = SandboxFlavor.STANDARD
    context: Path | None = None  # the Project Docker directory, for Project layers


class DockerPort(Protocol):
    def image_id(self, image: str) -> str | None: ...

    def inspect(self, image: str) -> ImageMetadata | None: ...

    def repo_digests(self, image: str) -> tuple[str, ...]: ...

    def image_references(self) -> tuple[ImageReference, ...]: ...

    def container_image_ids(self) -> frozenset[str]: ...

    def tag(self, source: str, target: str) -> None: ...

    def remove_tag(self, image: str) -> None: ...


class TransactionBuildPort(Protocol):
    """Role-aware builder: ``prepare`` stages via ``--iidfile`` and returns an inspectable image ID.

    When the daemon indexes an untagged staged image by its manifest digest rather than the
    ``--iidfile`` config digest, ``prepare`` resolves the inspectable daemon image ID from build
    metadata. A pull or runtime-base acquisition returns a reference instead. It never writes a
    managed tag.
    """

    source_root: Path | None

    def prepare(self, node: ImageNode, *, parent_reference: str | None, iidfile: Path) -> str: ...


def _is_transaction_tag(reference: str) -> bool:
    """True for a transient ``:parent`` tag held in memory during one transaction."""
    return reference.startswith("booley-lifecycle-") and reference.endswith(":parent")


def _expected_version() -> str:
    import booley

    return booley.version_attribution.version


def _expected_wheel_source_fingerprint() -> str | None:
    import booley

    root = booley.version_attribution.source_root
    return (
        resolve_wheel_source_fingerprint(root)
        if root is not None
        else embedded_wheel_source_fingerprint()
    )


def _direct_booley_dir(project_root: Path) -> Path:
    return BooleyPaths.for_checkout(project_root).checkout_dir


def _project_docker_dir(project_root: Path) -> Path:
    """Return the Project's Docker recipe directory: Common, so every checkout shares main's."""
    return BooleyPaths.for_checkout(project_root).path(PROJECT_DOCKER)


def _sandbox_config(project_root: Path) -> dict[str, object]:
    try:
        config = BOOLEY_TOML.under(_direct_booley_dir(project_root))
    except FileNotFoundError:
        return {}
    if not config.is_file():
        return {}
    try:
        with config.open("rb") as config_file:
            document = tomllib.load(config_file)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ImageLifecycleError(f"could not read {config}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ImageLifecycleError(f"could not parse {config}: {exc}") from exc
    raw = document.get("sandbox")
    if raw is None:
        return {}
    try:
        return require_dict(raw, field="[sandbox]")
    except BoundaryError as exc:
        raise ImageLifecycleError(f"invalid {config}: {exc}") from exc


def _configured_image(project_root: Path) -> str | None:
    sandbox = _sandbox_config(project_root)
    try:
        raw = require_opt_str(sandbox, "image", field="sandbox.image")
    except BoundaryError as exc:
        raise ImageLifecycleError(f"invalid sandbox.image: {exc}") from exc
    return raw.strip() if raw is not None else None


def _configured_requirements(
    project_root: Path,
) -> tuple[str, list[str], list[str], list[str]] | None:
    """Consolidate ``[sandbox].pip_requirements`` into ``(body, kept, skipped, dropped)``.

    ``None`` when no requirements file is configured.
    """
    raw = _sandbox_config(project_root).get("pip_requirements")
    if raw is not None and not is_str_list(raw):
        raise ImageLifecycleError("[sandbox].pip_requirements must be a list of strings")
    requested = raw if isinstance(raw, list) else None
    requirements, missing = project_image.resolve_requirements(project_root, requested)
    if missing:
        raise ImageLifecycleError(
            "configured sandbox pip requirements are missing: " + ", ".join(missing)
        )
    if not requirements:
        return None
    return project_image.consolidated_requirements(project_root, requirements)


def _project_requirements_body(project_root: Path) -> str | None:
    consolidated = _configured_requirements(project_root)
    if consolidated is None:
        return _user_project_requirements(project_root)
    body, kept, _skipped, _dropped = consolidated
    return body if kept else None


def baked_project_requirements(
    project_root: Path,
) -> tuple[str, list[str], list[str], list[str]] | None:
    """Return ``(body, kept, skipped, dropped)`` when the configured pins shape the image.

    ``None`` when nothing is configured, or when the Project image is not built
    from the consolidated pins: an external image, a hand-written Dockerfile, or
    a hand-edited ``requirements.txt`` that replaces the generated one.
    """
    consolidated = _configured_requirements(project_root)
    if consolidated is None:
        return None
    if is_externally_managed(project_root):
        return None
    try:
        dockerfile = _project_docker_dir(project_root) / "Dockerfile"
    except FileNotFoundError:
        return None
    if dockerfile.is_file() and not project_image.is_managed_generated_file(dockerfile):
        return None
    if _user_project_requirements(project_root) is not None:
        return None
    return consolidated


def _user_project_requirements(project_root: Path) -> str | None:
    try:
        requirements = _project_docker_dir(project_root) / "requirements.txt"
    except FileNotFoundError:
        return None
    if not requirements.is_file() or project_image.is_managed_generated_file(requirements):
        return None
    try:
        return requirements.read_text(encoding="utf-8")
    except OSError as exc:
        raise ImageLifecycleError(
            f"cannot read Project requirements {requirements}: {exc}"
        ) from exc


def uses_managed_project_overlay(project_root: Path) -> bool:
    """Whether *project_root* uses a Booley-managed Project image overlay."""
    selected = _selected_reference(project_root)
    if selected != project_image.project_image_name(project_root):
        return False
    dockerfile = _project_docker_dir(project_root) / "Dockerfile"
    if _manual_parent(project_root) is not None:
        return True
    return _project_requirements_body(project_root) is not None and (
        not dockerfile.is_file() or project_image.is_managed_generated_file(dockerfile)
    )


def _selected_reference(project_root: Path) -> str:
    from booley.config.sandbox import project_sandbox_image

    return project_sandbox_image(project_root)


def _logical_reference(project_root: Path) -> str:
    configured = _configured_image(project_root)
    return (
        BASE_IMAGE
        if not configured or configured == project_image.project_image_name(project_root)
        else configured
    )


def is_externally_managed(project_root: Path) -> bool:
    """Whether ``[sandbox].image`` names an image Booley neither builds nor refreshes."""
    kind = classify_configured_image(
        _configured_image(project_root), project_identity=str(project_root.resolve())
    )
    return kind is OwnershipKind.EXTERNAL


def project_sandbox_flavor(project_root: Path) -> SandboxFlavor:
    """The flavor of the shipped image the Project's layers build on."""
    if _logical_reference(project_root) in FLAVOR_RECIPES:
        return SandboxFlavor.RISCV
    return SandboxFlavor.STANDARD


def _manual_parent(project_root: Path) -> str | None:
    try:
        recipe = _project_docker_dir(project_root) / "Dockerfile"
    except FileNotFoundError:
        return None
    if not recipe.is_file():
        return None
    if project_image.is_managed_generated_file(recipe):
        return None
    observed = project_image.dockerfile_parent_image(recipe)
    normalized = observed or ""
    if normalized.startswith("docker.io/library/"):
        normalized = normalized.removeprefix("docker.io/library/")
    if normalized.endswith(":latest"):
        normalized = normalized.removesuffix(":latest")
    if normalized == _logical_reference(project_root):
        return observed
    import logging

    logging.getLogger(__name__).warning(
        "Project Docker recipe ignored: selected image %r differs from parsed FROM %r (or ambiguous ancestry)",
        _logical_reference(project_root),
        observed,
    )
    return None


def expected_build_contracts() -> ImageBuildContracts:
    """Return the expected Sandbox Image build contracts for the current installation."""
    return _expected_image_build_contracts()


def _expected_image_build_contracts() -> ImageBuildContracts:
    import booley

    try:
        return expected_image_build_contracts(booley.version_attribution)
    except ImageBuildContractMetadataError as exc:
        raise InstalledImageContractError(
            "installed Booley distribution lacks valid Sandbox Image compatibility "
            "metadata; install a current published booley-rtl wheel (or rebuild it "
            "through Booley's stamped wheel path), then run the command again"
        ) from exc


def _graph_node(
    *,
    reference: str,
    role: ImageRole,
    recipe: Path,
    parent: ImageNode | None,
    wheel_source_fingerprint: str | None = None,
    policy: ArtifactPolicy = ArtifactPolicy.LOCAL_ONLY,
    image_build_contracts: ImageBuildContracts | None = None,
) -> ImageNode:
    return ImageNode(
        reference=reference,
        recipe=recipe,
        version=_expected_version(),
        parent=parent.reference if parent else None,
        role=role,
        wheel_source_fingerprint=wheel_source_fingerprint,
        runtime_base_contract=(
            image_build_contracts.runtime_base if image_build_contracts is not None else None
        ),
        standard_substrate_contract=(
            image_build_contracts.standard_substrate if image_build_contracts is not None else None
        ),
        acquisition_policy=policy,
        flavor=parent.flavor if parent else SandboxFlavor.STANDARD,
    )


def _source_graph(project_root: Path, selected: str) -> tuple[ImageNode, ...]:
    docker_dir = docker_data_dir()
    contracts = _expected_image_build_contracts()
    runtime, standard = _source_graph_base(contracts, docker_dir)
    standard = replace(standard, reference=f"{selected}-standard-substrate")
    nodes = [runtime, standard]
    substrate = standard
    if _logical_reference(project_root) == "booley-sandbox-riscv":
        substrate = replace(
            _source_graph_riscv(standard, docker_dir), reference=f"{selected}-riscv-substrate"
        )
        nodes.append(substrate)
    manual = _manual_parent(project_root)
    if manual is None and _project_requirements_body(project_root) is not None:
        project_node = _source_graph_project(project_root, selected, substrate)
        nodes.append(project_node)
        substrate = project_node
    overlay = _wheel_overlay_node(
        f"{selected}-wheel" if manual else selected,
        docker_dir,
        substrate,
        _required_wheel_source_fingerprint(),
        contracts,
    )
    nodes.append(overlay)
    if manual:
        nodes.append(_manual_overlay(project_root, selected, overlay, manual))
    return tuple(nodes)


def _required_wheel_source_fingerprint() -> str:
    wheel_source = _expected_wheel_source_fingerprint()
    if wheel_source is None:
        raise ImageLifecycleError("could not determine the Booley wheel-source fingerprint")
    return wheel_source


def _host_graph(policy: ArtifactPolicy) -> tuple[ImageNode, ...]:
    """The published image on an official release, else the chain a default Project plans."""
    contracts = _expected_image_build_contracts()
    if policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY:
        return (_complete_release_node(BASE_IMAGE, contracts),)
    docker_dir = docker_data_dir()
    runtime, standard = _source_graph_base(contracts, docker_dir)
    overlay = _wheel_overlay_node(
        BASE_IMAGE, docker_dir, standard, _required_wheel_source_fingerprint(), contracts
    )
    return (runtime, standard, overlay)


def _wheel_overlay_node(
    reference: str,
    docker_dir: Path,
    parent: ImageNode,
    wheel_source: str,
    contracts: ImageBuildContracts,
) -> ImageNode:
    """Wheel overlay on *parent*."""
    return _graph_node(
        reference=reference,
        role=ImageRole.WHEEL_OVERLAY,
        recipe=docker_dir / "Dockerfile.wheel",
        parent=parent,
        wheel_source_fingerprint=wheel_source,
        image_build_contracts=contracts,
    )


def _manual_overlay(
    project_root: Path, selected: str, parent: ImageNode, observed: str
) -> ImageNode:
    recipe = _project_docker_dir(project_root) / "Dockerfile"
    node = _graph_node(
        reference=selected,
        role=ImageRole.PROJECT_OVERLAY,
        recipe=recipe,
        parent=parent,
        wheel_source_fingerprint=parent.wheel_source_fingerprint,
    )
    return replace(
        node,
        manual_parent=observed,
        context=_project_docker_dir(project_root),
        runtime_base_contract=parent.runtime_base_contract,
        standard_substrate_contract=parent.standard_substrate_contract,
    )


def _source_graph_base(
    contracts: ImageBuildContracts, docker_dir: Path
) -> tuple[ImageNode, ImageNode]:
    runtime = _graph_node(
        reference=STABLE_RUNTIME_BASE_IMAGE,
        role=ImageRole.RUNTIME_BASE,
        recipe=docker_dir / "Dockerfile.base",
        parent=None,
    )
    runtime = replace(runtime, runtime_base_contract=contracts.runtime_base)
    standard = _graph_node(
        reference=STANDARD_SUBSTRATE_IMAGE,
        role=ImageRole.STANDARD_SUBSTRATE,
        recipe=docker_dir / "Dockerfile.substrate",
        parent=runtime,
    )
    return runtime, standard


def _source_graph_riscv(standard: ImageNode, docker_dir: Path) -> ImageNode:
    node = _graph_node(
        reference=RISCV_SUBSTRATE_IMAGE,
        role=ImageRole.RISCV_SUBSTRATE,
        recipe=docker_dir / "Dockerfile.riscv",
        parent=standard,
    )
    return replace(node, flavor=SandboxFlavor.RISCV)


def _source_graph_project(project_root: Path, selected: str, substrate: ImageNode) -> ImageNode:
    requirements_body = _project_requirements_body(project_root)
    dockerfile = _project_docker_dir(project_root) / "Dockerfile"
    generated_recipe, requirements_content = project_image.managed_project_image_files(
        requirements_body or "", parent_image=project_image.MANAGED_PROJECT_PARENT
    )
    files = (("Dockerfile", generated_recipe),)
    if _user_project_requirements(project_root) is None:
        files = (*files, ("requirements.txt", requirements_content))
    node = _graph_node(
        reference=f"{selected}-substrate",
        role=ImageRole.PROJECT_SUBSTRATE,
        recipe=dockerfile,
        parent=substrate,
    )
    return replace(node, generated_files=files, context=dockerfile.parent)


def _complete_release_node(selected: str, contracts: ImageBuildContracts) -> ImageNode:
    """Model a shipped Sandbox Image exactly as the release workflow publishes it."""
    wheel_source = _expected_wheel_source_fingerprint()
    if wheel_source is None:
        raise ImageLifecycleError("installed release has no wheel-source fingerprint")
    node = _graph_node(
        reference=selected,
        role=ImageRole.WHEEL_OVERLAY,
        recipe=docker_data_dir() / "Dockerfile.wheel",
        parent=None,
        wheel_source_fingerprint=wheel_source,
        policy=ArtifactPolicy.VERIFIED_RELEASE_ONLY,
        image_build_contracts=contracts,
    )
    flavor = SandboxFlavor.RISCV if selected in FLAVOR_MARKERS else SandboxFlavor.STANDARD
    return replace(node, flavor=flavor)


def _release_project_overlay(project_root: Path, selected: str, parent: ImageNode) -> ImageNode:
    requirements_body = _project_requirements_body(project_root)
    if requirements_body is None:
        raise ImageLifecycleError("managed Project overlay has no Project requirements")
    generated_recipe, requirements_content = project_image.managed_project_image_files(
        requirements_body, parent_image=project_image.MANAGED_PROJECT_PARENT
    )
    files = (("Dockerfile", generated_recipe),)
    if _user_project_requirements(project_root) is None:
        files = (*files, ("requirements.txt", requirements_content))
    recipe = docker_data_dir() / "Dockerfile.project-overlay"
    node = _graph_node(
        reference=selected,
        role=ImageRole.PROJECT_OVERLAY,
        recipe=recipe,
        parent=parent,
        wheel_source_fingerprint=parent.wheel_source_fingerprint,
    )
    return replace(
        node,
        generated_files=files,
        context=_project_docker_dir(project_root),
        version=parent.version,
        runtime_base_contract=parent.runtime_base_contract,
        standard_substrate_contract=parent.standard_substrate_contract,
    )


def _hybrid_release_graph(
    project_root: Path, selected: str, contracts: ImageBuildContracts
) -> tuple[ImageNode, ...]:
    configured = _configured_image(project_root)
    published_parent = configured if configured in FLAVOR_RECIPES else BASE_IMAGE
    parent = replace(
        _complete_release_node(published_parent, contracts),
        reference=f"{selected}-release",
        published_reference=published_parent,
    )
    return (
        parent,
        _manual_overlay(project_root, selected, parent, manual)
        if (manual := _manual_parent(project_root))
        else _release_project_overlay(project_root, selected, parent),
    )


def _planned_reason(
    node: ImageNode, docker: DockerPort, *, parent_invalid: bool
) -> Diagnostic | None:
    metadata = docker.inspect(node.reference)
    if metadata is None:
        return Diagnostic("missing", "managed artifact is missing")
    if parent_invalid:
        return Diagnostic("parent-changed", "a selected ancestor must be replaced")
    parent = docker.inspect(node.parent) if node.parent is not None else None
    return _contract_reason(node, metadata, parent, source_root=_planning_source_root())


def _planning_source_root() -> Path | None:
    import booley

    return booley.version_attribution.source_root


def _contract_reason(
    node: ImageNode,
    metadata: ImageMetadata,
    parent: ImageMetadata | None,
    *,
    source_root: Path | None,
) -> Diagnostic | None:
    """Decide currency from schema ``"1"``, the input hash, the parent ID, and retained metadata."""
    if metadata.label(LABEL_IMAGE_SCHEMA) != IMAGE_SCHEMA:
        return Diagnostic(
            "legacy-migration",
            "image predates the schema-1 Sandbox Image contract (older provenance labels); "
            "it will be rebuilt",
        )
    assert node.role is not None
    try:
        decoded = decode_image_contract(metadata, layer=ImageLayer(node.role.value))
    except ImageContractError as exc:
        return Diagnostic("inputs-changed", f"invalid schema-1 contract: {exc}")
    return (
        _parent_id_reason(node, decoded, parent)
        or _flavor_reason(node, metadata, decoded)
        or _input_hash_reason(node, decoded, parent, source_root)
        or _retained_reason(node, decoded)
        or _descent_reason(parent, metadata)
    )


def _parent_id_reason(
    node: ImageNode, decoded: ImageContractMetadata, parent: ImageMetadata | None
) -> Diagnostic | None:
    recorded = decoded.parent
    if node.acquisition_policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY:
        if recorded is None or recorded.kind is not ParentIdKind.REGISTRY_DIGEST:
            return Diagnostic("parent-changed", "release ancestry is not digest-qualified")
        return None
    if node.parent is None:
        return None
    if parent is None:
        return Diagnostic("parent-changed", "reusable parent artifact is missing")
    if recorded is None or recorded.canonical != parent.image_id:
        return Diagnostic("parent-changed", "recorded immutable parent differs")
    return None


def _flavor_reason(
    node: ImageNode, metadata: ImageMetadata, decoded: ImageContractMetadata
) -> Diagnostic | None:
    found = decoded.retained.sandbox_flavor
    if found is node.flavor:
        return None
    mismatch = _release_flavor_mismatch(node, metadata)
    return Diagnostic(
        "inputs-changed", mismatch or f"image flavor is {found.value}, not {node.flavor.value}"
    )


def _input_hash_reason(
    node: ImageNode,
    decoded: ImageContractMetadata,
    parent: ImageMetadata | None,
    source_root: Path | None,
) -> Diagnostic | None:
    expected = expected_layer_inputs(
        node, parent.image_id if parent is not None else None, source_root=source_root
    )
    if expected is not None and decoded.input_hash != compute_input_hash(expected):
        return Diagnostic("inputs-changed", "layer build inputs changed")
    return None


def _retained_reason(node: ImageNode, decoded: ImageContractMetadata) -> Diagnostic | None:
    retained = decoded.retained
    if (
        node.acquisition_policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY
        and retained.version != node.version
    ):
        return Diagnostic("version-changed", "the published release version differs")
    if node.wheel_source_fingerprint is not None and (
        retained.wheel_source_fingerprint != node.wheel_source_fingerprint
        or not retained.wheel_sha256
    ):
        return Diagnostic("inputs-changed", "wheel identity differs or is incomplete")
    if (
        node.runtime_base_contract is not None
        and retained.runtime_base_contract != node.runtime_base_contract
    ) or (
        node.standard_substrate_contract is not None
        and retained.standard_substrate_contract != node.standard_substrate_contract
    ):
        return Diagnostic("inputs-changed", "node-owned compatibility inputs changed")
    return None


def _descent_reason(parent: ImageMetadata | None, metadata: ImageMetadata) -> Diagnostic | None:
    if parent is not None and not descends_from(parent, metadata):
        return Diagnostic(
            "parent-changed", "filesystem layers do not descend from the verified parent"
        )
    return None


def expected_layer_inputs(
    node: ImageNode, parent_id: str | None, *, source_root: Path | None
) -> LayerInputs | None:
    """The schema-1 build inputs of *node*, or ``None`` when none can be computed.

    The build labels with this and the currency check compares against it, so they cannot
    drift. A runtime base or wheel overlay needs a source checkout; a verified release image
    has none; the shipped substrates hash the installed package data they are built from.
    """
    role = node.role
    assert role is not None, "a managed image node has a role"
    try:
        if role in {ImageRole.STANDARD_SUBSTRATE, ImageRole.RISCV_SUBSTRATE}:
            layer = ImageLayer(role.value)
            inputs = packaged_layer_inputs(
                docker_data_dir().parent, layer, parent_id=parent_id or ""
            )
        elif role in {ImageRole.PROJECT_SUBSTRATE, ImageRole.PROJECT_OVERLAY}:
            inputs = _project_layer_inputs(node, parent_id)
            compute_input_hash(inputs)
        elif role is ImageRole.RUNTIME_BASE and source_root is not None:
            inputs = repo_layer_inputs(source_root, ImageLayer.RUNTIME_BASE)
        elif (
            role is ImageRole.WHEEL_OVERLAY
            and source_root is not None
            and node.acquisition_policy is not ArtifactPolicy.VERIFIED_RELEASE_ONLY
        ):
            inputs = repo_layer_inputs(
                source_root,
                ImageLayer.WHEEL_OVERLAY,
                flavor=node.flavor,
                parent_id=parent_id,
                wheel_source_fingerprint=node.wheel_source_fingerprint,
            )
        else:
            return None
    except ImageContractError as exc:
        raise ImageLifecycleError(f"{node.reference} build inputs rejected: {exc}") from exc
    return inputs


def _project_layer_inputs(node: ImageNode, parent_id: str | None) -> LayerInputs:
    assert node.context is not None and node.role is not None
    overrides = {name: body.encode() for name, body in node.generated_files}
    digests = collect_context_digests(node.context, overrides=overrides)
    return LayerInputs(
        layer=ImageLayer(node.role.value),
        flavor=node.flavor,
        dockerfile_sha256=(
            digests["Dockerfile"]
            if node.role is ImageRole.PROJECT_SUBSTRATE
            else file_sha256(node.recipe)
        ),
        context_file_digests=digests,
        parent_id=parent_id,
        requirements_sha256=digests["requirements.txt"] if node.generated_files else None,
    )


def _release_flavor_mismatch(node: ImageNode, metadata: ImageMetadata) -> str | None:
    """Describe a published release image whose flavor is not the configured one."""
    if node.acquisition_policy is not ArtifactPolicy.VERIFIED_RELEASE_ONLY:
        return None
    configured = node.published_reference or node.reference
    found = metadata.environment.get(ENV_SANDBOX_FLAVOR)
    if found == FLAVOR_MARKERS.get(configured):
        return None
    image = next((name for name, marker in FLAVOR_MARKERS.items() if marker == found), None)
    if found is None:
        image = BASE_IMAGE
    return (
        f"configured Sandbox Image is {configured} but the image is "
        f"{image or f'{ENV_SANDBOX_FLAVOR}={found}'}"
    )


def plan(
    scope: ProjectImageScope | HostImageScope,
    *,
    docker: DockerPort | None = None,
    artifact_policy: ArtifactPolicy = ArtifactPolicy.LOCAL_ONLY,
    intent: Intent = Intent.ENSURE,
) -> LifecyclePlan:
    """Observe and purely plan the minimal invalid closure for one Project or the host."""
    resolved_docker = docker or docker_adapter()
    if isinstance(scope, HostImageScope):
        return _plan_host(resolved_docker, intent, artifact_policy)
    if not isinstance(scope, ProjectImageScope):
        raise TypeError("incremental planning requires a ProjectImageScope or HostImageScope")
    root = scope.project_root.resolve()
    selected = _selected_reference(root)
    nodes = _planned_nodes(root, selected, resolved_docker, artifact_policy)
    steps = _plan_steps(nodes, resolved_docker, intent)
    return LifecyclePlan(nodes, steps, selected, root, artifact_policy)


def _plan_host(docker: DockerPort, intent: Intent, policy: ArtifactPolicy) -> LifecyclePlan:
    nodes = _host_graph(policy)
    return LifecyclePlan(
        nodes, _plan_steps(nodes, docker, intent, owns_runtime_base=True), BASE_IMAGE, None, policy
    )


def _planned_nodes(
    root: Path, selected: str, resolved_docker: DockerPort, artifact_policy: ArtifactPolicy
) -> tuple[ImageNode, ...]:
    logical = _logical_reference(root)
    if is_externally_managed(root):
        external = resolved_docker.inspect(selected)
        if external is None:
            raise ImageLifecycleError(
                f"externally managed Sandbox Image {selected!r} is missing; "
                "build or pull it explicitly"
            )
        node = ImageNode(
            selected,
            Path(),
            role=ImageRole.EXTERNAL,
            wheel_source_fingerprint=external.label(LABEL_WHEEL_SOURCE_FINGERPRINT) or "",
            runtime_base_contract=external.label(LABEL_RUNTIME_BASE_CONTRACT) or "",
            standard_substrate_contract=external.label(LABEL_STANDARD_SUBSTRATE_CONTRACT) or "",
        )
        nodes: tuple[ImageNode, ...] = (node,)
    else:
        contracts = _expected_image_build_contracts()
        if artifact_policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY:
            nodes = (
                replace(
                    _complete_release_node(logical, contracts),
                    reference=selected,
                    published_reference=logical,
                ),
            )
        elif artifact_policy is ArtifactPolicy.VERIFIED_RELEASE_THEN_LOCAL:
            nodes = _hybrid_release_graph(root, selected, contracts)
        else:
            nodes = _source_graph(root, selected)
    return nodes


def _external_step(node: ImageNode, docker: DockerPort) -> PlanStep:
    assert node.role is not None
    return PlanStep(
        node.reference,
        node.role,
        PlanAction.REUSE,
        Diagnostic("external", "externally managed image"),
        source_image_id=docker.image_id(node.reference),
    )


def _plan_action(node: ImageNode) -> PlanAction:
    if node.acquisition_policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY:
        return PlanAction.PULL
    return PlanAction.BUILD


def _plan_steps(
    nodes: tuple[ImageNode, ...],
    docker: DockerPort,
    intent: Intent,
    *,
    owns_runtime_base: bool = False,
) -> tuple[PlanStep, ...]:
    invalid = False
    steps: list[PlanStep] = []
    sources: dict[str, str] = {}
    for node in nodes:
        assert node.role is not None
        if node.role is ImageRole.EXTERNAL:
            steps.append(_external_step(node, docker))
            continue
        parent = sources.get(node.parent, node.parent) if node.parent is not None else None
        observed = replace(node, parent=parent)
        reason = _planned_reason(observed, docker, parent_invalid=invalid)
        if node.role is ImageRole.RUNTIME_BASE and not owns_runtime_base:
            if reason is not None:
                raise ImageLifecycleError(
                    f"Host runtime base {node.reference!r} is missing or stale ({reason.message}); "
                    "run `booley bootstrap --update` on the host before retrying Project initialization"
                )
        elif intent is Intent.REFRESH:
            reason = Diagnostic("refresh", "explicit refresh requested")
        if reason is not None and not invalid and intent is not Intent.REFRESH:
            reusable = _compatible_reference(observed, docker)
            if reusable is not None:
                sources[node.reference] = reusable
                steps.append(_reuse_step(node, docker, reusable))
                continue
        if reason is None:
            steps.append(_reuse_step(node, docker))
            continue
        invalid = True
        steps.append(PlanStep(node.reference, node.role, _plan_action(node), reason))
    return tuple(steps)


def _reuse_step(node: ImageNode, docker: DockerPort, source: str | None = None) -> PlanStep:
    assert node.role is not None
    return PlanStep(
        node.reference,
        node.role,
        PlanAction.REUSE,
        Diagnostic("current", "verified compatible immutable artifact"),
        source,
        source_image_id=docker.image_id(source or node.reference),
    )


def _compatible_reference(node, docker):
    for artifact in sorted(docker.image_references(), key=lambda row: row.reference):
        if artifact.reference.startswith("booley-lifecycle-"):
            continue
        candidate = replace(node, reference=artifact.reference)
        if _planned_reason(candidate, docker, parent_invalid=False) is None:
            return artifact.reference
    return None


def _parent_tag(transaction_id: str, node: ImageNode) -> str:
    role = node.role.value if node.role else "image"
    return f"booley-lifecycle-{transaction_id}-{role}:parent"


def _verify_prepared_image(
    node: ImageNode,
    reference: str,
    parent_artifact: str | None,
    docker: DockerPort,
    *,
    source_root: Path | None,
) -> PreparedImage:
    metadata = docker.inspect(reference)
    if metadata is None:
        raise ImageLifecycleError(f"{node.reference}: staged image {reference} disappeared")
    wheel_sha256 = metadata.label(LABEL_WHEEL_SHA256)
    if node.role in {ImageRole.WHEEL_OVERLAY, ImageRole.PROJECT_OVERLAY} and not wheel_sha256:
        raise ImageLifecycleError(f"prepared wheel overlay {reference!r} has no wheel SHA-256")
    parent = docker.inspect(parent_artifact) if parent_artifact is not None else None
    reason = _contract_reason(node, metadata, parent, source_root=source_root)
    if reason is not None:
        wrong = reason.message == _release_flavor_mismatch(node, metadata)
        kind = "is the wrong image" if wrong else "has invalid provenance"
        raise ImageLifecycleError(
            f"{node.reference}: staged image {reference} {kind}: {reason.message}"
        )
    if node.acquisition_policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY:
        parent_artifact = metadata.label(LABEL_IMAGE_PARENT_ID)
    return PreparedImage(
        node.reference, reference, metadata.image_id, parent_artifact, wheel_sha256
    )


def prepare(
    lifecycle_plan: LifecyclePlan,
    *,
    docker: DockerPort | None = None,
    builder: TransactionBuildPort,
) -> PreparedConvergence:
    """Acquire and verify candidates without changing any managed image tag."""
    resolved_docker = docker or docker_adapter()
    return _prepare_graph(lifecycle_plan, uuid4().hex, resolved_docker, builder)


def _prepare_upstream(
    lifecycle_plan: LifecyclePlan,
    transaction_id: str,
    resolved_docker: DockerPort,
    resolved_builder: TransactionBuildPort,
) -> list[PreparedImage]:
    prepared: list[PreparedImage] = []
    realized: dict[str, PreparedImage] = {}
    transient_parents: dict[str, str] = {}
    pulled: dict[str, str | None] = {}
    parents = {node.parent for node in lifecycle_plan.nodes}
    try:
        for node, step in zip(lifecycle_plan.nodes, lifecycle_plan.steps, strict=True):
            image = _prepare_node(
                node,
                step,
                transaction_id,
                realized,
                resolved_docker,
                resolved_builder,
                transient_parents,
                pulled,
                is_parent=node.reference in parents,
            )
            prepared.append(image)
            realized[node.reference] = image
    except BaseException:
        _release_transient_tags(
            [*transient_parents, *pulled], resolved_docker, {**pulled, **transient_parents}
        )
        raise
    return prepared


def _release_transient_tags(
    references: Sequence[str], docker: DockerPort, expected: dict[str, str | None]
) -> None:
    """Check every transient tag's identity before any mutation, then release *references*."""
    actual = {ref: docker.image_id(ref) for ref in references}
    if any(image not in {None, expected.get(ref)} for ref, image in actual.items()):
        raise ImageLifecycleError("transient reference changed before cleanup; preserved")
    for reference in references:
        if actual[reference] is not None:
            docker.remove_tag(reference)


def _prepare_graph(
    lifecycle_plan: LifecyclePlan,
    transaction_id: str,
    resolved_docker: DockerPort,
    resolved_builder: TransactionBuildPort,
) -> PreparedConvergence:
    prior_tags = tuple(
        TagSnapshot(node.reference, resolved_docker.image_id(node.reference))
        for node in lifecycle_plan.nodes
        if node.role not in {ImageRole.RUNTIME_BASE, ImageRole.EXTERNAL}
    )
    prepared = _prepare_upstream(lifecycle_plan, transaction_id, resolved_docker, resolved_builder)
    return PreparedConvergence(lifecycle_plan, tuple(prepared), prior_tags)


def _build_untagged(
    node: ImageNode, parent_reference: str | None, builder: TransactionBuildPort
) -> str:
    """Build *node* by ``--iidfile`` without persisting host ownership state."""
    with tempfile.TemporaryDirectory(prefix="booley-image-id-") as directory:
        return builder.prepare(
            node, parent_reference=parent_reference, iidfile=Path(directory) / "iid"
        )


def _prepare_node(
    node: ImageNode,
    step: PlanStep,
    transaction_id: str,
    realized: dict[str, PreparedImage],
    docker: DockerPort,
    builder: TransactionBuildPort,
    transient_parents: dict[str, str],
    pulled: dict[str, str | None],
    *,
    is_parent: bool,
) -> PreparedImage:
    # A reused image was judged current by planning, so verify it by the same inputs.
    root = builder.source_root if step.action is PlanAction.BUILD else _planning_source_root()
    parent = realized.get(node.parent or "")
    parent_reference = parent.source_reference if parent else node.parent
    parent_artifact = (
        parent.image_id if parent else docker.image_id(node.parent) if node.parent else None
    )
    if step.action is PlanAction.REUSE:
        source = step.source_reference or node.reference
        if node.role is ImageRole.EXTERNAL:
            identity = docker.image_id(source)
            if identity is None:
                raise ImageLifecycleError("selected external image disappeared before preparation")
            return PreparedImage(node.reference, source, identity, None)
        return _verify_prepared_image(node, source, parent_artifact, docker, source_root=root)
    built = _build_untagged(node, parent_reference, builder)
    if built != node.reference and not is_local_image_id(built):
        pulled[built] = docker.image_id(built)  # a registry tag the pull made; failure releases it
    staged = _verify_prepared_image(node, built, parent_artifact, docker, source_root=root)
    if not (is_parent and is_local_image_id(built)):
        return staged
    # BuildKit cannot read an untagged parent, so a later build gets one in-memory transient tag.
    # It stays until the run adopts or aborts: removing an image's last tag deletes the image.
    tag = _parent_tag(transaction_id, node)
    transient_parents[tag] = staged.image_id
    docker.tag(staged.image_id, tag)
    return replace(staged, source_reference=tag)


def _graph_signature(nodes: tuple[ImageNode, ...]) -> list[tuple[object, ...]]:
    return [(n.reference, n.role, n.parent, n.flavor, n.acquisition_policy) for n in nodes]


def validate(prepared: PreparedConvergence, *, docker: DockerPort | None = None) -> None:
    """Revalidate inputs and every staged or reused image before external downtime."""
    resolved_docker = docker or docker_adapter()
    root = prepared.plan.project_root
    if root is None:
        nodes = _host_graph(prepared.plan.acquisition_policy)
    else:
        nodes = _planned_nodes(
            root, _selected_reference(root), resolved_docker, prepared.plan.acquisition_policy
        )
    if len(nodes) != len(prepared.candidates) or _graph_signature(nodes) != _graph_signature(
        prepared.plan.nodes
    ):
        raise ImageLifecycleError("image graph changed while candidates were being prepared")
    realized: dict[str, PreparedImage] = {}
    for node, step, image in zip(nodes, prepared.plan.steps, prepared.candidates, strict=True):
        if step.source_image_id is not None:
            current_id = resolved_docker.image_id(image.source_reference)
            if step.source_image_id != image.image_id or current_id != step.source_image_id:
                raise ImageLifecycleError(
                    f"{image.source_reference} changed while candidates were being prepared: "
                    f"{step.source_image_id} -> {current_id}"
                )
        _revalidate_image(node, image, realized, resolved_docker)
        realized[node.reference] = image


def _revalidate_image(
    node: ImageNode, image: PreparedImage, realized: dict[str, PreparedImage], docker: DockerPort
) -> None:
    source = image.source_reference
    # A bare image ID cannot be retagged; its disappearance is reported by the verification below.
    if not is_local_image_id(source) and docker.image_id(source) != image.image_id:
        raise ImageLifecycleError(f"{source} now names another image; nothing was adopted")
    if node.role is ImageRole.EXTERNAL:
        return
    parent = realized.get(node.parent or "")
    parent_id = (
        parent.image_id if parent else docker.image_id(node.parent) if node.parent else None
    )
    _verify_prepared_image(
        node, image.image_id, parent_id, docker, source_root=_planning_source_root()
    )


def abort(prepared: PreparedConvergence, *, docker: DockerPort | None = None) -> None:
    """Discard transaction references without disturbing managed tags."""
    resolved_docker = docker or docker_adapter()
    expected: dict[str, str | None] = {
        image.source_reference: image.image_id
        for image in prepared.candidates
        if _is_transaction_tag(image.source_reference)
    }
    _release_transient_tags(list(expected), resolved_docker, expected)


def commit(prepared: PreparedConvergence, *, docker: DockerPort | None = None) -> LifecycleResult:
    """Revalidate, then adopt each staged or reused image onto its managed tag in graph order."""
    resolved_docker = docker or docker_adapter()
    try:
        validate(prepared, docker=resolved_docker)
    except ImageLifecycleError:
        abort(prepared, docker=resolved_docker)
        raise
    changed: list[str] = []
    try:
        for step, image in zip(prepared.plan.steps, prepared.candidates, strict=True):
            if step.action is PlanAction.REUSE and image.source_reference == image.reference:
                continue
            resolved_docker.tag(image.image_id, image.reference)
            if resolved_docker.image_id(image.reference) != image.image_id:
                raise ImageLifecycleError(f"managed tag {image.reference!r} changed during commit")
            changed.append(image.reference)
    except BaseException as exc:
        failures = _restore_prior_tags(
            [(snapshot.reference, snapshot.image_id) for snapshot in prepared.prior_tags],
            resolved_docker,
        )
        if failures:
            raise ImageLifecycleError(
                "tag adoption failed and prior tags could not be restored: " + "; ".join(failures)
            ) from exc
        abort(prepared, docker=resolved_docker)
        raise
    final = prepared.candidates[-1]
    abort(prepared, docker=resolved_docker)
    result = LifecycleResult(
        prepared.plan.selected_reference,
        final.image_id,
        Status.CHANGED if changed else Status.CURRENT,
        changed_images=tuple(changed),
        payload_fingerprint=prepared.plan.nodes[-1].wheel_source_fingerprint,
        wheel_source_fingerprint=prepared.plan.nodes[-1].wheel_source_fingerprint,
        wheel_sha256=final.wheel_sha256,
    )
    if prepared.plan.project_root is None:
        return _with_cleanup(
            result, _reconcile_release_tag_cleanup(BASE_IMAGE, Intent.ENSURE, resolved_docker)
        )
    return result


def _restore_prior_tags(priors: Sequence[tuple[str, str | None]], docker: DockerPort) -> list[str]:
    """Restore tags in reverse order and return one message per failed reference.

    Each pair is ``(reference, prior)`` where ``prior`` is the image ID the
    reference pointed at before the transaction, or ``None`` when it did
    not exist and must be untagged again.
    """
    failures = []
    for reference, prior in reversed(priors):
        try:
            if prior is None:
                if docker.image_id(reference) is not None:
                    docker.remove_tag(reference)
            else:
                docker.tag(prior, reference)
        except ImageLifecycleError as exc:
            failures.append(f"{reference}: {exc}")
    return failures


def _published_release_repository(reference: str) -> str:
    return f"{PUBLISHED_REGISTRY}/{reference}"


def _release_tag(reference: str, managed_reference: str) -> str | None:
    prefix = _published_release_repository(managed_reference) + ":"
    if not reference.startswith(prefix):
        return None
    tag = reference.removeprefix(prefix)
    return tag if _STABLE_RELEASE_TAG.fullmatch(tag) else None


def _release_cleanup_candidates(
    managed_reference: str, inventory: tuple[ImageReference, ...]
) -> tuple[ImageReference, ...]:
    """Return disposable official acquisition tags, including the current version."""
    candidates = (
        item for item in inventory if _release_tag(item.reference, managed_reference) is not None
    )
    return tuple(sorted(candidates, key=lambda item: item.reference))


def _reconcile_release_tag_cleanup(
    managed_reference: str, intent: Intent, docker: DockerPort
) -> ImageCleanup:
    inventory = docker.image_references()
    candidates = _release_cleanup_candidates(managed_reference, inventory)
    if not candidates:
        return ImageCleanup()
    references_by_id: dict[str, set[str]] = {}
    for item in inventory:
        references_by_id.setdefault(item.image_id, set()).add(item.reference)
    container_ids = docker.container_image_ids()
    pending: list[str] = []
    removed: list[str] = []
    retained: list[str] = []
    for candidate in candidates:
        aliases = references_by_id.get(candidate.image_id, set()) - {candidate.reference}
        if candidate.image_id in container_ids and not aliases:
            retained.append(candidate.reference)
            continue
        if intent is Intent.CHECK:
            pending.append(candidate.reference)
            continue
        if docker.image_id(candidate.reference) != candidate.image_id:
            raise ImageLifecycleError(
                f"refused to clean changed Docker image reference {candidate.reference}"
            )
        docker.remove_tag(candidate.reference)
        removed.append(candidate.reference)
    return ImageCleanup(tuple(pending), tuple(removed), tuple(retained))


def _with_cleanup(result: LifecycleResult, cleanup: ImageCleanup) -> LifecycleResult:
    status = Status.CHANGED if cleanup.removed else result.status
    combined = ImageCleanup(
        tuple(dict.fromkeys((*result.cleanup.pending, *cleanup.pending))),
        tuple(dict.fromkeys((*result.cleanup.removed, *cleanup.removed))),
        tuple(dict.fromkeys((*result.cleanup.retained_required, *cleanup.retained_required))),
    )
    return replace(result, status=status, cleanup=combined)


def _step_adopts_tag(step: PlanStep) -> bool:
    return bool(step.source_reference) and step.source_reference != step.reference


def _project_step_diagnostic(step: PlanStep) -> Diagnostic:
    if _step_adopts_tag(step):
        return Diagnostic(
            step.reason.code,
            f"{step.reference}: would adopt the compatible image {step.source_reference}",
        )
    return step.reason


def planned_result(lifecycle_plan: LifecyclePlan, docker: DockerPort) -> LifecycleResult:
    """Project an observed plan without builds, pulls, or file writes."""
    if lifecycle_plan.project_root is None:
        return _planned_host_result(lifecycle_plan, docker)
    stale = tuple(
        step
        for step in lifecycle_plan.steps
        if step.action is not PlanAction.REUSE or _step_adopts_tag(step)
    )
    external = lifecycle_plan.nodes[0].role is ImageRole.EXTERNAL
    metadata = docker.inspect(
        lifecycle_plan.steps[-1].source_reference or lifecycle_plan.selected_reference
    )
    return LifecycleResult(
        lifecycle_plan.selected_reference,
        metadata.image_id if metadata else None,
        Status.STALE if stale else Status.EXTERNAL if external else Status.CURRENT,
        diagnostics=tuple(_project_step_diagnostic(step) for step in stale),
        wheel_source_fingerprint=lifecycle_plan.nodes[-1].wheel_source_fingerprint,
        wheel_sha256=metadata.label(LABEL_WHEEL_SHA256) if metadata else None,
    )


def _planned_host_result(lifecycle_plan: LifecyclePlan, docker: DockerPort) -> LifecycleResult:
    """Name every reference a real host run builds or adopts, and the release tags it removes."""
    pending = tuple(
        Diagnostic(
            step.reason.code,
            f"{step.reference}: would adopt the compatible image {step.source_reference}"
            if _step_adopts_tag(step)
            else f"{step.reference}: {step.reason.message}; would pull verified release"
            if step.action is PlanAction.PULL
            else f"{step.reference}: {step.reason.message}; would build locally",
        )
        for step in lifecycle_plan.steps
        if step.action is not PlanAction.REUSE or _step_adopts_tag(step)
    )
    metadata = docker.inspect(lifecycle_plan.steps[-1].source_reference or BASE_IMAGE)
    result = LifecycleResult(
        BASE_IMAGE,
        metadata.image_id if metadata else None,
        Status.STALE if pending else Status.CURRENT,
        diagnostics=pending,
        payload_fingerprint=lifecycle_plan.nodes[-1].wheel_source_fingerprint,
    )
    return _with_cleanup(result, _reconcile_release_tag_cleanup(BASE_IMAGE, Intent.CHECK, docker))


class _DockerCli:
    def image_id(self, image: str) -> str | None:
        try:
            return host_docker.image_id(image)
        except host_docker.ImageInspectError as exc:
            raise ImageLifecycleError(str(exc)) from exc

    def inspect(self, image: str) -> ImageMetadata | None:
        try:
            return image_inspection.inspect_image_metadata(image)
        except host_docker.ImageInspectError as exc:
            raise ImageLifecycleError(str(exc)) from exc

    def repo_digests(self, image: str) -> tuple[str, ...]:
        """Return normalized registry identities attached to a local image."""
        try:
            values = docker_cli.inspect_value(
                _docker,
                "image",
                image,
                timeout=15,
                template="{{json .RepoDigests}}",
                require=_repo_digest_values,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ImageLifecycleError(f"could not inspect Docker RepoDigests: {exc}") from exc
        except docker_cli.InspectError as exc:
            if exc.result is None:
                raise ImageLifecycleError(
                    f"Docker returned invalid RepoDigests for {image!r}: {exc.__cause__}"
                ) from exc
            detail = _failure_detail(exc.result)
            if "no such image" in detail.lower():
                return ()
            raise ImageLifecycleError(
                f"could not inspect Docker RepoDigests on {image!r}: {detail}"
            ) from exc
        normalized = tuple(normalize_registry_digest(value) for value in values)
        if any(value is None for value in normalized):
            raise ImageLifecycleError(f"Docker returned malformed RepoDigests for {image!r}")
        return tuple(value for value in normalized if value is not None)

    def image_references(self) -> tuple[ImageReference, ...]:
        try:
            result = run_captured_bounded(
                ["docker", "image", "ls", "--no-trunc", "--format", "{{json .}}"], timeout=30
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ImageLifecycleError(
                f"could not inventory Docker image references: {exc}"
            ) from exc
        if result.returncode:
            raise ImageLifecycleError(
                f"could not inventory Docker image references: {_failure_detail(result)}"
            )
        return _parse_image_references(result.stdout)

    def container_image_ids(self) -> frozenset[str]:
        try:
            result = run_captured_bounded(
                ["docker", "container", "ls", "--all", "--quiet", "--no-trunc"], timeout=30
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ImageLifecycleError(f"could not inventory Docker containers: {exc}") from exc
        if result.returncode:
            raise ImageLifecycleError(
                f"could not inventory Docker containers: {_failure_detail(result)}"
            )
        return _inspect_container_image_ids(result.stdout.splitlines())

    def tag(self, source: str, target: str) -> None:
        try:
            result = subprocess.run(
                ["docker", "tag", source, target], capture_output=True, text=True, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ImageLifecycleError(f"could not retain image {source}: {exc}") from exc
        if result.returncode != 0:
            raise ImageLifecycleError(
                f"could not retain image {source}: {_failure_detail(result)}"
            )

    def remove_tag(self, image: str) -> None:
        try:
            result = subprocess.run(
                ["docker", "image", "rm", "--no-prune", image],
                capture_output=True,
                text=True,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ImageLifecycleError(f"could not remove retained tag {image}: {exc}") from exc
        if result.returncode != 0:
            raise ImageLifecycleError(
                f"could not remove retained tag {image}: {_failure_detail(result)}"
            )


def _docker(args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return run_captured_bounded(["docker", *args], timeout=timeout)


def _failure_detail(result: subprocess.CompletedProcess[str]) -> str:
    return docker_cli.failure_detail(result, f"Docker exited {result.returncode}")


def _repo_digest_values(value: object, *, field: str) -> list[str]:
    if value is None:  # Docker prints null for an image with no registry identity
        return []
    if not is_str_list(value):
        raise BoundaryError(f"{field} must be a list of strings, got {value!r}")
    return value


def _local_image_id(value: object, *, field: str) -> str:
    image_id = require_str_value(value, field=field)
    if not is_local_image_id(image_id):
        raise BoundaryError(f"{field} must be a local image ID, got {image_id!r}")
    return image_id


def _parse_image_references(output: str) -> tuple[ImageReference, ...]:
    """Parse `docker image ls` JSON rows into inspectable `repository:tag` references.

    Every row is validated first; untagged and dangling rows (a `<none>`
    repository or tag) are then omitted because no consumer can inspect them.
    Conflicting IDs for one tagged reference still raise.
    """
    references: dict[str, str] = {}
    for row_number, line in enumerate(output.splitlines(), start=1):
        try:
            document = require_dict(json.loads(line), field="Docker image inventory row")
            repository = require_str(document, "Repository")
            tag = require_str(document, "Tag")
            image_id = require_str(document, "ID")
        except (BoundaryError, json.JSONDecodeError) as exc:
            raise ImageLifecycleError(
                f"Docker returned malformed image inventory row {row_number}: {exc}"
            ) from exc
        if not is_local_image_id(image_id):
            raise ImageLifecycleError(
                f"Docker returned malformed image inventory row {row_number}: invalid image ID"
            )
        if _DOCKER_MISSING_NAME in (repository, tag):
            continue
        reference = f"{repository}:{tag}"
        previous = references.setdefault(reference, image_id)
        if previous != image_id:
            raise ImageLifecycleError(f"Docker returned conflicting IDs for {reference}")
    return tuple(ImageReference(reference, image_id) for reference, image_id in references.items())


def _inspect_container_image_ids(container_ids: list[str]) -> frozenset[str]:
    image_ids = set()
    for container_id in container_ids:
        try:
            image_id = docker_cli.inspect_value(
                _docker,
                "container",
                container_id,
                timeout=15,
                template="{{json .Image}}",
                require=_local_image_id,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ImageLifecycleError(
                f"could not inspect Docker container {container_id}: {exc}"
            ) from exc
        except docker_cli.InspectError as exc:
            detail = exc.__cause__ if exc.result is None else _failure_detail(exc.result)
            raise ImageLifecycleError(
                f"could not inspect Docker container {container_id}: {detail}"
            ) from exc
        image_ids.add(image_id)
    return frozenset(image_ids)


def docker_adapter() -> DockerPort:
    return _DockerCli()


def descends_from(parent: ImageMetadata | None, child: ImageMetadata | None) -> bool:
    """Whether the child's filesystem layers extend the parent's non-empty layers."""
    if parent is None or child is None:
        return False
    return bool(parent.layers) and child.layers[: len(parent.layers)] == parent.layers
