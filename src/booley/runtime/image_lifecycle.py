"""Authoritative provenance and ancestry reconciliation for Sandbox Images."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tomllib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from booley.core import docker_cli
from booley.core.boundary import (
    BoundaryError,
    is_str_list,
    require_dict,
    require_opt_str,
    require_str,
    require_str_value,
)
from booley.core.differences import format_differences
from booley.core.private_store import PrivateStore
from booley.core.user_paths import config_dir
from booley.runtime import host_docker, project_image
from booley.runtime.booley_dir import resolve_checkout_booley_dir
from booley.runtime.build_stamp import (
    embedded_wheel_source_fingerprint,
    resolve_wheel_source_fingerprint,
)
from booley.runtime.filesystem_utils import unlink_file
from booley.runtime.image_build_contracts import (
    ImageBuildContractMetadataError,
    ImageBuildContracts,
    expected_image_build_contracts,
)
from booley.runtime.image_identity import ImageMetadata, logical_selection_fingerprint_for_chain
from booley.runtime.image_provenance import (
    ENV_SANDBOX_FLAVOR,
    LABEL_ARTIFACT_ROLE,
    LABEL_BUILD_ORIGIN,
    LABEL_EFFECTIVE_INPUTS,
    LABEL_LOGICAL_SELECTION_FINGERPRINT,
    LABEL_PARENT_ARTIFACT,
    LABEL_PARENT_ARTIFACT_KIND,
    LABEL_PAYLOAD_FINGERPRINT,
    LABEL_RECIPE_FINGERPRINT,
    LABEL_RUNTIME_BASE_CONTRACT,
    LABEL_SCHEMA,
    LABEL_STANDARD_SUBSTRATE_CONTRACT,
    LABEL_VERSION,
    LABEL_WHEEL_SHA256,
    LABEL_WHEEL_SOURCE_FINGERPRINT,
    PARENT_ARTIFACT_LOCAL_IMAGE_ID,
    PARENT_ARTIFACT_REGISTRY_DIGEST,
    PROVENANCE_SCHEMA,
    is_local_image_id,
    normalize_registry_digest,
    resolve_build_context_fingerprint,
    resolve_recipe_fingerprint,
)
from booley.runtime.paths import docker_data_dir
from booley.runtime.platform_paths import run_captured_bounded

BASE_IMAGE = "booley-sandbox"
HOST_IDENTITY = "host"  # ownership record identity of the host plan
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


class ArtifactSource(StrEnum):
    """Authorized source for one managed Sandbox Image mutation."""

    LOCAL_BUILD = "local-build"
    VERIFIED_RELEASE_PULL = "verified-release-pull"


class ArtifactPolicy(StrEnum):
    """Ordered acquisition policy for Booley-shipped Sandbox Images."""

    LOCAL_ONLY = "local-only"
    VERIFIED_RELEASE_ONLY = "verified-release-only"
    VERIFIED_RELEASE_THEN_LOCAL = "verified-release-then-local"

    @property
    def sources(self) -> tuple[ArtifactSource, ...]:
        return {
            ArtifactPolicy.LOCAL_ONLY: (ArtifactSource.LOCAL_BUILD,),
            ArtifactPolicy.VERIFIED_RELEASE_ONLY: (ArtifactSource.VERIFIED_RELEASE_PULL,),
            ArtifactPolicy.VERIFIED_RELEASE_THEN_LOCAL: (
                ArtifactSource.VERIFIED_RELEASE_PULL,
                ArtifactSource.LOCAL_BUILD,
            ),
        }[self]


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
    PROJECT_DATA_LAYOUT = "project-data-layout"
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

    Host Bootstrap owns it. It plans local builds only; the official-release host path
    stays on ``reconcile``.
    """


@dataclass(frozen=True)
class PayloadProvenance:
    """Booley payload identity embedded in a Sandbox Image."""

    schema: str
    version: str
    fingerprint: str | None


@dataclass(frozen=True)
class BuildProvenance:
    """Recipe and direct-parent inputs that produced a Sandbox Image."""

    recipe_fingerprint: str
    parent_artifact: str | None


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
    # Prior IDs of the Project's own tags that this adoption moved, now owned for cleanup.
    superseded: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PlanStep:
    """One deterministic lifecycle decision and its stable reason code."""

    reference: str
    role: ImageRole
    action: PlanAction
    reason: Diagnostic
    source_reference: str | None = None


@dataclass(frozen=True, slots=True)
class InputSnapshot:
    """Compatibility inputs revalidated before prepared tags are adopted."""

    identities: tuple[tuple[str, str, str, str | None], ...]


def _input_snapshot_mapping(snapshot: InputSnapshot) -> dict[str, object]:
    values: dict[str, object] = {}
    for reference, effective_inputs, recipe_fingerprint, parent_key in snapshot.identities:
        values[f"{reference}.effective_inputs"] = effective_inputs
        values[f"{reference}.recipe_fingerprint"] = recipe_fingerprint
        values[f"{reference}.parent_compatibility_key"] = parent_key
    return values


@dataclass(frozen=True, slots=True)
class LifecyclePlan:
    """Pure, ordered convergence decision for one selected Sandbox Image."""

    nodes: tuple[ImageNode, ...]
    steps: tuple[PlanStep, ...]
    selected_reference: str
    input_snapshot: InputSnapshot
    project_root: Path | None  # None marks the host plan
    acquisition_policy: ArtifactPolicy = ArtifactPolicy.LOCAL_ONLY
    layout_topology: project_image.LayoutTopology | None = None


@dataclass(frozen=True, slots=True)
class PreparedImage:
    """Verified transaction-scoped artifact and its realized ancestry."""

    reference: str
    candidate_reference: str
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
    """Built and verified candidates which have not changed managed tags."""

    plan: LifecyclePlan
    candidates: tuple[PreparedImage, ...]
    prior_tags: tuple[TagSnapshot, ...]


@dataclass(frozen=True)
class ImageNode:
    reference: str
    recipe: Path
    payload: PayloadProvenance
    build: BuildProvenance
    parent: str | None = None
    role: ImageRole | None = None
    effective_inputs: str | None = None
    parent_compatibility_key: str | None = None
    wheel_source_fingerprint: str | None = None
    runtime_base_contract: str | None = None
    standard_substrate_contract: str | None = None
    logical_selection_fingerprint: str | None = None
    acquisition_policy: ArtifactPolicy = ArtifactPolicy.LOCAL_ONLY
    published_reference: str | None = None
    manual_parent: str | None = None
    generated_files: tuple[tuple[str, str], ...] = ()

    @property
    def expected_labels(self) -> tuple[tuple[str, str], ...]:
        labels = [
            (LABEL_SCHEMA, self.payload.schema),
            (LABEL_VERSION, self.payload.version),
            (LABEL_RECIPE_FINGERPRINT, self.build.recipe_fingerprint),
        ]
        if self.payload.fingerprint:
            labels.append((LABEL_PAYLOAD_FINGERPRINT, self.payload.fingerprint))
        if self.role is not None:
            labels.append((LABEL_ARTIFACT_ROLE, self.role.value))
        if self.role is ImageRole.PROJECT_DATA_LAYOUT:
            labels.append((project_image.LABEL_LAYOUT_REFERENCE, self.reference))
        if self.effective_inputs is not None:
            labels.append((LABEL_EFFECTIVE_INPUTS, self.effective_inputs))
        if self.wheel_source_fingerprint is not None:
            labels.append((LABEL_WHEEL_SOURCE_FINGERPRINT, self.wheel_source_fingerprint))
        if self.runtime_base_contract is not None:
            labels.append((LABEL_RUNTIME_BASE_CONTRACT, self.runtime_base_contract))
        if self.standard_substrate_contract is not None:
            labels.append((LABEL_STANDARD_SUBSTRATE_CONTRACT, self.standard_substrate_contract))
        if self.logical_selection_fingerprint is not None:
            labels.append(
                (LABEL_LOGICAL_SELECTION_FINGERPRINT, self.logical_selection_fingerprint)
            )
        if self.build.parent_artifact:
            labels.append((LABEL_PARENT_ARTIFACT, self.build.parent_artifact))
        elif self.parent is not None:
            labels.append((LABEL_PARENT_ARTIFACT, ""))
        return tuple(labels)


