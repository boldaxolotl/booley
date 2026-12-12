"""Schema-1 Sandbox Image identity, untagged staging, and ownership contract."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Protocol

from booley.config.sandbox import project_image_name_for_identity
from booley.core.boundary import BoundaryError
from booley.core.file_hash import file_sha256
from booley.runtime.images.image_identity import ImageMetadata, decode_image_metadata
from booley.runtime.images.image_provenance import (
    ENV_SANDBOX_FLAVOR,
    LABEL_REVISION,
    LABEL_RUNTIME_BASE_CONTRACT,
    LABEL_STANDARD_SUBSTRATE_CONTRACT,
    LABEL_VERSION,
    LABEL_WHEEL_SHA256,
    LABEL_WHEEL_SOURCE_FINGERPRINT,
    is_local_image_id,
)

IMAGE_SCHEMA = "1"
LABEL_IMAGE_SCHEMA = "io.booley.image.schema"
LABEL_IMAGE_INPUT_HASH = "io.booley.image.input-hash"
LABEL_IMAGE_PARENT_ID = "io.booley.image.parent-id"
RETAINED_METADATA_LABELS = (
    LABEL_VERSION,
    LABEL_REVISION,
    LABEL_WHEEL_SOURCE_FINGERPRINT,
    LABEL_WHEEL_SHA256,
    LABEL_RUNTIME_BASE_CONTRACT,
    LABEL_STANDARD_SUBSTRATE_CONTRACT,
)
SHIPPED_MANAGED_IMAGES = frozenset({"booley-sandbox", "booley-sandbox-riscv"})

_HEX64 = re.compile(r"[0-9a-f]{64}")
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")
_PORT = re.compile(r"[1-9][0-9]*")
_SEGMENT = re.compile(r"[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*")
_ARG_KEY = re.compile(r"[^\s=]+")
_WIN_REPARSE_LINK_TAGS = frozenset({0xA000000C, 0xA0000003})


class ImageContractError(RuntimeError):
    """Invalid schema-1 Sandbox Image contract input, label, or decoded metadata."""


class StagedRevalidationError(ImageContractError):
    """Pre-downtime revalidation detected recipe drift, parent drift, or missing artifact."""


class TagAdoptionRollbackError(ImageContractError):
    """Tag adoption failed and one or more prior managed tags could not be restored."""


class SandboxFlavor(StrEnum):
    """Supported Sandbox Image flavors."""

    STANDARD = "standard"
    RISCV = "riscv"


class ImageLayer(StrEnum):
    """Managed Sandbox Image build layers in dependency order."""

    RUNTIME_BASE = "runtime-base"
    STANDARD_SUBSTRATE = "standard-substrate"
    RISCV_SUBSTRATE = "riscv-substrate"
    PROJECT_SUBSTRATE = "project-substrate"
    WHEEL_OVERLAY = "wheel-overlay"
    PROJECT_OVERLAY = "project-overlay"


class OwnershipKind(StrEnum):
    """Whether Booley manages a configured Sandbox Image or leaves it external."""

    MANAGED = "managed"
    EXTERNAL = "external"


class ParentIdKind(StrEnum):
    """Distinguishes local Docker image IDs from canonical registry digests."""

    LOCAL_IMAGE_ID = "local-image-id"
    REGISTRY_DIGEST = "registry-digest"


@dataclass(frozen=True, slots=True)
class ParentReference:
    """Validated schema-1 parent reference."""

    kind: ParentIdKind
    canonical: str
    digest: str
    repository: str | None = None


@dataclass(frozen=True, slots=True)
class RetainedImageMetadata:
    """Non-provenance OCI, wheel, contract, and flavor metadata."""

    version: str | None = None
    revision: str | None = None
    wheel_source_fingerprint: str | None = None
    wheel_sha256: str | None = None
    runtime_base_contract: str | None = None
    standard_substrate_contract: str | None = None
    sandbox_flavor: SandboxFlavor = SandboxFlavor.STANDARD


@dataclass(frozen=True, slots=True)
class LayerInputs:
    """Canonical build inputs hashed into ``io.booley.image.input-hash``."""

    layer: ImageLayer
    flavor: SandboxFlavor
    dockerfile_sha256: str
    context_file_digests: Mapping[str, str] = field(default_factory=dict)
    build_args: Mapping[str, str] = field(default_factory=dict)
    target: str | None = None
    platform: str | None = None
    parent_id: str | None = None
    tooling_pins: Mapping[str, str] = field(default_factory=dict)
    wheel_source_fingerprint: str | None = None
    requirements_sha256: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "context_file_digests", MappingProxyType(dict(self.context_file_digests))
        )
        object.__setattr__(self, "build_args", MappingProxyType(dict(self.build_args)))
        object.__setattr__(self, "tooling_pins", MappingProxyType(dict(self.tooling_pins)))


@dataclass(frozen=True, slots=True)
class ImageContractMetadata:
    """Decoded schema-1 provenance and retained metadata for one image."""

    image_id: str
    schema: str
    input_hash: str
    parent: ParentReference | None
    retained: RetainedImageMetadata


@dataclass(frozen=True, slots=True)
class ReusedLayer:
    """Unchanged managed ancestor revalidated before downtime without re-tagging."""

    managed_tag: str
    image_id: str
    expected_inputs: LayerInputs


@dataclass(frozen=True, slots=True)
class StagedLayer:
    """Untagged built image staged for pre-downtime revalidation and tag adoption."""

    managed_tag: str
    image_id: str
    expected_inputs: LayerInputs
    parent_tag: str | None = None
    expected_parent_image_id: str | None = None


class TagAdoptionPort(Protocol):
    """Minimal Docker tag mutation boundary matching ``image_lifecycle.DockerPort``."""

    def image_id(self, image: str) -> str | None: ...
    def tag(self, source: str, target: str) -> None: ...
    def remove_tag(self, image: str) -> None: ...


@dataclass(frozen=True, slots=True)
class AdoptionResult:
    """Adopted managed tags and the prior image IDs captured before mutation."""

    adopted: tuple[tuple[str, str], ...]
    prior_tags: tuple[tuple[str, str | None], ...]


@dataclass(frozen=True, slots=True)
class ImageInventoryEntry:
    """One local daemon image reference row used for purge planning."""

    image_id: str
    reference: str
    layer_count: int = 0


@dataclass(frozen=True, slots=True)
class ProjectPurgePlan:
    """Managed-tag-only purge plan for ``booley projects forget --purge``."""

    removable_tags: tuple[str, ...]
    retained_in_use_tags: tuple[str, ...]
    shared_image_ids: tuple[str, ...]
    ignored_dangling_ids: tuple[str, ...]
    removable_volumes: tuple[str, ...]
    retained_in_use_volumes: tuple[str, ...]


_WHEEL_FREE = frozenset(
    {
        ImageLayer.RUNTIME_BASE,
        ImageLayer.STANDARD_SUBSTRATE,
        ImageLayer.RISCV_SUBSTRATE,
        ImageLayer.PROJECT_SUBSTRATE,
    }
)
_REQ_LAYERS = frozenset({ImageLayer.PROJECT_SUBSTRATE, ImageLayer.PROJECT_OVERLAY})


def _check(ok: bool, msg: str) -> None:
    if not ok:
        raise ImageContractError(msg)


def _reval(ok: bool, msg: str) -> None:
    if not ok:
        raise StagedRevalidationError(msg)


def _hex64(value: str, name: str) -> str:
    _check(isinstance(value, str) and _HEX64.fullmatch(value) is not None, f"invalid {name}")
    return value


def _opt_hex64(value: str | None, name: str) -> str | None:
    return None if value is None else _hex64(value, name)


def parse_parent_id(value: str) -> ParentReference:
    """Validate and parse a local Docker image ID or canonical registry digest."""
    _check(isinstance(value, str) and bool(value) and value == value.strip(), "invalid parent-id")
    if is_local_image_id(value):
        return ParentReference(ParentIdKind.LOCAL_IMAGE_ID, value, value, None)
    _check(value.count("@") == 1, f"invalid parent-id: {value!r}")
    repo, digest = value.split("@", 1)
    _check(bool(repo) and is_local_image_id(digest), f"invalid parent-id: {value!r}")
    parts = repo.split("/")
    _check(all(parts), f"empty repository segment: {value!r}")
    has_host = len(parts) >= 2 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost")
    if has_host:
        _check(parts[0].count(":") <= 1, f"invalid host: {parts[0]!r}")
        host, sep, port = parts[0].partition(":")
        port_ok = not sep or (_PORT.fullmatch(port) is not None and 1 <= int(port) <= 65535)
        _check(_HOST.fullmatch(host) is not None and port_ok, f"invalid host: {parts[0]!r}")
    for part in parts[1:] if has_host else parts:
        _check(_SEGMENT.fullmatch(part) is not None, f"invalid repo segment: {part!r}")
    return ParentReference(ParentIdKind.REGISTRY_DIGEST, value, digest, repo)


def validate_parent_id(layer: ImageLayer, value: str | None) -> ParentReference | None:
    """Enforce root omission and non-root presence rules for ``parent-id``."""
    if layer is ImageLayer.RUNTIME_BASE:
        _check(value is None, "runtime-base must omit parent-id")
        return None
    _check(value is not None, f"{layer.value} requires parent-id")
    assert value is not None
    return parse_parent_id(value)


def _context_key(key: str) -> str:
    bad = not isinstance(key, str) or not key or "\0" in key or "\\" in key or key in {".", ".."}
    _check(not bad, f"invalid context path: {key!r}")
    posix = PurePosixPath(key)
    ok = not posix.is_absolute() and ".." not in posix.parts and posix.as_posix() == key
    _check(ok, f"non-canonical context path: {key!r}")
    return key


def _is_link_or_junction(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) in _WIN_REPARSE_LINK_TAGS


def _walk_context_dir(
    directory: Path, root: Path, resolved_root: Path, digests: dict[str, str]
) -> None:
    with os.scandir(directory) as entries:
        for entry in entries:
            path = Path(entry.path)
            st = entry.stat(follow_symlinks=False)
            _check(not _is_link_or_junction(st), f"symlink or junction not allowed: {path}")
            if stat.S_ISDIR(st.st_mode):
                _walk_context_dir(path, root, resolved_root, digests)
                continue
            _check(stat.S_ISREG(st.st_mode), f"non-regular entry not allowed: {path}")
            in_root = path.resolve(strict=True).is_relative_to(resolved_root)
            _check(in_root, f"context entry escapes root: {path}")
            digests[_context_key(path.relative_to(root).as_posix())] = file_sha256(path)


def collect_context_digests(
    root: Path, *, overrides: Mapping[str, bytes] | None = None
) -> dict[str, str]:
    """Hash regular files in *root* (rejecting symlinks/junctions/special files) + *overrides*."""
    digests: dict[str, str] = {}
    try:
        root_st = root.lstat()
    except FileNotFoundError:
        _check(overrides is not None, f"missing build context: {root}")
    except OSError as exc:
        raise ImageContractError(f"build context I/O error: {exc}") from exc
    else:
        _check(not _is_link_or_junction(root_st), f"symlink or junction root not allowed: {root}")
        _check(stat.S_ISDIR(root_st.st_mode), f"build context is not a directory: {root}")
        try:
            resolved_root = root.resolve(strict=True)
            _walk_context_dir(root, root, resolved_root, digests)
        except OSError as exc:
            raise ImageContractError(f"build context I/O error: {exc}") from exc
    for raw_key, content in (overrides or {}).items():
        digests[_context_key(raw_key)] = hashlib.sha256(content).hexdigest()
    return dict(sorted(digests.items()))


def _validate_layer_invariants(inputs: LayerInputs) -> None:
    layer, flavor = inputs.layer, inputs.flavor
    if layer in {ImageLayer.RUNTIME_BASE, ImageLayer.STANDARD_SUBSTRATE}:
        _check(flavor is SandboxFlavor.STANDARD, f"{layer.value} requires standard flavor")
    elif layer is ImageLayer.RISCV_SUBSTRATE:
        _check(flavor is SandboxFlavor.RISCV, "riscv-substrate requires riscv flavor")
    if layer in _WHEEL_FREE:
        _check(inputs.wheel_source_fingerprint is None, f"{layer.value} forbids wheel fingerprint")
    elif layer is ImageLayer.WHEEL_OVERLAY:
        _check(
            inputs.wheel_source_fingerprint is not None, "wheel-overlay needs wheel fingerprint"
        )
    if layer not in _REQ_LAYERS:
        _check(inputs.requirements_sha256 is None, f"{layer.value} forbids requirements_sha256")


def compute_input_hash(inputs: LayerInputs) -> str:
    """Compute the canonical schema-1 ``io.booley.image.input-hash`` digest."""
    _validate_layer_invariants(inputs)
    parent = validate_parent_id(inputs.layer, inputs.parent_id)
    ctx = {
        _context_key(k): _hex64(v, f"context[{k!r}]")
        for k, v in sorted(inputs.context_file_digests.items())
    }
    args = dict(sorted(inputs.build_args.items()))
    for k in args:
        _check(bool(k) and _ARG_KEY.fullmatch(k) is not None, f"invalid build_arg: {k!r}")
    pins = dict(sorted(inputs.tooling_pins.items()))
    for k, v in pins.items():
        _check(bool(k and v) and k == k.strip() and v == v.strip(), f"invalid tooling_pin: {k!r}")
    for name, val in (("target", inputs.target), ("platform", inputs.platform)):
        _check(val is None or (bool(val) and val == val.strip()), f"invalid {name}: {val!r}")
    payload = {
        "schema": IMAGE_SCHEMA,
        "layer": inputs.layer.value,
        "flavor": inputs.flavor.value,
        "dockerfile_sha256": _hex64(inputs.dockerfile_sha256, "dockerfile_sha256"),
        "context_file_digests": ctx,
        "build_args": args,
        "target": inputs.target,
        "platform": inputs.platform,
        "parent_id": parent.canonical if parent is not None else None,
        "tooling_pins": pins,
        "wheel_source_fingerprint": _opt_hex64(inputs.wheel_source_fingerprint, "wheel"),
        "requirements_sha256": _opt_hex64(inputs.requirements_sha256, "requirements_sha256"),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(raw).hexdigest()


def build_contract_labels(inputs: LayerInputs) -> dict[str, str]:
    """Return the minimal 2- or 3-label schema-1 provenance label dict."""
    labels = {LABEL_IMAGE_SCHEMA: IMAGE_SCHEMA, LABEL_IMAGE_INPUT_HASH: compute_input_hash(inputs)}
    parent = validate_parent_id(inputs.layer, inputs.parent_id)
    if parent is not None:
        labels[LABEL_IMAGE_PARENT_ID] = parent.canonical
    return labels


def _clean(value: str | None) -> str | None:
    s = value.strip() if value is not None else ""
    return None if not s or s.lower() == "unknown" else s


def decode_image_contract(
    metadata: ImageMetadata, *, layer: ImageLayer | None = None
) -> ImageContractMetadata:
    """Decode and validate schema-1 provenance and retained metadata."""
    _check(is_local_image_id(metadata.image_id), f"invalid image_id: {metadata.image_id!r}")
    lbl = metadata.labels
    _check(lbl.get(LABEL_IMAGE_SCHEMA) == IMAGE_SCHEMA, f"expected {LABEL_IMAGE_SCHEMA}='1'")
    input_hash = _hex64(lbl.get(LABEL_IMAGE_INPUT_HASH, ""), LABEL_IMAGE_INPUT_HASH)
    raw_p = lbl.get(LABEL_IMAGE_PARENT_ID)
    _check(LABEL_IMAGE_PARENT_ID not in lbl or bool(raw_p and raw_p.strip()), "blank parent-id")
    if layer is not None:
        parent = validate_parent_id(layer, raw_p)
    else:
        parent = parse_parent_id(raw_p) if raw_p is not None else None
    raw_f = metadata.environment.get(ENV_SANDBOX_FLAVOR, SandboxFlavor.STANDARD.value)
    _check(
        raw_f in {SandboxFlavor.STANDARD.value, SandboxFlavor.RISCV.value},
        f"bad flavor: {raw_f!r}",
    )
    flavor = SandboxFlavor.RISCV if raw_f == SandboxFlavor.RISCV.value else SandboxFlavor.STANDARD
    retained = RetainedImageMetadata(
        version=_clean(lbl.get(LABEL_VERSION)),
        revision=_clean(lbl.get(LABEL_REVISION)),
        wheel_source_fingerprint=_clean(lbl.get(LABEL_WHEEL_SOURCE_FINGERPRINT)),
        wheel_sha256=_clean(lbl.get(LABEL_WHEEL_SHA256)),
        runtime_base_contract=_clean(lbl.get(LABEL_RUNTIME_BASE_CONTRACT)),
        standard_substrate_contract=_clean(lbl.get(LABEL_STANDARD_SUBSTRATE_CONTRACT)),
        sandbox_flavor=flavor,
    )
    return ImageContractMetadata(metadata.image_id, IMAGE_SCHEMA, input_hash, parent, retained)


def decode_docker_image_contract(
    reference: str, document: object, *, layer: ImageLayer | None = None
) -> ImageContractMetadata:
    """Decode one raw ``docker image inspect`` document as a schema-1 image."""
    try:
        metadata = decode_image_metadata(reference, document)
    except BoundaryError as exc:
        raise ImageContractError(str(exc)) from exc
    return decode_image_contract(metadata, layer=layer)


def verify_image_contract(metadata: ImageMetadata, expected: LayerInputs) -> ImageContractMetadata:
    """Verify provenance labels, flavor, and expected wheel fingerprint match *expected*."""
    decoded = decode_image_contract(metadata, layer=expected.layer)
    _check(decoded.input_hash == compute_input_hash(expected), "input_hash mismatch")
    _check(
        decoded.parent == validate_parent_id(expected.layer, expected.parent_id), "parent mismatch"
    )
    _check(decoded.retained.sandbox_flavor is expected.flavor, "sandbox_flavor mismatch")
    if expected.wheel_source_fingerprint is not None:
        ok = decoded.retained.wheel_source_fingerprint == expected.wheel_source_fingerprint
        _check(ok, "wheel_source_fingerprint mismatch")
    return decoded


def untagged_build_flags(iidfile: Path) -> tuple[str, ...]:
    """Return ``docker build`` flags for untagged ``--iidfile`` staging."""
    return ("--iidfile", str(iidfile))


def read_iidfile(path: Path) -> str:
    """Read and validate the local Docker image ID written by ``--iidfile``."""
    try:
        raw = path.read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise ImageContractError(f"could not read iidfile {path}: {exc}") from exc
    _check(is_local_image_id(raw), f"malformed iidfile {path}: {raw!r}")
    return raw


def _resolve_parent_id(
    expected_inputs: LayerInputs, parent_tag: str | None, expected_parent_image_id: str | None
) -> str | None:
    if expected_inputs.layer is ImageLayer.RUNTIME_BASE:
        _check(
            parent_tag is None and expected_parent_image_id is None, "runtime-base forbids parent"
        )
        return None
    if parent_tag is None:
        _check(expected_parent_image_id is None, "expected_parent_image_id requires parent_tag")
        return None
    parent_ref = validate_parent_id(expected_inputs.layer, expected_inputs.parent_id)
    assert parent_ref is not None
    if parent_ref.kind is ParentIdKind.LOCAL_IMAGE_ID:
        if expected_parent_image_id is None:
            return parent_ref.canonical
        _check(expected_parent_image_id == parent_ref.canonical, "parent image ID mismatch")
        return expected_parent_image_id
    ok = expected_parent_image_id is not None and is_local_image_id(expected_parent_image_id)
    _check(ok, "registry parent requires local expected_parent_image_id")
    return expected_parent_image_id


def verify_staged_iidfile(
    iidfile: Path,
    *,
    managed_tag: str,
    expected_inputs: LayerInputs,
    inspect: Callable[[str], ImageMetadata | None],
    parent_tag: str | None = None,
    expected_parent_image_id: str | None = None,
) -> StagedLayer:
    """Verify an untagged ``--iidfile`` build output against *expected_inputs*."""
    resolved = _resolve_parent_id(expected_inputs, parent_tag, expected_parent_image_id)
    image_id = read_iidfile(iidfile)
    metadata = inspect(image_id)
    _check(metadata is not None, f"staged image missing on daemon: {image_id}")
    assert metadata is not None
    _check(metadata.image_id == image_id, f"inspected image_id mismatch: {metadata.image_id!r}")
    verify_image_contract(metadata, expected_inputs)
    return StagedLayer(managed_tag, image_id, expected_inputs, parent_tag, resolved)


def _reval_inputs(
    tag: str, current_inputs: Callable[[str], LayerInputs], expected: LayerInputs, label: str
) -> None:
    try:
        same = compute_input_hash(current_inputs(tag)) == compute_input_hash(expected)
    except ImageContractError as exc:
        raise StagedRevalidationError(f"{label} invalid for {tag}: {exc}") from exc
    _reval(same, f"{label} changed: {tag}")


def revalidate_staged_layers(
    staged: Sequence[StagedLayer],
    *,
    current_inputs: Callable[[str], LayerInputs],
    resolve_image_id: Callable[[str], str | None],
    reused: Sequence[ReusedLayer] = (),
) -> None:
    """Verify staged and reused layers have not drifted before mutating managed tags."""
    _reval(bool(staged), "staged layers must not be empty")
    reused_ids: dict[str, str] = {}
    for item in reused:
        _reval(
            item.managed_tag not in reused_ids and is_local_image_id(item.image_id),
            f"invalid or duplicate reused layer {item.managed_tag!r} ({item.image_id!r})",
        )
        _reval(
            resolve_image_id(item.managed_tag) == item.image_id,
            f"reused drifted: {item.managed_tag}",
        )
        _reval_inputs(item.managed_tag, current_inputs, item.expected_inputs, "reused inputs")
        reused_ids[item.managed_tag] = item.image_id
    staged_tags: set[str] = set()
    for item in staged:
        _reval(
            item.managed_tag not in staged_tags and item.managed_tag not in reused_ids,
            f"duplicate or overlapping staged tag: {item.managed_tag!r}",
        )
        staged_tags.add(item.managed_tag)
    seen: dict[str, str] = {}
    for item in staged:
        _revalidate_one(item, staged_tags, seen, reused_ids, current_inputs, resolve_image_id)
        seen[item.managed_tag] = item.image_id


def _revalidate_one(
    item: StagedLayer,
    staged_tags: set[str],
    seen: dict[str, str],
    reused_ids: dict[str, str],
    current_inputs: Callable[[str], LayerInputs],
    resolve_image_id: Callable[[str], str | None],
) -> None:
    _reval(is_local_image_id(item.image_id), f"invalid staged id: {item.image_id!r}")
    try:
        expected_parent = _resolve_parent_id(
            item.expected_inputs, item.parent_tag, item.expected_parent_image_id
        )
    except ImageContractError as exc:
        raise StagedRevalidationError(str(exc)) from exc
    _reval_inputs(item.managed_tag, current_inputs, item.expected_inputs, "staged inputs")
    if item.parent_tag is not None:
        if item.parent_tag in staged_tags:
            _reval(
                item.parent_tag in seen,
                f"parent {item.parent_tag} must precede {item.managed_tag}",
            )
            actual = seen[item.parent_tag]
        elif item.parent_tag in reused_ids:
            actual = reused_ids[item.parent_tag]
        else:
            actual = resolve_image_id(item.parent_tag)
        _reval(actual == expected_parent, f"parent drifted: {item.parent_tag}")
    _reval(resolve_image_id(item.image_id) == item.image_id, f"staged missing: {item.image_id}")


def adopt_staged_layers(
    staged: Sequence[StagedLayer],
    *,
    docker: TagAdoptionPort,
    current_inputs: Callable[[str], LayerInputs],
    reused: Sequence[ReusedLayer] = (),
) -> AdoptionResult:
    """Revalidate, then adopt managed tags in dependency order with rollback on failure."""
    revalidate_staged_layers(
        staged, current_inputs=current_inputs, resolve_image_id=docker.image_id, reused=reused
    )
    prior_tags = tuple((item.managed_tag, docker.image_id(item.managed_tag)) for item in staged)
    touched: list[tuple[str, str | None]] = []
    try:
        for item, (_, prior_id) in zip(staged, prior_tags, strict=True):
            touched.append((item.managed_tag, prior_id))
            docker.tag(item.image_id, item.managed_tag)
            _check(
                docker.image_id(item.managed_tag) == item.image_id,
                f"verify failed: {item.managed_tag}",
            )
    except BaseException as exc:
        failures: list[str] = []
        for tag, prior_id in reversed(touched):
            try:
                if prior_id is not None:
                    docker.tag(prior_id, tag)
                elif docker.image_id(tag) is not None:
                    docker.remove_tag(tag)
            except Exception as rb_exc:  # noqa: BLE001 -- finish restoring remaining tags
                failures.append(f"{tag}: {rb_exc}")
        if failures:
            raise TagAdoptionRollbackError("rollback failed: " + "; ".join(failures)) from exc
        raise
    return AdoptionResult(tuple((item.managed_tag, item.image_id) for item in staged), prior_tags)


def _is_live_tag(reference: str) -> bool:
    if "@" in reference or any(ch.isspace() for ch in reference):
        return False
    repo, sep, tag = reference.rpartition(":")
    return bool(sep and repo and tag and "/" not in tag and "<none>" not in (repo, tag))


def is_project_managed_tag(project_identity: str, reference: str) -> bool:
    """Whether *reference* belongs to *project_identity*'s managed tag family."""
    if not _is_live_tag(reference):
        return False
    repo = reference.rpartition(":")[0]
    family = project_image_name_for_identity(project_identity)
    return repo == family or repo.startswith(f"{family}-")


