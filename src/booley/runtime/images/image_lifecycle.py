"""Authoritative provenance and ancestry reconciliation for Sandbox Images."""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Protocol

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
    LABEL_IMAGE_INPUT_HASH,
    LABEL_IMAGE_SCHEMA,
    ImageContractError,
    ImageContractMetadata,
    ImageLayer,
    LayerInputs,
    OwnershipKind,
    ParentIdKind,
    SandboxFlavor,
    build_contract_labels,
    classify_configured_image,
    collect_context_digests,
    compute_input_hash,
    decode_image_contract,
    packaged_layer_inputs,
    repo_layer_inputs,
    validate_layer_inputs,
)
from booley.runtime.images.image_identity import ImageMetadata
from booley.runtime.images.image_provenance import (
    ENV_SANDBOX_FLAVOR,
    LABEL_RUNTIME_BASE_CONTRACT,
    LABEL_STANDARD_SUBSTRATE_CONTRACT,
    LABEL_WHEEL_SHA256,
    LABEL_WHEEL_SOURCE_FINGERPRINT,
    is_local_image_id,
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
    expected_inputs: LayerInputs | None = None


@dataclass(frozen=True, slots=True)
class LifecyclePlan:
    """Pure, ordered convergence decision for one selected Sandbox Image."""

    nodes: tuple[ImageNode, ...]
    steps: tuple[PlanStep, ...]
    selected_reference: str
    project_root: Path | None  # None marks the host plan
    acquisition_policy: ArtifactPolicy = ArtifactPolicy.LOCAL_ONLY
    source_root: Path | None = None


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

    def image_references(self) -> tuple[ImageReference, ...]: ...

    def container_image_ids(self) -> frozenset[str]: ...

    def tag(self, source: str, target: str) -> None: ...

    def remove_tag(self, image: str) -> None: ...


class BuildPort(Protocol):
    """Role-aware builder: ``build`` builds and tags ``node.reference`` directly.

    A release pull returns the pulled registry tag so lifecycle can verify it before
    tagging ``node.reference``.
    """

    source_root: Path | None

    def build(
        self,
        node: ImageNode,
        *,
        parent_reference: str | None,
        parent_id: str | None,
        contract_labels: tuple[tuple[str, str], ...],
    ) -> str: ...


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
    reason, _meta, _inputs, _hash = _inspect_planned_node(
        node, docker, parent_invalid=parent_invalid, source_root=_planning_source_root()
    )
    return reason


def _inspect_planned_node(
    node: ImageNode,
    docker: DockerPort,
    *,
    parent_invalid: bool,
    source_root: Path | None,
    cached_inputs: LayerInputs | None = None,
    cached_hash: str | None = None,
) -> tuple[Diagnostic | None, ImageMetadata | None, LayerInputs | None, str | None]:
    metadata = docker.inspect(node.reference)
    if metadata is None:
        return (
            Diagnostic("missing", "managed artifact is missing"),
            None,
            cached_inputs,
            cached_hash,
        )
    if parent_invalid:
        return (
            Diagnostic("parent-changed", "a selected ancestor must be replaced"),
            metadata,
            cached_inputs,
            cached_hash,
        )
    parent = docker.inspect(node.parent) if node.parent is not None else None
    reason, inputs, input_hash = _contract_reason_with_inputs(
        node,
        metadata,
        parent,
        source_root=source_root,
        cached_inputs=cached_inputs,
        cached_hash=cached_hash,
    )
    return reason, metadata, inputs, input_hash


def _planning_source_root() -> Path | None:
    import booley

    return booley.version_attribution.source_root


def _contract_reason_with_inputs(
    node: ImageNode,
    metadata: ImageMetadata,
    parent: ImageMetadata | None,
    *,
    source_root: Path | None,
    cached_inputs: LayerInputs | None = None,
    cached_hash: str | None = None,
) -> tuple[Diagnostic | None, LayerInputs | None, str | None]:
    """Decide currency from schema ``"1"``, the input hash, the parent ID, and retained metadata."""
    if metadata.label(LABEL_IMAGE_SCHEMA) != IMAGE_SCHEMA:
        return (
            Diagnostic(
                "legacy-migration",
                "image predates the schema-1 Sandbox Image contract (older provenance labels); "
                "it will be rebuilt",
            ),
            cached_inputs,
            cached_hash,
        )
    assert node.role is not None
    try:
        decoded = decode_image_contract(metadata, layer=ImageLayer(node.role.value))
    except ImageContractError as exc:
        return (
            Diagnostic("inputs-changed", f"invalid schema-1 contract: {exc}"),
            cached_inputs,
            cached_hash,
        )
    early = _parent_id_reason(node, decoded, parent) or _flavor_reason(node, metadata, decoded)
    if early is not None:
        return early, cached_inputs, cached_hash
    hash_reason, inputs, input_hash = _input_hash_reason(
        node, decoded, parent, source_root, cached_inputs=cached_inputs, cached_hash=cached_hash
    )
    reason = hash_reason or _retained_reason(node, decoded) or _descent_reason(parent, metadata)
    return reason, inputs, input_hash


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
    *,
    cached_inputs: LayerInputs | None = None,
    cached_hash: str | None = None,
) -> tuple[Diagnostic | None, LayerInputs | None, str | None]:
    if cached_hash is not None:
        reason = (
            Diagnostic("inputs-changed", "layer build inputs changed")
            if decoded.input_hash != cached_hash
            else None
        )
        return reason, cached_inputs, cached_hash
    expected = (
        cached_inputs
        if cached_inputs is not None
        else expected_layer_inputs(
            node, parent.image_id if parent is not None else None, source_root=source_root
        )
    )
    if expected is None:
        return None, None, None
    expected_hash = compute_input_hash(expected)
    if decoded.input_hash != expected_hash:
        return Diagnostic("inputs-changed", "layer build inputs changed"), expected, expected_hash
    return None, expected, expected_hash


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
            validate_layer_inputs(inputs)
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
    source_root = _planning_source_root()
    nodes = _planned_nodes(root, selected, resolved_docker, artifact_policy)
    steps = _plan_steps(nodes, resolved_docker, intent, source_root=source_root)
    return LifecyclePlan(nodes, steps, selected, root, artifact_policy, source_root=source_root)