class DockerPort(Protocol):
    def image_id(self, image: str) -> str | None: ...

    def inspect(self, image: str) -> ImageMetadata | None: ...

    def repo_digests(self, image: str) -> tuple[str, ...]: ...

    def image_ids(self) -> frozenset[str]: ...

    def image_references(self) -> tuple[ImageReference, ...]: ...

    def container_image_ids(self) -> frozenset[str]: ...

    def tag(self, source: str, target: str) -> None: ...

    def remove_tag(self, image: str) -> None: ...


class BuildPort(Protocol):
    """Acquire a node and optionally return a staged reference for validation."""

    def build(self, node: ImageNode, *, force: bool, source: ArtifactSource) -> str | None: ...


class TransactionBuildPort(Protocol):
    """Role-aware builder which never writes a managed image tag directly."""

    def prepare(
        self, node: ImageNode, *, candidate_reference: str, parent_reference: str | None
    ) -> str: ...


def _candidate_reference_is_transactional(reference: str) -> bool:
    local_reference = reference.removeprefix("127.0.0.1:1/")
    return local_reference.startswith("booley-lifecycle-") and local_reference.endswith(
        ":candidate"
    )


def _discard_orphaned_candidates(docker: DockerPort, project: Path | str) -> None:
    """Release only transaction refs explicitly recorded for this Project."""
    refs = OwnedImages(project).refs
    orphans = [ref for ref in refs if _candidate_reference_is_transactional(ref)]
    _discard_candidate_references(orphans, docker, refs)
    cleanup_owned_images(project, docker=docker)


def _owned_store() -> PrivateStore:
    anchor = config_dir()
    root = anchor / "eda" / "refresh-image-ownership"  # unreleased per-transaction files stay put
    return PrivateStore(root, anchor, "refresh image ownership", ImageLifecycleError)


def _record_name(identity: str) -> str:
    return hashlib.sha256(identity.encode()).hexdigest() + ".json"


class OwnedImages:
    """One Project's refresh-built image IDs and candidate refs; a str root is not resolved."""

    def __init__(self, project: Path | str = "", *, name: str = "") -> None:
        identity = project if isinstance(project, str) else str(project.resolve())
        self.name = name or _record_name(identity)
        self.store, self.ids, self.refs = _owned_store(), [], {}
        try:
            self.store.validate_existing_directory()
            raw = require_dict(self.store.read_json(self.name), field="image ownership")
        except FileNotFoundError:
            return
        except (BoundaryError, OSError, ValueError) as exc:
            raise ImageLifecycleError(f"cannot read refresh image ownership: {exc}") from exc
        if set(raw) != {"version", "owned_ids", "candidate_refs"} or raw["version"] != 1:
            raise ImageLifecycleError("refresh image ownership has unexpected fields or version")
        self._merge(raw["owned_ids"], raw["candidate_refs"])

    def _merge(self, ids: object, refs: object) -> None:
        if not isinstance(ids, list | tuple) or not isinstance(refs, dict):
            raise ImageLifecycleError("refresh image ownership has an invalid shape")
        if not all(isinstance(i, str) and is_local_image_id(i) for i in (*ids, *refs.values())):
            raise ImageLifecycleError("image ownership requires exact immutable IDs")
        self.refs.update(refs)
        self.ids = list(dict.fromkeys([*self.ids, *ids]))

    def record(self, refs: dict[str, str], ids: tuple[str, ...] = ()) -> None:
        """Persist exact acquisition proof before releasing any candidate reference."""
        self._merge(ids, refs)
        if not self.ids and not self.refs:
            unlink_file(self.store.root / self.name, missing_ok=True)
            return
        self.store.ensure_directory()
        record = {"version": 1, "owned_ids": self.ids, "candidate_refs": self.refs}
        self.store.atomic_write_text(self.name, json.dumps(record) + "\n")

    def acquire(self, docker: DockerPort, before: frozenset[str], refs: list[str]) -> None:
        """Own the IDs this transaction's refs gained since *before*; reused bytes stay refs."""
        staged = filter(_candidate_reference_is_transactional, refs)
        found = {ref: image for ref in staged if (image := docker.image_id(ref))}
        self.record(found, tuple(image for image in found.values() if image not in before))


#: The reason cleanup_owned_images gives for an owned image a tag still names.
TAG_RETAINED = "retained (tag/keeper)"


def cleanup_owned_images(
    project: Path | str | None = None, *, docker: DockerPort | None = None
) -> tuple[str, ...]:
    """Remove untagged owned images by exact ID; a Docker refusal keeps one for a retry."""
    store = _owned_store()
    paths = sorted(store.root.glob("*.json")) if store.validate_existing_directory() else []
    records = [OwnedImages(project)] if project else [OwnedImages(name=p.name) for p in paths]
    if not any(record.ids or record.refs for record in records):
        return ()
    adapter = docker or _docker_adapter()
    present = set(adapter.image_ids())
    tags = {row.reference: row.image_id for row in adapter.image_references()}
    retained: dict[str, str] = {}
    for record in records:
        for image in reversed(record.ids):
            if image in tags.values():
                retained[image] = TAG_RETAINED
            elif image in present:
                try:
                    adapter.remove_tag(image)  # exact ID, non-force, --no-prune
                    present.discard(image)  # another Project's record may name it too
                except ImageLifecycleError as exc:
                    kind = "retained" if "conflict" in str(exc) else "deferred"
                    retained[image] = f"{kind} ({exc})"
        record.ids = [image for image in record.ids if image in retained]
        record.refs = {ref: image for ref, image in record.refs.items() if ref in tags}
        record.record({})
    return tuple(f"{image}: {reason}" for image, reason in retained.items())


def sweep_absent_owned_images(
    registered: Iterable[str], *, docker: DockerPort | None = None
) -> None:
    """Drop record entries whose image or candidate ref is gone; removes no image.

    Records of the *registered* roots stay untouched.
    """
    store = _owned_store()
    paths = sorted(store.root.glob("*.json")) if store.validate_existing_directory() else []
    skipped = {_record_name(root) for root in registered}
    records = [OwnedImages(name=path.name) for path in paths if path.name not in skipped]
    if not records:
        return
    adapter = docker or _docker_adapter()
    present = adapter.image_ids()
    tags = {row.reference for row in adapter.image_references()}
    for record in records:
        ids = [image for image in record.ids if image in present]
        refs = {ref: image for ref, image in record.refs.items() if ref in tags}
        if (ids, refs) != (record.ids, record.refs):
            record.ids, record.refs = ids, refs
            record.record({})


def _build_adapter(_project_root: Path, _docker: DockerPort, *, verbose: bool) -> BuildPort:
    """Require an orchestration layer to provide image-building policy."""
    del verbose
    raise TypeError("mutating image reconciliation requires a build adapter")


def _transaction_build_adapter(
    _project_root: Path | None, _docker: DockerPort, *, verbose: bool
) -> TransactionBuildPort:
    del verbose
    raise TypeError("incremental convergence requires a transaction build adapter")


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
    return resolve_checkout_booley_dir(project_root)


def _sandbox_config(project_root: Path) -> dict[str, object]:
    try:
        config = _direct_booley_dir(project_root) / "booley.toml"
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
        dockerfile = _direct_booley_dir(project_root) / "docker" / "Dockerfile"
    except FileNotFoundError:
        return None
    if dockerfile.is_file() and not project_image.is_managed_generated_file(dockerfile):
        return None
    if _user_project_requirements(project_root) is not None:
        return None
    return consolidated


def _user_project_requirements(project_root: Path) -> str | None:
    try:
        requirements = _direct_booley_dir(project_root) / "docker" / "requirements.txt"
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
    return _logical_reference(project_root) not in {BASE_IMAGE, *FLAVOR_RECIPES}


def _manual_parent(project_root: Path) -> str | None:
    try:
        recipe = _direct_booley_dir(project_root) / "docker" / "Dockerfile"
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


def _project_recipe_fingerprint(
    project_root: Path, requirements_body: str | None, *, parent_image: str = BASE_IMAGE
) -> str:
    docker_dir = _direct_booley_dir(project_root) / "docker"
    dockerfile = docker_dir / "Dockerfile"
    requirements = docker_dir / "requirements.txt"
    overrides = None
    managed_recipe = project_image.is_managed_generated_file(dockerfile)
    if requirements_body is None and managed_recipe and dockerfile.is_file():
        return hashlib.sha256(b"<no-managed-project-image>").hexdigest()
    if requirements_body is not None and managed_recipe:
        dockerfile_body, requirements_content = project_image.managed_project_image_files(
            requirements_body, parent_image=parent_image
        )
        overrides = {"Dockerfile": dockerfile_body.encode()}
        if project_image.is_managed_generated_file(requirements):
            overrides["requirements.txt"] = requirements_content.encode()
    return resolve_build_context_fingerprint(docker_dir, overrides)