def classify_configured_image(configured: str | None, *, project_identity: str) -> OwnershipKind:
    """Classify ``[sandbox].image`` as Booley-managed or externally managed."""
    norm = configured.strip() if isinstance(configured, str) else ""
    managed = (
        not norm
        or norm in SHIPPED_MANAGED_IMAGES
        or norm == project_image_name_for_identity(project_identity)
    )
    return OwnershipKind.MANAGED if managed else OwnershipKind.EXTERNAL


def plan_project_purge(
    project_identity: str,
    inventory: Sequence[ImageInventoryEntry],
    *,
    in_use_image_ids: AbstractSet[str],
    owned_state_volumes: AbstractSet[str] = frozenset(),
    state_volumes: Mapping[str, bool] | None = None,
) -> ProjectPurgePlan:
    """Plan managed-tag-only image cleanup and owned state-volume cleanup."""
    tagged_ids = {e.image_id for e in inventory if _is_live_tag(e.reference)}
    foreign_ids = {
        e.image_id
        for e in inventory
        if _is_live_tag(e.reference) and not is_project_managed_tag(project_identity, e.reference)
    }
    removable: list[ImageInventoryEntry] = []
    retained: list[str] = []
    dangling: set[str] = set()
    for e in inventory:
        if not _is_live_tag(e.reference):
            if e.image_id not in tagged_ids:
                dangling.add(e.image_id)
        elif is_project_managed_tag(project_identity, e.reference):
            if e.image_id in in_use_image_ids:
                retained.append(e.reference)
            else:
                removable.append(e)
    removable.sort(key=lambda item: (-item.layer_count, item.reference))
    vols = state_volumes or {}
    rem_vols = sorted(v for v, used in vols.items() if v in owned_state_volumes and not used)
    keep_vols = sorted(v for v, used in vols.items() if v in owned_state_volumes and used)
    return ProjectPurgePlan(
        removable_tags=tuple(item.reference for item in removable),
        retained_in_use_tags=tuple(sorted(retained)),
        shared_image_ids=tuple(
            sorted({i.image_id for i in removable if i.image_id in foreign_ids})
        ),
        ignored_dangling_ids=tuple(sorted(dangling)),
        removable_volumes=tuple(rem_vols),
        retained_in_use_volumes=tuple(keep_vols),
    )