def _plan_host(docker: DockerPort, intent: Intent, policy: ArtifactPolicy) -> LifecyclePlan:
    nodes = _host_graph(policy)
    source_root = _planning_source_root()
    steps = _plan_steps(nodes, docker, intent, owns_runtime_base=True, source_root=source_root)
    return LifecyclePlan(nodes, steps, BASE_IMAGE, None, policy, source_root=source_root)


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


def _host_reference_for_node(node: ImageNode, parent_role: ImageRole | None) -> str | None:
    """Return the single fixed host-owned tag a Project node may reuse, or ``None``."""
    candidate: str | None = None
    if node.role is ImageRole.STANDARD_SUBSTRATE:
        candidate = STANDARD_SUBSTRATE_IMAGE
    elif node.role is ImageRole.RISCV_SUBSTRATE:
        candidate = RISCV_SUBSTRATE_IMAGE
    elif node.role is ImageRole.WHEEL_OVERLAY:
        if node.acquisition_policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY:
            candidate = node.published_reference
        elif parent_role is not ImageRole.PROJECT_SUBSTRATE:
            candidate = (
                "booley-sandbox-riscv" if node.flavor is SandboxFlavor.RISCV else BASE_IMAGE
            )
    return candidate if candidate and candidate != node.reference else None


def _plan_single_node(
    node: ImageNode,
    parent_role: ImageRole | None,
    docker: DockerPort,
    intent: Intent,
    *,
    invalid: bool,
    owns_runtime_base: bool,
    sources: dict[str, str],
    source_root: Path | None,
) -> tuple[PlanStep, bool]:
    assert node.role is not None
    if node.role is ImageRole.EXTERNAL:
        return _external_step(node, docker), invalid
    if intent is Intent.REFRESH and (node.role is not ImageRole.RUNTIME_BASE or owns_runtime_base):
        reason = Diagnostic("refresh", "explicit refresh requested")
        return PlanStep(node.reference, node.role, _plan_action(node), reason), True
    parent_ref = sources.get(node.parent, node.parent) if node.parent is not None else None
    observed = replace(node, parent=parent_ref)
    reason, metadata, inputs, input_hash = _inspect_planned_node(
        observed, docker, parent_invalid=invalid, source_root=source_root
    )
    if node.role is ImageRole.RUNTIME_BASE and not owns_runtime_base and reason is not None:
        raise ImageLifecycleError(
            f"Host runtime base {node.reference!r} is missing or stale ({reason.message}); "
            "run `booley bootstrap --update` on the host before retrying Project initialization"
        )
    if reason is not None and not invalid and intent is not Intent.REFRESH:
        host_ref = _host_reference_for_node(node, parent_role)
        if host_ref is not None:
            host_reason, host_meta, inputs, input_hash = _inspect_planned_node(
                replace(observed, reference=host_ref),
                docker,
                parent_invalid=False,
                source_root=source_root,
                cached_inputs=inputs,
                cached_hash=input_hash,
            )
            if host_reason is None and host_meta is not None:
                sources[node.reference] = host_ref
                return _reuse_step(node, host_meta.image_id, host_ref), False
    if reason is None and metadata is not None:
        return _reuse_step(node, metadata.image_id), False
    assert reason is not None
    return PlanStep(
        node.reference, node.role, _plan_action(node), reason, expected_inputs=inputs
    ), True