def _compatibility_key(node: ImageNode) -> str:
    digest = hashlib.sha256()
    for value in (
        node.role.value if node.role else "",
        node.effective_inputs or "",
        node.build.recipe_fingerprint,
        node.parent_compatibility_key or "",
    ):
        digest.update(value.encode())
        digest.update(b"\0")
    return digest.hexdigest()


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
    effective_inputs: str,
    parent: ImageNode | None,
    wheel_source_fingerprint: str | None = None,
    policy: ArtifactPolicy = ArtifactPolicy.LOCAL_ONLY,
    recipe_fingerprint: str | None = None,
    image_build_contracts: ImageBuildContracts | None = None,
) -> ImageNode:
    payload = PayloadProvenance(PROVENANCE_SCHEMA, _expected_version(), None)
    return ImageNode(
        reference=reference,
        recipe=recipe,
        payload=payload,
        build=BuildProvenance(recipe_fingerprint or resolve_recipe_fingerprint((recipe,)), None),
        parent=parent.reference if parent else None,
        role=role,
        effective_inputs=effective_inputs,
        parent_compatibility_key=_compatibility_key(parent) if parent else None,
        wheel_source_fingerprint=wheel_source_fingerprint,
        runtime_base_contract=(
            image_build_contracts.runtime_base if image_build_contracts is not None else None
        ),
        standard_substrate_contract=(
            image_build_contracts.standard_substrate if image_build_contracts is not None else None
        ),
        acquisition_policy=policy,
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
    return _stamp_logical_selection(_logical_reference(project_root), tuple(nodes))


def _required_wheel_source_fingerprint() -> str:
    wheel_source = _expected_wheel_source_fingerprint()
    if wheel_source is None:
        raise ImageLifecycleError("could not determine the Booley wheel-source fingerprint")
    return wheel_source


def _host_graph() -> tuple[ImageNode, ...]:
    """The chain a default Project plans, under the host's own references."""
    docker_dir = docker_data_dir()
    contracts = _expected_image_build_contracts()
    runtime, standard = _source_graph_base(contracts, docker_dir)
    overlay = _wheel_overlay_node(
        BASE_IMAGE, docker_dir, standard, _required_wheel_source_fingerprint(), contracts
    )
    return _stamp_logical_selection(BASE_IMAGE, (runtime, standard, overlay))


def _wheel_overlay_node(
    reference: str,
    docker_dir: Path,
    parent: ImageNode,
    wheel_source: str,
    contracts: ImageBuildContracts,
) -> ImageNode:
    """Wheel overlay on *parent*, shared by the source graph and the release fingerprint."""
    return _graph_node(
        reference=reference,
        role=ImageRole.WHEEL_OVERLAY,
        recipe=docker_dir / "Dockerfile.wheel",
        effective_inputs=wheel_source,
        parent=parent,
        wheel_source_fingerprint=wheel_source,
        image_build_contracts=contracts,
    )


def _manual_overlay(project_root, selected, parent, observed):
    recipe = _direct_booley_dir(project_root) / "docker" / "Dockerfile"
    fingerprint = _project_recipe_fingerprint(project_root, None)
    node = _graph_node(
        reference=selected,
        role=ImageRole.PROJECT_OVERLAY,
        recipe=recipe,
        effective_inputs=fingerprint,
        parent=parent,
        recipe_fingerprint=resolve_recipe_fingerprint((recipe,)),
        wheel_source_fingerprint=parent.wheel_source_fingerprint,
    )
    return replace(
        node,
        manual_parent=observed,
        runtime_base_contract=parent.runtime_base_contract,
        standard_substrate_contract=parent.standard_substrate_contract,
    )


def _stamp_logical_selection(selected: str, nodes: tuple[ImageNode, ...]) -> tuple[ImageNode, ...]:
    projection = tuple(
        (
            node.role.value if node.role else "",
            "" if node.role is ImageRole.WHEEL_OVERLAY else (node.effective_inputs or ""),
            node.build.recipe_fingerprint,
            "" if node.role is ImageRole.RUNTIME_BASE else node.runtime_base_contract or "",
            node.standard_substrate_contract or "",
        )
        for node in nodes
    )
    fingerprint = logical_selection_fingerprint_for_chain(
        selected, projection, initial_parent_key=nodes[0].logical_selection_fingerprint or ""
    )
    return (*nodes[:-1], replace(nodes[-1], logical_selection_fingerprint=fingerprint))


def _source_graph_base(
    contracts: ImageBuildContracts, docker_dir: Path
) -> tuple[ImageNode, ImageNode]:
    runtime = _graph_node(
        reference=STABLE_RUNTIME_BASE_IMAGE,
        role=ImageRole.RUNTIME_BASE,
        recipe=docker_dir / "Dockerfile.base",
        effective_inputs=contracts.runtime_base,
        parent=None,
    )
    runtime = replace(runtime, runtime_base_contract=contracts.runtime_base)
    standard = _graph_node(
        reference=STANDARD_SUBSTRATE_IMAGE,
        role=ImageRole.STANDARD_SUBSTRATE,
        recipe=docker_dir / "Dockerfile.substrate",
        effective_inputs=contracts.standard_substrate,
        parent=runtime,
    )
    return runtime, standard


def _source_graph_riscv(standard: ImageNode, docker_dir: Path) -> ImageNode:
    return _graph_node(
        reference=RISCV_SUBSTRATE_IMAGE,
        role=ImageRole.RISCV_SUBSTRATE,
        recipe=docker_dir / "Dockerfile.riscv",
        effective_inputs=resolve_recipe_fingerprint((docker_dir / "Dockerfile.riscv",)),
        parent=standard,
    )


def _source_graph_project(project_root: Path, selected: str, substrate: ImageNode) -> ImageNode:
    requirements_body = _project_requirements_body(project_root)
    dockerfile = _direct_booley_dir(project_root) / "docker" / "Dockerfile"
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
        effective_inputs=resolve_build_context_fingerprint(
            dockerfile.parent, {name: body.encode() for name, body in files}
        ),
        parent=substrate,
        recipe_fingerprint=hashlib.sha256(generated_recipe.encode()).hexdigest(),
    )
    return replace(node, generated_files=files)


def _published_release_node(selected: str, contracts: ImageBuildContracts) -> ImageNode:
    """Model a shipped Sandbox Image exactly as the release workflow publishes it.

    Published images are complete wheel overlays on a registry substrate. They
    carry no payload or logical-selection label, so verification matches the
    planned path's verified-pull provenance (``_prepared_provenance``).
    """
    wheel_source = _expected_wheel_source_fingerprint()
    if wheel_source is None:
        raise ImageLifecycleError("installed release has no wheel-source fingerprint")
    return _graph_node(
        reference=selected,
        role=ImageRole.WHEEL_OVERLAY,
        recipe=docker_data_dir() / "Dockerfile.wheel",
        effective_inputs=wheel_source,
        parent=None,
        wheel_source_fingerprint=wheel_source,
        policy=ArtifactPolicy.VERIFIED_RELEASE_ONLY,
        image_build_contracts=contracts,
    )


def _complete_release_node(selected: str, contracts: ImageBuildContracts) -> ImageNode:
    node = _published_release_node(selected, contracts)
    fingerprint = _release_selection_fingerprint(selected, contracts)
    return replace(node, logical_selection_fingerprint=fingerprint)