_WHEEL_OVERLAY_CONTEXT_PATHS = (
    ".github/scripts/validate_installed_artifact.py",
    "crates/bwave/Cargo.toml",
    "crates/bwave/Cargo.lock",
    "crates/bwave/src",
    "crates/bwave/schema",
    "crates/bwave/docs",
    "crates/bwave/vendor",
)
_PACKAGE_DATA_PREFIX = "src/booley/data/"
_SHIPPED_LAYER_RECIPES: Mapping[ImageLayer, tuple[str, SandboxFlavor, tuple[str, ...]]] = {
    ImageLayer.RUNTIME_BASE: (
        "src/booley/data/docker/Dockerfile.base",
        SandboxFlavor.STANDARD,
        (),
    ),
    ImageLayer.STANDARD_SUBSTRATE: (
        "src/booley/data/docker/Dockerfile.substrate",
        SandboxFlavor.STANDARD,
        ("src/booley/data/edalize/verible.py",),
    ),
    ImageLayer.RISCV_SUBSTRATE: (
        "src/booley/data/docker/Dockerfile.riscv",
        SandboxFlavor.RISCV,
        (),
    ),
    ImageLayer.WHEEL_OVERLAY: (
        "src/booley/data/docker/Dockerfile.wheel",
        SandboxFlavor.STANDARD,
        _WHEEL_OVERLAY_CONTEXT_PATHS,
    ),
}