def _plan_steps(
    nodes: tuple[ImageNode, ...],
    docker: DockerPort,
    intent: Intent,
    *,
    owns_runtime_base: bool = False,
    source_root: Path | None = None,
) -> tuple[PlanStep, ...]:
    invalid = False
    steps: list[PlanStep] = []
    sources: dict[str, str] = {}
    roles_by_ref = {node.reference: node.role for node in nodes}
    for node in nodes:
        parent_role = roles_by_ref.get(node.parent) if node.parent is not None else None
        step, invalid = _plan_single_node(
            node,
            parent_role,
            docker,
            intent,
            invalid=invalid,
            owns_runtime_base=owns_runtime_base,
            sources=sources,
            source_root=source_root,
        )
        steps.append(step)
    return tuple(steps)


def _reuse_step(node: ImageNode, image_id: str, source: str | None = None) -> PlanStep:
    assert node.role is not None
    return PlanStep(
        node.reference,
        node.role,
        PlanAction.REUSE,
        Diagnostic("current", "verified compatible immutable artifact"),
        source,
        source_image_id=image_id,
    )


def _expected_build_contract(
    node: ImageNode,
    step: PlanStep,
    parent_id: str | None,
    *,
    source_root: Path | None,
    plan_source_root: Path | None,
) -> tuple[str | None, tuple[tuple[str, str], ...]]:
    if step.action is PlanAction.PULL:
        return None, ()
    if node.parent is not None and parent_id is None:
        raise ImageLifecycleError(
            f"could not resolve prepared parent {node.parent!r} for {node.reference}"
        )
    if step.expected_inputs is not None and source_root == plan_source_root:
        inputs: LayerInputs | None = (
            step.expected_inputs
            if step.expected_inputs.parent_id == parent_id
            else replace(step.expected_inputs, parent_id=parent_id)
        )
    else:
        inputs = expected_layer_inputs(node, parent_id, source_root=source_root)
    if inputs is None:
        return None, ()
    labels = build_contract_labels(inputs)
    return labels[LABEL_IMAGE_INPUT_HASH], tuple(labels.items())


def _verify_built_image(
    node: ImageNode,
    reference: str,
    parent: ImageMetadata | None,
    docker: DockerPort,
    *,
    expected_input_hash: str | None,
    source_root: Path | None,
) -> ImageMetadata:
    metadata = docker.inspect(reference)
    if metadata is None:
        raise ImageLifecycleError(
            f"{node.reference}: build produced no image ({reference} is missing)"
        )
    wheel_sha256 = metadata.label(LABEL_WHEEL_SHA256)
    if node.role in {ImageRole.WHEEL_OVERLAY, ImageRole.PROJECT_OVERLAY} and not wheel_sha256:
        raise ImageLifecycleError(f"built wheel overlay {reference!r} has no wheel SHA-256")
    reason, _inputs, _hash = _contract_reason_with_inputs(
        node, metadata, parent, source_root=source_root, cached_hash=expected_input_hash
    )
    if reason is not None:
        wrong = reason.message == _release_flavor_mismatch(node, metadata)
        kind = "is the wrong image" if wrong else "has invalid provenance"
        raise ImageLifecycleError(
            f"{node.reference}: built image {reference} {kind}: {reason.message}"
        )
    return metadata


def _execute_reuse_step(
    node: ImageNode, step: PlanStep, docker: DockerPort
) -> tuple[ImageMetadata, bool]:
    source = step.source_reference or node.reference
    metadata = docker.inspect(source)
    if metadata is None:
        if node.role is ImageRole.EXTERNAL:
            raise ImageLifecycleError("selected external image disappeared before execution")
        raise ImageLifecycleError(f"{node.reference}: reused image {source} disappeared")
    if step.source_image_id is not None and metadata.image_id != step.source_image_id:
        raise ImageLifecycleError(
            f"{source} changed after planning: {step.source_image_id} -> {metadata.image_id}"
        )
    if step.source_reference is not None and step.source_reference != node.reference:
        docker.tag(metadata.image_id, node.reference)
        return metadata, True
    return metadata, False