def _release_selection_fingerprint(selected: str, contracts: ImageBuildContracts) -> str:
    """Logical-selection fingerprint of the shipped chain, from the source-graph nodes."""
    docker_dir = docker_data_dir()
    runtime, standard = _source_graph_base(contracts, docker_dir)
    nodes = [runtime, standard]
    if selected == "booley-sandbox-riscv":
        nodes.append(_source_graph_riscv(standard, docker_dir))
    # The wheel overlay's own source fingerprint is blanked in the projection
    # (the published image is the wheel), so no source value is needed here.
    nodes.append(_wheel_overlay_node(selected, docker_dir, nodes[-1], "", contracts))
    stamped = _stamp_logical_selection(selected, tuple(nodes))
    fingerprint = stamped[-1].logical_selection_fingerprint
    if fingerprint is None:
        raise ImageLifecycleError("release selection fingerprint was not computed")
    return fingerprint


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
        effective_inputs=_project_recipe_fingerprint(
            project_root, requirements_body, parent_image=project_image.MANAGED_PROJECT_PARENT
        ),
        parent=parent,
        wheel_source_fingerprint=parent.wheel_source_fingerprint,
        recipe_fingerprint=resolve_recipe_fingerprint((recipe,)),
    )

    return replace(
        node,
        generated_files=files,
        payload=parent.payload,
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
    return _stamp_logical_selection(
        selected,
        (
            parent,
            _manual_overlay(project_root, selected, parent, manual)
            if (manual := _manual_parent(project_root))
            else _release_project_overlay(project_root, selected, parent),
        ),
    )


def _snapshot(nodes: tuple[ImageNode, ...]) -> InputSnapshot:
    return InputSnapshot(
        tuple(
            (
                node.reference,
                node.effective_inputs or "",
                node.build.recipe_fingerprint,
                node.parent_compatibility_key,
            )
            for node in nodes
        )
    )


def _planned_reason(
    node: ImageNode, docker: DockerPort, *, parent_invalid: bool
) -> Diagnostic | None:
    metadata = docker.inspect(node.reference)
    if metadata is None:
        return Diagnostic("missing", "managed artifact is missing")
    if parent_invalid:
        return Diagnostic("parent-changed", "a selected ancestor must be replaced")
    provenance = _node_provenance_reason(node, metadata)
    if provenance is not None:
        return provenance
    return _node_ancestry_reason(node, metadata, docker)


def _node_provenance_reason(  # noqa: PLR0911 -- ordered provenance mismatches
    node: ImageNode, metadata: ImageMetadata
) -> Diagnostic | None:
    if metadata.label(LABEL_SCHEMA) != PROVENANCE_SCHEMA:
        return Diagnostic("legacy-migration", "artifact uses an older image topology")
    if metadata.label(LABEL_ARTIFACT_ROLE) != (node.role.value if node.role else None):
        return Diagnostic("topology-changed", "selected image layer role changed")
    if metadata.label(LABEL_EFFECTIVE_INPUTS) != node.effective_inputs or any(
        metadata.label(name) != expected for name, expected in _image_contract_labels(node).items()
    ):
        return Diagnostic("inputs-changed", "node-owned compatibility inputs changed")
    if metadata.label(LABEL_RECIPE_FINGERPRINT) != node.build.recipe_fingerprint:
        return Diagnostic("recipe-changed", "the node build recipe changed")
    identity_reason = _node_identity_reason(node, metadata)
    if identity_reason is not None:
        return identity_reason
    if _node_artifact_source(metadata) not in node.acquisition_policy.sources:
        return Diagnostic("wrong-origin", "artifact source violates acquisition policy")
    return None


def _node_identity_reason(node: ImageNode, metadata: ImageMetadata) -> Diagnostic | None:
    if node.wheel_source_fingerprint is not None and (
        metadata.label(LABEL_WHEEL_SOURCE_FINGERPRINT) != node.wheel_source_fingerprint
        or not metadata.label(LABEL_WHEEL_SHA256)
    ):
        return Diagnostic("inputs-changed", "wheel identity differs or is incomplete")
    recorded_selection = metadata.label(LABEL_LOGICAL_SELECTION_FINGERPRINT)
    if (
        node.logical_selection_fingerprint is not None
        and recorded_selection is not None
        and recorded_selection != node.logical_selection_fingerprint
    ):
        return Diagnostic("inputs-changed", "logical Sandbox Image selection changed")
    flavor_mismatch = _release_flavor_mismatch(node, metadata)
    if flavor_mismatch is not None:
        return Diagnostic("inputs-changed", flavor_mismatch)
    return None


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


def _node_ancestry_reason(
    node: ImageNode, metadata: ImageMetadata, docker: DockerPort
) -> Diagnostic | None:
    if node.role is ImageRole.RUNTIME_BASE and metadata.label(LABEL_PARENT_ARTIFACT):
        return Diagnostic(
            "parent-changed", "runtime base cannot declare a logical runtime-base parent"
        )
    if node.acquisition_policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY:
        recorded = metadata.label(LABEL_PARENT_ARTIFACT)
        if (
            metadata.label(LABEL_PARENT_ARTIFACT_KIND) != PARENT_ARTIFACT_REGISTRY_DIGEST
            or recorded is None
            or normalize_registry_digest(recorded) is None
        ):
            return Diagnostic("parent-changed", "release ancestry is not digest-qualified")
    if node.parent is not None:
        parent = docker.inspect(node.parent)
        if parent is None:
            return Diagnostic("parent-changed", "reusable parent artifact is missing")
        if (
            metadata.label(LABEL_PARENT_ARTIFACT_KIND) != (PARENT_ARTIFACT_LOCAL_IMAGE_ID)
            or metadata.label(LABEL_PARENT_ARTIFACT) != parent.image_id
        ):
            return Diagnostic("parent-changed", "recorded immutable parent differs")
        if not descends_from(parent, metadata):
            return Diagnostic(
                "parent-changed", "filesystem layers do not descend from the verified parent"
            )
    return None


def plan(
    scope: ProjectImageScope | HostImageScope,
    *,
    docker: DockerPort | None = None,
    artifact_policy: ArtifactPolicy = ArtifactPolicy.LOCAL_ONLY,
    intent: Intent = Intent.ENSURE,
) -> LifecyclePlan:
    """Observe and purely plan the minimal invalid closure for one Project or the host."""
    resolved_docker = docker or _docker_adapter()
    if isinstance(scope, HostImageScope):
        return _plan_host(resolved_docker, intent)
    if not isinstance(scope, ProjectImageScope):
        raise TypeError("incremental planning requires a ProjectImageScope or HostImageScope")
    root = scope.project_root.resolve()
    selected = _selected_reference(root)
    nodes = _planned_nodes(root, selected, resolved_docker, artifact_policy)
    snapshot = _input_snapshot(nodes, resolved_docker)
    steps = _plan_steps(nodes, resolved_docker, intent)
    parent_source = steps[-1].source_reference or nodes[-1].reference
    parent_id = resolved_docker.image_id(parent_source)
    topology = project_image.layout_topology(root)
    if topology and parent_id and _layout_alias_capable(parent_id):
        layout = _layout_node(topology, nodes[-1], parent_id)
        nodes = (*nodes, layout)
        selected = layout.reference
        layout_steps = _plan_steps(
            (replace(layout, parent=parent_source),), resolved_docker, intent
        )
        steps = (*steps, *layout_steps)
    return LifecyclePlan(nodes, steps, selected, snapshot, root, artifact_policy, topology)


def _plan_host(docker: DockerPort, intent: Intent) -> LifecyclePlan:
    nodes = _host_graph()
    return LifecyclePlan(
        nodes,
        _plan_steps(nodes, docker, intent, owns_runtime_base=True),
        BASE_IMAGE,
        _input_snapshot(nodes, docker, pin_runtime_base=False),
        None,
    )


def _input_snapshot(
    nodes: tuple[ImageNode, ...], docker: DockerPort, *, pin_runtime_base: bool = True
) -> InputSnapshot:
    """Snapshot the mutable upstream inputs, resolving the runtime base to its current ID.

    The host plan does not pin it: the host transaction may itself rebuild the base.
    """
    return InputSnapshot(
        tuple(
            (
                ref,
                inputs,
                recipe,
                docker.image_id(ref)
                if pin_runtime_base and ref == STABLE_RUNTIME_BASE_IMAGE
                else parent,
            )
            for ref, inputs, recipe, parent in _snapshot(nodes).identities
        )
    )


def _planned_nodes(root, selected, resolved_docker, artifact_policy):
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
            PayloadProvenance(PROVENANCE_SCHEMA, "", None),
            BuildProvenance("", None),
            role=ImageRole.EXTERNAL,
            wheel_source_fingerprint=external.label(LABEL_WHEEL_SOURCE_FINGERPRINT) or "",
            logical_selection_fingerprint=external.label(LABEL_LOGICAL_SELECTION_FINGERPRINT)
            or "",
            runtime_base_contract=external.label(LABEL_RUNTIME_BASE_CONTRACT) or "",
            standard_substrate_contract=external.label(LABEL_STANDARD_SUBSTRATE_CONTRACT) or "",
        )
        nodes = (node,)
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