def _checked_repo_path(
    repo: Path, resolved_root: Path, relative: str
) -> tuple[str, Path, os.stat_result]:
    key = _context_key(relative)
    current = repo
    try:
        st = repo.lstat()
        for part in PurePosixPath(key).parts:
            current = current / part
            st = current.lstat()
            _check(not _is_link_or_junction(st), f"symlink or junction not allowed: {current}")
        _check(
            current.resolve(strict=True).is_relative_to(resolved_root), f"escapes root: {current}"
        )
    except OSError as exc:
        raise ImageContractError(f"repo path error ({key}): {exc}") from exc
    return key, current, st


def _repo_file_digest(repo: Path, resolved_root: Path, relative: str) -> str:
    key, path, st = _checked_repo_path(repo, resolved_root, relative)
    _check(stat.S_ISREG(st.st_mode), f"non-regular entry not allowed: {path}")
    try:
        return file_sha256(path)
    except OSError as exc:
        raise ImageContractError(f"repo file error ({key}): {exc}") from exc


def _repo_path_digests(
    repo: Path, resolved_root: Path, relative_paths: Sequence[str]
) -> dict[str, str]:
    digests: dict[str, str] = {}
    for relative in relative_paths:
        key, path, st = _checked_repo_path(repo, resolved_root, relative)
        try:
            if stat.S_ISDIR(st.st_mode):
                _walk_context_dir(path, repo, resolved_root, digests)
            else:
                _check(stat.S_ISREG(st.st_mode), f"non-regular entry not allowed: {path}")
                digests[key] = file_sha256(path)
        except OSError as exc:
            raise ImageContractError(f"repo path error ({key}): {exc}") from exc
    return dict(sorted(digests.items()))