def _execute_step(
    node: ImageNode,
    step: PlanStep,
    realized: dict[str, ImageMetadata],
    docker: DockerPort,
    builder: BuildPort,
    *,
    plan_source_root: Path | None,
) -> tuple[ImageMetadata, bool]:
    if step.action is PlanAction.REUSE:
        return _execute_reuse_step(node, step, docker)
    parent_meta = realized.get(node.parent) if node.parent is not None else None
    if parent_meta is None and node.parent is not None:
        parent_meta = docker.inspect(node.parent)
    parent_id = parent_meta.image_id if parent_meta is not None else None
    expected_hash, contract_labels = _expected_build_contract(
        node, step, parent_id, source_root=builder.source_root, plan_source_root=plan_source_root
    )
    built_ref = builder.build(
        node, parent_reference=node.parent, parent_id=parent_id, contract_labels=contract_labels
    )
    try:
        metadata = _verify_built_image(
            node,
            built_ref,
            parent_meta,
            docker,
            expected_input_hash=expected_hash,
            source_root=builder.source_root,
        )
    except BaseException:
        if built_ref != node.reference and docker.image_id(built_ref) is not None:
            docker.remove_tag(built_ref)
        raise
    if built_ref != node.reference:
        docker.tag(metadata.image_id, node.reference)
    return metadata, True


def execute(
    lifecycle_plan: LifecyclePlan, *, docker: DockerPort | None = None, builder: BuildPort
) -> LifecycleResult:
    """Execute *lifecycle_plan* in dependency order using direct build-then-tag."""
    resolved_docker = docker or docker_adapter()
    realized: dict[str, ImageMetadata] = {}
    changed: list[str] = []
    for node, step in zip(lifecycle_plan.nodes, lifecycle_plan.steps, strict=True):
        metadata, did_change = _execute_step(
            node,
            step,
            realized,
            resolved_docker,
            builder,
            plan_source_root=lifecycle_plan.source_root,
        )
        realized[node.reference] = metadata
        if did_change:
            changed.append(node.reference)
    final = realized[lifecycle_plan.selected_reference]
    result = LifecycleResult(
        lifecycle_plan.selected_reference,
        final.image_id,
        Status.CHANGED if changed else Status.CURRENT,
        changed_images=tuple(changed),
        payload_fingerprint=lifecycle_plan.nodes[-1].wheel_source_fingerprint,
        wheel_source_fingerprint=lifecycle_plan.nodes[-1].wheel_source_fingerprint,
        wheel_sha256=final.label(LABEL_WHEEL_SHA256),
    )
    if lifecycle_plan.project_root is None:
        return _with_cleanup(
            result, _reconcile_release_tag_cleanup(BASE_IMAGE, Intent.ENSURE, resolved_docker)
        )
    return result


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


def _step_reuses_host_tag(step: PlanStep) -> bool:
    return bool(step.source_reference) and step.source_reference != step.reference


def _project_step_diagnostic(step: PlanStep) -> Diagnostic:
    if _step_reuses_host_tag(step):
        return Diagnostic(
            step.reason.code, f"{step.reference}: would reuse host image {step.source_reference}"
        )
    return step.reason


def planned_result(lifecycle_plan: LifecyclePlan, docker: DockerPort) -> LifecycleResult:
    """Project an observed plan without builds, pulls, or file writes."""
    if lifecycle_plan.project_root is None:
        return _planned_host_result(lifecycle_plan, docker)
    stale = tuple(
        step
        for step in lifecycle_plan.steps
        if step.action is not PlanAction.REUSE or _step_reuses_host_tag(step)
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
    """Name every reference a real host run builds or reuses, and the release tags it removes."""
    pending = tuple(
        Diagnostic(
            step.reason.code,
            f"{step.reference}: would reuse host image {step.source_reference}"
            if _step_reuses_host_tag(step)
            else f"{step.reference}: {step.reason.message}; would pull verified release"
            if step.action is PlanAction.PULL
            else f"{step.reference}: {step.reason.message}; would build locally",
        )
        for step in lifecycle_plan.steps
        if step.action is not PlanAction.REUSE or _step_reuses_host_tag(step)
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