def _plan_steps(nodes, docker, intent, *, owns_runtime_base=False) -> tuple[PlanStep, ...]:
    invalid = False
    steps = []
    sources = {}
    for node in nodes:
        if node.role is ImageRole.EXTERNAL:
            steps.append(
                PlanStep(
                    node.reference,
                    node.role,
                    PlanAction.REUSE,
                    Diagnostic("external", "externally managed image"),
                )
            )
            continue
        observed = replace(node, parent=sources.get(node.parent, node.parent))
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
                steps.append(_reuse_step(node, reusable))
                continue
        if reason is None:
            steps.append(_reuse_step(node))
            continue
        invalid = True
        action = (
            PlanAction.PULL
            if node.acquisition_policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY
            else PlanAction.BUILD
        )
        steps.append(PlanStep(node.reference, node.role, action, reason))
    return tuple(steps)


def _reuse_step(node, source=None):
    return PlanStep(
        node.reference,
        node.role,
        PlanAction.REUSE,
        Diagnostic("current", "verified compatible immutable artifact"),
        source,
    )


def _compatible_reference(node, docker):
    if node.role is ImageRole.PROJECT_DATA_LAYOUT:
        return None
    for artifact in sorted(docker.image_references(), key=lambda row: row.reference):
        if artifact.reference.startswith("booley-lifecycle-"):
            continue
        candidate = replace(node, reference=artifact.reference)
        if _planned_reason(candidate, docker, parent_invalid=False) is None:
            return artifact.reference
    return None


def _candidate_reference(transaction_id: str, node: ImageNode) -> str:
    role = node.role.value if node.role else "image"
    return f"booley-lifecycle-{transaction_id}-{role}:candidate"


def _verify_prepared_image(
    node: ImageNode, reference: str, parent_artifact: str | None, docker: DockerPort
) -> PreparedImage:
    metadata = docker.inspect(reference)
    if metadata is None:
        raise ImageLifecycleError(f"prepared candidate {reference!r} disappeared")
    required = _prepared_provenance(node, parent_artifact)
    if parent_artifact is None and node.acquisition_policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY:
        parent_artifact = _verify_release_parent(reference, metadata)
    mismatched = [
        name for name, expected in required.items() if (metadata.label(name) or "") != expected
    ]
    if mismatched:
        raise ImageLifecycleError(
            f"prepared candidate {reference!r} has invalid provenance: " + ", ".join(mismatched)
        )
    flavor_mismatch = _release_flavor_mismatch(node, metadata)
    if flavor_mismatch is not None:
        raise ImageLifecycleError(
            f"prepared candidate {reference!r} is the wrong image: {flavor_mismatch}"
        )
    if (
        parent_artifact is not None
        and node.parent is not None
        and not descends_from(docker.inspect(parent_artifact), metadata)
    ):
        raise ImageLifecycleError(
            f"prepared candidate {reference!r} does not descend from its verified immutable parent"
        )
    wheel_sha256 = metadata.label(LABEL_WHEEL_SHA256)
    if (
        node.role
        in {ImageRole.WHEEL_OVERLAY, ImageRole.PROJECT_DATA_LAYOUT, ImageRole.PROJECT_OVERLAY}
        and not wheel_sha256
    ):
        raise ImageLifecycleError(f"prepared wheel overlay {reference!r} has no wheel SHA-256")
    return PreparedImage(
        node.reference, reference, metadata.image_id, parent_artifact, wheel_sha256
    )


def _prepared_provenance(node: ImageNode, parent_artifact: str | None) -> dict[str, str]:
    required = {
        LABEL_SCHEMA: PROVENANCE_SCHEMA,
        LABEL_ARTIFACT_ROLE: node.role.value if node.role else "",
        LABEL_EFFECTIVE_INPUTS: node.effective_inputs or "",
        LABEL_RECIPE_FINGERPRINT: node.build.recipe_fingerprint,
        LABEL_BUILD_ORIGIN: (
            "registry"
            if node.acquisition_policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY
            else "local"
        ),
    }
    if node.wheel_source_fingerprint is not None:
        required[LABEL_WHEEL_SOURCE_FINGERPRINT] = node.wheel_source_fingerprint
    if (
        node.logical_selection_fingerprint is not None
        and node.acquisition_policy is not ArtifactPolicy.VERIFIED_RELEASE_ONLY
    ):
        required[LABEL_LOGICAL_SELECTION_FINGERPRINT] = node.logical_selection_fingerprint
    if node.role is ImageRole.RUNTIME_BASE:
        required[LABEL_PARENT_ARTIFACT] = ""
        required[LABEL_PARENT_ARTIFACT_KIND] = ""
    if node.role is ImageRole.PROJECT_DATA_LAYOUT:
        required[project_image.LABEL_LAYOUT_REFERENCE] = node.reference
    required.update(_image_contract_labels(node))
    if parent_artifact is not None:
        required[LABEL_PARENT_ARTIFACT] = parent_artifact
        required[LABEL_PARENT_ARTIFACT_KIND] = PARENT_ARTIFACT_LOCAL_IMAGE_ID
    return required


def _image_contract_labels(node: ImageNode) -> dict[str, str]:
    labels = {}
    if node.runtime_base_contract is not None:
        labels[LABEL_RUNTIME_BASE_CONTRACT] = node.runtime_base_contract
    if node.standard_substrate_contract is not None:
        labels[LABEL_STANDARD_SUBSTRATE_CONTRACT] = node.standard_substrate_contract
    return labels


def _verify_release_parent(reference: str, metadata: ImageMetadata) -> str:
    recorded = metadata.label(LABEL_PARENT_ARTIFACT)
    if (
        metadata.label(LABEL_PARENT_ARTIFACT_KIND) != PARENT_ARTIFACT_REGISTRY_DIGEST
        or recorded is None
        or normalize_registry_digest(recorded) is None
    ):
        raise ImageLifecycleError(f"prepared release {reference!r} has invalid registry ancestry")
    return recorded


def prepare(
    lifecycle_plan: LifecyclePlan,
    *,
    docker: DockerPort | None = None,
    builder: TransactionBuildPort | None = None,
    verbose: bool = False,
) -> PreparedConvergence:
    """Acquire and verify candidates without changing any managed image tag."""
    resolved_docker = docker or _docker_adapter()
    identity = lifecycle_plan.project_root or HOST_IDENTITY
    _discard_orphaned_candidates(resolved_docker, identity)
    resolved_builder = builder or _transaction_build_adapter(
        lifecycle_plan.project_root, resolved_docker, verbose=verbose
    )
    transaction = uuid4().hex
    owned = OwnedImages(identity)
    try:
        return _prepare_graph(
            lifecycle_plan, transaction, resolved_docker, resolved_builder, owned
        )
    except BaseException:
        cleanup_owned_images(identity, docker=resolved_docker)
        raise


def _prepare_upstream(lifecycle_plan, transaction_id, resolved_docker, resolved_builder, owned):
    prepared = []
    realized = {}
    candidate_references = []
    try:
        for node, step in zip(lifecycle_plan.nodes, lifecycle_plan.steps, strict=True):
            if node.role is ImageRole.PROJECT_DATA_LAYOUT:
                continue
            acquired, candidates = _prepare_node(
                node, step, transaction_id, realized, resolved_docker, resolved_builder, owned
            )
            prepared.append(acquired)
            realized[node.reference] = acquired
            candidate_references.extend(candidates)
    except BaseException:
        expected = {image.candidate_reference: image.image_id for image in prepared}
        _discard_candidate_references(
            candidate_references, resolved_docker, {**expected, **owned.refs}
        )
        raise
    return prepared, realized, candidate_references


def _discard_candidate_references(references, docker, expected, *, checked=()) -> None:
    """Check every candidate tag identity before any mutation, then release *references*."""
    actual = {ref: docker.image_id(ref) for ref in dict.fromkeys([*checked, *references])}
    if any(image not in {None, expected.get(ref)} for ref, image in actual.items()):
        raise ImageLifecycleError("candidate reference changed before cleanup; preserved")
    for reference in references:
        if actual[reference] is not None:
            docker.remove_tag(reference)


def _prepare_graph(lifecycle_plan, transaction_id, resolved_docker, resolved_builder, owned):
    prior_tags = tuple(
        TagSnapshot(node.reference, resolved_docker.image_id(node.reference))
        for node in lifecycle_plan.nodes
        if node.role
        not in {ImageRole.PROJECT_DATA_LAYOUT, ImageRole.RUNTIME_BASE, ImageRole.EXTERNAL}
    )
    candidate_references: list[str] = []
    try:
        prepared, realized, candidate_references = _prepare_upstream(
            lifecycle_plan, transaction_id, resolved_docker, resolved_builder, owned
        )
        lifecycle_plan, layout_image, layout_candidates, layout_prior = _prepare_layout_child(
            lifecycle_plan,
            prepared[-1],
            transaction_id,
            realized,
            resolved_docker,
            resolved_builder,
            owned,
        )
        if layout_image is not None:
            assert layout_prior is not None
            prepared.append(layout_image)
            candidate_references.extend(layout_candidates)
            prior_tags = (*prior_tags, layout_prior)
    except BaseException:
        _discard_candidate_references(candidate_references, resolved_docker, owned.refs)
        raise
    return PreparedConvergence(lifecycle_plan, tuple(prepared), prior_tags)