def _runtime_base_context_digests(repo: Path, resolved_root: Path) -> dict[str, str]:
    from booley.runtime.images import docker_base_contract

    _, manifest_path, manifest_st = _checked_repo_path(
        repo, resolved_root, docker_base_contract.DEFAULT_MANIFEST
    )
    _check(stat.S_ISREG(manifest_st.st_mode), f"non-regular entry not allowed: {manifest_path}")
    digests: dict[str, str] = {}
    seen = False
    try:
        for raw_line in manifest_path.read_text(encoding="utf-8").splitlines():
            rel_line = raw_line.strip()
            if not rel_line or rel_line.startswith("#"):
                continue
            rel, path, st = _checked_repo_path(repo, resolved_root, rel_line)
            _check(stat.S_ISREG(st.st_mode), f"non-regular entry not allowed: {path}")
            seen = True
            if rel != "src/booley/data/docker/Dockerfile.base":
                payload = docker_base_contract.contract_contents(rel, path.read_bytes())
                digests[rel] = hashlib.sha256(payload).hexdigest()
    except (OSError, ValueError) as exc:
        raise ImageContractError(f"stable-base inputs error: {exc}") from exc
    _check(seen, "stable-base input manifest is empty")
    return dict(sorted(digests.items()))


def _validate_shipped_tooling_pins(
    layer: ImageLayer, tooling_pins: Mapping[str, str]
) -> dict[str, str]:
    if not tooling_pins:
        return {}
    _check(layer is ImageLayer.RISCV_SUBSTRATE, f"{layer.value} forbids tooling_pins")
    for key, value in tooling_pins.items():
        _check(key == "riscv-tooling", f"unsupported tooling pin for {layer.value}: {key!r}")
        _check(
            parse_parent_id(value).kind is ParentIdKind.REGISTRY_DIGEST,
            f"riscv-tooling pin must be a canonical registry digest: {value!r}",
        )
    return dict(sorted(tooling_pins.items()))