def _prepare_node(
    node: ImageNode,
    step: PlanStep,
    transaction_id: str,
    realized: dict[str, PreparedImage],
    docker: DockerPort,
    builder: TransactionBuildPort,
    owned: OwnedImages,
) -> tuple[PreparedImage, tuple[str, ...]]:
    parent = realized.get(node.parent or "")
    parent_reference = parent.candidate_reference if parent else node.parent
    parent_artifact = (
        parent.image_id if parent else docker.image_id(node.parent) if node.parent else None
    )
    if step.action is PlanAction.REUSE:
        source = step.source_reference or node.reference
        if node.role is ImageRole.EXTERNAL:
            identity = docker.image_id(source)
            if identity is None:
                raise ImageLifecycleError("selected external image disappeared before preparation")
            return PreparedImage(node.reference, source, identity, None), ()
        verified = _verify_prepared_image(node, source, parent_artifact, docker)
        if source != node.reference:
            candidate = _candidate_reference(transaction_id, node)
            docker.tag(verified.image_id, candidate)
            owned.record({candidate: verified.image_id})
            return replace(verified, reference=node.reference, candidate_reference=candidate), (
                candidate,
            )
        return replace(verified, reference=node.reference), ()
    candidate = _candidate_reference(transaction_id, node)
    candidates, before = [candidate], docker.image_ids()
    expected: dict[str, str] = {}
    try:
        built = builder.prepare(
            node, candidate_reference=candidate, parent_reference=parent_reference
        )
        if built not in candidates and built != node.reference:
            candidates.append(built)
        if identity := docker.image_id(built):
            expected[built] = identity
        owned.acquire(docker, before, candidates)
        return _verify_prepared_image(node, built, parent_artifact, docker), tuple(candidates)
    except BaseException:
        owned.acquire(docker, before, candidates)  # idempotent; records a failed build's refs
        _discard_candidate_references(candidates, docker, {**expected, **owned.refs})
        raise


def validate(prepared: PreparedConvergence, *, docker: DockerPort | None = None) -> None:
    """Revalidate inputs and candidate identities before external downtime."""
    resolved_docker = docker or _docker_adapter()
    root = prepared.plan.project_root
    if root is None:
        nodes = _host_graph()
    else:
        nodes = _planned_nodes(
            root, _selected_reference(root), resolved_docker, prepared.plan.acquisition_policy
        )
    current = _input_snapshot(nodes, resolved_docker, pin_runtime_base=root is not None)
    if current != prepared.plan.input_snapshot:
        raise ImageLifecycleError(
            "image inputs changed while candidates were being prepared: "
            + format_differences(
                _input_snapshot_mapping(prepared.plan.input_snapshot),
                _input_snapshot_mapping(current),
            )
        )
    if root is not None and project_image.layout_topology(root) != prepared.plan.layout_topology:
        raise ImageLifecycleError(
            "Booley Directory topology or layout recipe changed while candidates were prepared"
        )
    for image in prepared.candidates:
        if image.candidate_reference == image.reference:
            if resolved_docker.image_id(image.reference) != image.image_id:
                raise ImageLifecycleError(
                    f"immutable dependency {image.reference!r} changed before commit"
                )
            continue
        if resolved_docker.image_id(image.candidate_reference) != image.image_id:
            raise ImageLifecycleError(
                f"prepared candidate {image.candidate_reference!r} changed before commit"
            )


def abort(prepared: PreparedConvergence, *, docker: DockerPort | None = None) -> None:
    """Discard transaction references without disturbing managed tags."""
    resolved_docker = docker or _docker_adapter()
    expected = {
        image.candidate_reference: image.image_id
        for image in prepared.candidates
        if image.candidate_reference != image.reference
    }
    releases = [ref for ref in expected if ref.startswith("booley-lifecycle-")]
    _discard_candidate_references(releases, resolved_docker, expected, checked=expected)
    cleanup_owned_images(prepared.plan.project_root or HOST_IDENTITY, docker=resolved_docker)


def commit(prepared: PreparedConvergence, *, docker: DockerPort | None = None) -> LifecycleResult:
    """Revalidate inputs and atomically adopt verified candidates in graph order."""
    resolved_docker = docker or _docker_adapter()
    try:
        validate(prepared, docker=resolved_docker)
    except ImageLifecycleError:
        abort(prepared, docker=resolved_docker)
        raise
    changed: list[str] = []
    try:
        for step, image in zip(prepared.plan.steps, prepared.candidates, strict=True):
            if step.action is PlanAction.REUSE and image.candidate_reference == image.reference:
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
                "candidate adoption failed and prior tags could not be restored: "
                + "; ".join(failures)
            ) from exc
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
    return _cleanup_layout_result(
        prepared.plan.project_root, result, Intent.ENSURE, resolved_docker
    )


def _node_current(node: ImageNode, metadata: ImageMetadata, docker: DockerPort) -> bool:
    return (
        metadata.label(LABEL_SCHEMA) == PROVENANCE_SCHEMA
        and _schema_two_parent_current(node, metadata, docker)
        and all(
            name == LABEL_PARENT_ARTIFACT or metadata.label(name) == expected
            for name, expected in node.expected_labels
        )
    )


def _node_artifact_source(metadata: ImageMetadata) -> ArtifactSource | None:
    origin = metadata.label(LABEL_BUILD_ORIGIN)
    if origin == "local":
        return ArtifactSource.LOCAL_BUILD
    if origin == "registry":
        return ArtifactSource.VERIFIED_RELEASE_PULL
    return None


def _metadata_current_from(
    node: ImageNode,
    metadata: ImageMetadata | None,
    docker: DockerPort,
    sources: tuple[ArtifactSource, ...],
) -> bool:
    """Whether already-read *metadata* proves *node* current from an allowed source."""
    return (
        metadata is not None
        and _node_current(node, metadata, docker)
        and _node_artifact_source(metadata) in sources
    )


def _node_current_from(
    node: ImageNode,
    docker: DockerPort,
    sources: tuple[ArtifactSource, ...],
    reference: str | None = None,
) -> bool:
    """Inspect *reference* (default: the node's tag) once and judge whether it is current."""
    return _metadata_current_from(
        node, docker.inspect(reference or node.reference), docker, sources
    )


def _sources_for_node(
    node: ImageNode, shipped_sources: tuple[ArtifactSource, ...]
) -> tuple[ArtifactSource, ...]:
    if node.reference == BASE_IMAGE or node.reference in FLAVOR_RECIPES:
        return shipped_sources
    return (ArtifactSource.LOCAL_BUILD,)


def _schema_two_parent_current(
    node: ImageNode, metadata: ImageMetadata, docker: DockerPort
) -> bool:
    """Validate typed schema-two parent provenance."""
    origin = metadata.label(LABEL_BUILD_ORIGIN)
    kind = metadata.label(LABEL_PARENT_ARTIFACT_KIND)
    recorded_parent = metadata.label(LABEL_PARENT_ARTIFACT)
    expected_kind = {
        "local": PARENT_ARTIFACT_LOCAL_IMAGE_ID,
        "registry": PARENT_ARTIFACT_REGISTRY_DIGEST,
    }.get(origin or "")
    if expected_kind is None or kind != expected_kind or not recorded_parent:
        return False
    if node.reference == BASE_IMAGE:
        return _base_parent_current(origin or "", recorded_parent, docker)
    if node.parent is None:
        # A complete published image's parent is its registry substrate digest.
        return (
            node.acquisition_policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY
            and origin == "registry"
            and normalize_registry_digest(recorded_parent) is not None
        )
    if kind == PARENT_ARTIFACT_LOCAL_IMAGE_ID:
        return (
            is_local_image_id(recorded_parent) and docker.image_id(node.parent) == recorded_parent
        )
    normalized = normalize_registry_digest(recorded_parent)
    return normalized is not None and normalized in docker.repo_digests(node.parent)


def _base_parent_current(origin: str, recorded_parent: str, docker: DockerPort) -> bool:
    """Validate the build-only parent of the base Sandbox Image."""
    if origin == "registry":
        return normalize_registry_digest(recorded_parent) is not None
    if not is_local_image_id(recorded_parent):
        return False
    expected_contract = _expected_image_build_contracts().runtime_base
    stable = docker.inspect(STABLE_RUNTIME_BASE_IMAGE)
    return (
        stable is not None
        and stable.label(LABEL_RUNTIME_BASE_CONTRACT) == expected_contract
        and stable.image_id == recorded_parent
    )


def _backup_tag(scope_identity: str, reference: str) -> str:
    identity = hashlib.sha256(f"{scope_identity}\0{reference}".encode()).hexdigest()[:16]
    return f"booley-lifecycle-backup-{identity}:prior"


def _retain_prior_tags(
    scope_identity: str, nodes: tuple[ImageNode, ...], docker: DockerPort
) -> list[tuple[str, str | None]]:
    backups = []
    try:
        for node in nodes:
            prior_id = docker.image_id(node.reference)
            if prior_id is None:
                backups.append((node.reference, None))
                continue
            backup = _backup_tag(scope_identity, node.reference)
            docker.tag(prior_id, backup)
            backups.append((node.reference, backup))
    except BaseException:
        for _reference, backup in backups:
            if backup is not None:
                docker.remove_tag(backup)
        raise
    return backups


def _restore_prior_tags(priors: Sequence[tuple[str, str | None]], docker: DockerPort) -> list[str]:
    """Restore tags in reverse order and return one message per failed reference.

    Each pair is ``(reference, prior)`` where ``prior`` is the image ID or backup
    tag the reference pointed at before the transaction, or ``None`` when it did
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


def _mutate(
    scope_identity: str,
    nodes: tuple[ImageNode, ...],
    intent: Intent,
    docker: DockerPort,
    builder: BuildPort,
    *,
    shipped_sources: tuple[ArtifactSource, ...] = (ArtifactSource.LOCAL_BUILD,),
) -> tuple[str, ...]:
    changed = []
    backups: list[tuple[str, str | None]] = []
    cleanup_backups = False
    try:
        backups = _retain_prior_tags(scope_identity, nodes, docker)
        for node in nodes:
            sources = _sources_for_node(node, shipped_sources)
            metadata = docker.inspect(node.reference)
            current = _metadata_current_from(node, metadata, docker, sources)
            refresh = intent is Intent.REFRESH
            if current and not refresh:
                continue
            existed = metadata is not None
            _build_node(node, docker, builder, sources, refresh, existed)
            changed.append(node.reference)
        cleanup_backups = True
    except BaseException as exc:
        restore_failures = _restore_prior_tags(backups, docker)
        if restore_failures:
            raise ImageLifecycleError(
                "image reconciliation failed and prior tags remain under their "
                "booley-lifecycle-backup-* recovery names: " + "; ".join(restore_failures)
            ) from exc
        cleanup_backups = True
        raise
    finally:
        if cleanup_backups:
            for _reference, backup in backups:
                if backup is not None:
                    docker.remove_tag(backup)
    return tuple(changed)


def _build_node(
    node: ImageNode,
    docker: DockerPort,
    builder: BuildPort,
    sources: tuple[ArtifactSource, ...],
    refresh: bool,
    existed: bool,
) -> None:
    failures = []
    for index, source in enumerate(sources):
        force = refresh or existed or index > 0
        try:
            candidate = builder.build(node, force=force, source=source)
        except ImageLifecycleError as exc:
            failures.append(f"{source.value} failed for {node.reference}: {exc}")
            continue
        inspected = candidate or node.reference
        if _adopt_current_candidate(node, inspected, source, docker):
            return
        failures.append(
            f"{source.value} for {node.reference} completed without the expected provenance"
        )
    raise ImageLifecycleError("; ".join(failures))


def _adopt_current_candidate(
    node: ImageNode, candidate: str, source: ArtifactSource, docker: DockerPort
) -> bool:
    sources = (source,)
    metadata = docker.inspect(candidate)
    if metadata is None or not _metadata_current_from(node, metadata, docker, sources):
        return False
    if candidate == node.reference:
        return True
    docker.tag(metadata.image_id, node.reference)
    if not _node_current_from(node, docker, sources):
        raise ImageLifecycleError(
            f"verified candidate {candidate} changed during adoption as {node.reference}"
        )
    return True


def _inspect_nodes(
    nodes: tuple[ImageNode, ...], docker: DockerPort, shipped_sources: tuple[ArtifactSource, ...]
) -> tuple[tuple[str, ...], str | None]:
    """Stale references and the last node's ID, from one read per node."""
    observed = [(node, docker.inspect(node.reference)) for node in nodes]
    stale = tuple(
        node.reference
        for node, metadata in observed
        if not _metadata_current_from(
            node, metadata, docker, _sources_for_node(node, shipped_sources)
        )
    )
    last_metadata = observed[-1][1]
    return stale, last_metadata.image_id if last_metadata else None


def _check_result(
    selected: str,
    selected_id: str | None,
    nodes: tuple[ImageNode, ...],
    stale: tuple[str, ...],
    shipped_sources: tuple[ArtifactSource, ...],
) -> LifecycleResult:
    def pending_action(reference: str) -> str:
        source = (
            shipped_sources[0]
            if reference == BASE_IMAGE or reference in FLAVOR_RECIPES
            else ArtifactSource.LOCAL_BUILD
        )
        return {
            ArtifactSource.LOCAL_BUILD: "would build locally",
            ArtifactSource.VERIFIED_RELEASE_PULL: "would pull verified release",
        }[source]

    return LifecycleResult(
        selected,
        selected_id,
        Status.STALE if stale else Status.CURRENT,
        diagnostics=(
            *(
                Diagnostic(
                    "stale",
                    f"{reference} is missing or has stale provenance; {pending_action(reference)}",
                )
                for reference in stale
            ),
        ),
        payload_fingerprint=nodes[-1].payload.fingerprint or nodes[-1].wheel_source_fingerprint,
    )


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


def reconcile(
    intent: Intent,
    *,
    verbose: bool = False,
    docker: DockerPort | None = None,
    builder: BuildPort | None = None,
    artifact_policy: ArtifactPolicy = ArtifactPolicy.VERIFIED_RELEASE_ONLY,
) -> LifecycleResult:
    """Reconcile the host base image from a verified published release.

    A Project image, and a locally built host chain, converge through ``plan``,
    ``prepare`` and ``commit`` (or ``planned_result`` for a check).
    """
    resolved_docker = docker or _docker_adapter()
    if intent is not Intent.CHECK and builder is None:
        builder = _build_adapter(docker_data_dir().parents[3], resolved_docker, verbose=verbose)
    return _reconcile_host(intent, resolved_docker, builder, artifact_policy.sources)


def planned_result(lifecycle_plan: LifecyclePlan, docker: DockerPort) -> LifecycleResult:
    """Project an observed plan without builds, pulls, or file writes."""
    if lifecycle_plan.project_root is None:
        return _planned_host_result(lifecycle_plan, docker)
    stale = tuple(step for step in lifecycle_plan.steps if step.action is not PlanAction.REUSE)
    external = lifecycle_plan.nodes[0].role is ImageRole.EXTERNAL
    metadata = docker.inspect(
        lifecycle_plan.steps[-1].source_reference or lifecycle_plan.selected_reference
    )
    return LifecycleResult(
        lifecycle_plan.selected_reference,
        metadata.image_id if metadata else None,
        Status.STALE if stale else Status.EXTERNAL if external else Status.CURRENT,
        diagnostics=tuple(step.reason for step in stale),
        wheel_source_fingerprint=lifecycle_plan.nodes[-1].wheel_source_fingerprint,
        wheel_sha256=metadata.label(LABEL_WHEEL_SHA256) if metadata else None,
    )