def _resolved_repo(repo: Path) -> Path:
    try:
        st = repo.lstat()
        _check(not _is_link_or_junction(st) and stat.S_ISDIR(st.st_mode), f"invalid repo: {repo}")
        return repo.resolve(strict=True)
    except OSError as exc:
        raise ImageContractError(f"invalid repo path {repo}: {exc}") from exc


def packaged_layer_inputs(data_dir: Path, layer: ImageLayer, *, parent_id: str) -> LayerInputs:
    """Build the inputs of a shipped substrate from installed package data.

    *data_dir* is the ``booley/data`` directory. Context digests are keyed by repository
    path, so the hash equals ``repo_layer_inputs`` on a checkout of the same bytes.
    """
    if layer not in {ImageLayer.STANDARD_SUBSTRATE, ImageLayer.RISCV_SUBSTRATE}:
        raise ImageContractError(f"unsupported packaged layer: {layer.value}")
    resolved = _resolved_repo(data_dir)
    dockerfile_rel, flavor, context_paths = _SHIPPED_LAYER_RECIPES[layer]
    strip = len(_PACKAGE_DATA_PREFIX)
    found = _repo_path_digests(data_dir, resolved, [path[strip:] for path in context_paths])
    inputs = LayerInputs(
        layer=layer,
        flavor=flavor,
        dockerfile_sha256=_repo_file_digest(data_dir, resolved, dockerfile_rel[strip:]),
        context_file_digests={_PACKAGE_DATA_PREFIX + key: digest for key, digest in found.items()},
        parent_id=parent_id,
    )
    compute_input_hash(inputs)
    return inputs