def _planned_host_result(lifecycle_plan: LifecyclePlan, docker: DockerPort) -> LifecycleResult:
    """Name every reference a real host run builds or adopts, and the release tags it removes."""
    pending = tuple(
        Diagnostic(
            step.reason.code,
            f"{step.reference}: would adopt the compatible image {step.source_reference}"
            if step.source_reference
            else f"{step.reference}: {step.reason.message}; would build locally",
        )
        for step in lifecycle_plan.steps
        if step.action is not PlanAction.REUSE or step.source_reference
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


def _reconcile_host(
    intent: Intent,
    docker: DockerPort,
    builder: BuildPort | None,
    shipped_sources: tuple[ArtifactSource, ...],
) -> LifecycleResult:
    nodes = (_published_release_node(BASE_IMAGE, _expected_image_build_contracts()),)
    stale, selected_id = _inspect_nodes(nodes, docker, shipped_sources)
    if intent is Intent.CHECK:
        result = _check_result(BASE_IMAGE, selected_id, nodes, stale, shipped_sources)
        cleanup = _reconcile_release_tag_cleanup(BASE_IMAGE, intent, docker)
        return _with_cleanup(result, cleanup)
    if builder is None:
        raise TypeError("mutating image reconciliation requires a build adapter")
    changed = _mutate("host", nodes, intent, docker, builder, shipped_sources=shipped_sources)
    result = _verified_result(BASE_IMAGE, nodes[-1], changed, docker, shipped_sources)
    cleanup = _reconcile_release_tag_cleanup(BASE_IMAGE, intent, docker)
    return _with_cleanup(result, cleanup)


def _verified_result(
    selected: str,
    selected_node: ImageNode,
    changed: tuple[str, ...],
    docker: DockerPort,
    shipped_sources: tuple[ArtifactSource, ...],
) -> LifecycleResult:
    selected_metadata = docker.inspect(selected)
    sources = _sources_for_node(selected_node, shipped_sources)
    if not _metadata_current_from(selected_node, selected_metadata, docker, sources):
        raise ImageLifecycleError(f"selected Sandbox Image {selected!r} did not verify")
    assert selected_metadata is not None  # established by _metadata_current_from
    return LifecycleResult(
        selected,
        selected_metadata.image_id,
        Status.CHANGED if changed else Status.CURRENT,
        changed_images=changed,
        payload_fingerprint=(
            selected_node.payload.fingerprint or selected_node.wheel_source_fingerprint
        ),
    )


class _DockerCli:
    def image_id(self, image: str) -> str | None:
        try:
            return host_docker.image_id(image)
        except host_docker.ImageInspectError as exc:
            raise ImageLifecycleError(str(exc)) from exc

    def inspect(self, image: str) -> ImageMetadata | None:
        try:
            return host_docker.inspect_image_metadata(image)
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

    def image_ids(self) -> frozenset[str]:
        try:
            result = run_captured_bounded(
                ["docker", "image", "ls", "--all", "--quiet", "--no-trunc"], timeout=30
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ImageLifecycleError(f"cannot inventory immutable image IDs: {exc}") from exc
        ids = result.stdout.splitlines()
        if result.returncode or any(not is_local_image_id(item) for item in ids):
            raise ImageLifecycleError("cannot inventory immutable image IDs")
        return frozenset(ids)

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


def _docker_adapter() -> DockerPort:
    return _DockerCli()


def _layout_alias_capable(image_id: str) -> bool:
    if not isinstance(image_id, str):
        raise ImageLifecycleError(
            "Sandbox image identity is unavailable for Booley Directory proof"
        )
    try:
        return project_image.project_data_alias_capable(image_id)
    except project_image.ImageLayoutMissingError:
        # Only a prediction of whether a layout derivative applies. A stale managed
        # image is rebuilt, an external one is refused at issuance with the fix.
        return False
    except project_image.DockerImageError as exc:
        raise ImageLifecycleError(str(exc)) from exc


def descends_from(parent: ImageMetadata | None, child: ImageMetadata | None) -> bool:
    """Whether the child's filesystem layers extend the parent's non-empty layers."""
    if parent is None or child is None:
        return False
    return bool(parent.layers) and child.layers[: len(parent.layers)] == parent.layers


def _layout_node(
    topology: project_image.LayoutTopology, parent: ImageNode, parent_id: str
) -> ImageNode:
    reference, identity = topology.identity(parent_id)
    node = _graph_node(
        reference=reference,
        role=ImageRole.PROJECT_DATA_LAYOUT,
        recipe=topology.recipe,
        effective_inputs=identity,
        parent=parent,
        recipe_fingerprint=topology.recipe_fingerprint,
        policy=ArtifactPolicy.LOCAL_ONLY,
        wheel_source_fingerprint=parent.wheel_source_fingerprint,
    )
    return replace(
        node,
        payload=parent.payload,
        logical_selection_fingerprint=parent.logical_selection_fingerprint,
        runtime_base_contract=parent.runtime_base_contract,
        standard_substrate_contract=parent.standard_substrate_contract,
    )


def _prepare_layout_child(
    original: LifecyclePlan,
    parent_image: PreparedImage,
    transaction_id: str,
    realized: dict[str, PreparedImage],
    docker: DockerPort,
    builder: TransactionBuildPort,
    owned: OwnedImages,
) -> tuple[LifecyclePlan, PreparedImage | None, tuple[str, ...], TagSnapshot | None]:
    upstream = tuple(
        node for node in original.nodes if node.role is not ImageRole.PROJECT_DATA_LAYOUT
    )
    topology = original.layout_topology
    if topology is None or not _layout_alias_capable(parent_image.image_id):
        steps = tuple(
            step for step in original.steps if step.role is not ImageRole.PROJECT_DATA_LAYOUT
        )
        updated = replace(
            original, nodes=upstream, steps=steps, selected_reference=upstream[-1].reference
        )
        return updated, None, (), None
    node = _layout_node(topology, upstream[-1], parent_image.image_id)
    reason = _planned_reason(node, docker, parent_invalid=False)
    action = PlanAction.BUILD if reason else PlanAction.REUSE
    assert node.role is ImageRole.PROJECT_DATA_LAYOUT
    step = PlanStep(
        node.reference, node.role, action, reason or Diagnostic("current", "verified layout")
    )
    acquired, candidates = _prepare_node(
        node, step, transaction_id, realized, docker, builder, owned
    )
    nodes = (*upstream, node)
    steps = (
        *tuple(step for step in original.steps if step.role is not ImageRole.PROJECT_DATA_LAYOUT),
        step,
    )
    updated = replace(original, nodes=nodes, steps=steps, selected_reference=node.reference)
    return (
        updated,
        acquired,
        candidates,
        TagSnapshot(node.reference, docker.image_id(node.reference)),
    )


def _is_owned_layout_row(row: ImageReference, prefix: str, docker: DockerPort) -> bool:
    """Whether one inspect of *row* proves it is a current-schema layout derivative tag."""
    metadata = docker.inspect(row.reference)
    return (
        metadata is not None
        and metadata.label(LABEL_ARTIFACT_ROLE) == ImageRole.PROJECT_DATA_LAYOUT.value
        and metadata.label(LABEL_SCHEMA) == PROVENANCE_SCHEMA
        and (metadata.label(LABEL_EFFECTIVE_INPUTS) or "")[:16]
        == row.reference.removeprefix(prefix).removesuffix(":latest")
    )


def _reconcile_layout_tag_cleanup(
    root: Path, selected: str, intent: Intent, docker: DockerPort
) -> ImageCleanup:
    """Remove obsolete owned derivative tags, preserving every live artifact tag."""
    prefix = project_image.project_layout_prefix(root)
    inventory = docker.image_references()
    candidates = [
        row
        for row in inventory
        if row.reference.removesuffix(":latest") != selected.removesuffix(":latest")
        and row.reference.startswith(prefix)
        and re.fullmatch(
            r"[0-9a-f]{16}", row.reference.removeprefix(prefix).removesuffix(":latest")
        )
        is not None
        and _is_owned_layout_row(row, prefix, docker)
    ]
    if not candidates:
        return ImageCleanup()
    used = docker.container_image_ids()
    pending, removed, retained = [], [], []
    for row in candidates:
        if row.image_id in used:
            retained.append(row.reference)
        elif intent is Intent.CHECK:
            pending.append(row.reference)
        elif docker.image_id(row.reference) != row.image_id:
            raise ImageLifecycleError(
                f"obsolete layout tag changed before cleanup: {row.reference}"
            )
        else:
            docker.remove_tag(row.reference)
            removed.append(row.reference)
    return ImageCleanup(tuple(pending), tuple(removed), tuple(retained))


def _cleanup_layout_result(root, result, intent, docker) -> LifecycleResult:
    try:
        return _with_cleanup(
            result, _reconcile_layout_tag_cleanup(root, result.selected_reference, intent, docker)
        )
    except (ImageLifecycleError, OSError, subprocess.SubprocessError) as exc:
        return replace(
            result, diagnostics=(*result.diagnostics, Diagnostic("cleanup-deferred", str(exc)))
        )