def repo_layer_inputs(
    repo: Path,
    layer: ImageLayer,
    *,
    flavor: SandboxFlavor | None = None,
    parent_id: str | None = None,
    wheel_source_fingerprint: str | None = None,
    tooling_pins: Mapping[str, str] | None = None,
) -> LayerInputs:
    """Build canonical schema-1 ``LayerInputs`` for one shipped Sandbox Image layer."""
    resolved_root = _resolved_repo(repo)
    spec = _SHIPPED_LAYER_RECIPES.get(layer)
    if spec is None:
        raise ImageContractError(f"unsupported shipped layer: {layer.value}")
    dockerfile_rel, default_flavor, context_paths = spec
    pins = _validate_shipped_tooling_pins(layer, tooling_pins or {})
    ctx = (
        _runtime_base_context_digests(repo, resolved_root)
        if layer is ImageLayer.RUNTIME_BASE
        else _repo_path_digests(repo, resolved_root, context_paths)
    )
    inputs = LayerInputs(
        layer=layer,
        flavor=flavor or default_flavor,
        dockerfile_sha256=_repo_file_digest(repo, resolved_root, dockerfile_rel),
        context_file_digests=ctx,
        parent_id=parent_id,
        tooling_pins=pins,
        wheel_source_fingerprint=wheel_source_fingerprint,
    )
    compute_input_hash(inputs)
    return inputs


def _parse_tooling_pins(raw: Sequence[str]) -> dict[str, str]:
    pins: dict[str, str] = {}
    for item in raw:
        key, sep, value = item.partition("=")
        ok = bool(sep and key and value) and key == key.strip() and value == value.strip()
        _check(ok and key not in pins, f"invalid or duplicate --tooling-pin: {item!r}")
        pins[key] = value
    return pins


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint printing the canonical schema-1 ``io.booley.image.input-hash``."""
    parser = argparse.ArgumentParser(description="Compute schema-1 Sandbox Image input hash.")
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument(
        "--layer", choices=tuple(item.value for item in _SHIPPED_LAYER_RECIPES), required=True
    )
    parser.add_argument("--flavor", choices=tuple(item.value for item in SandboxFlavor))
    parser.add_argument("--parent-id")
    parser.add_argument("--wheel-source-fingerprint")
    parser.add_argument("--tooling-pin", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        inputs = repo_layer_inputs(
            args.repo,
            ImageLayer(args.layer),
            flavor=SandboxFlavor(args.flavor) if args.flavor else None,
            parent_id=args.parent_id,
            wheel_source_fingerprint=args.wheel_source_fingerprint,
            tooling_pins=_parse_tooling_pins(args.tooling_pin),
        )
        print(compute_input_hash(inputs))
    except ImageContractError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
