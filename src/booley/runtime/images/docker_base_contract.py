#!/usr/bin/env python3
"""Fingerprint every declared input to the published runtime base image."""

from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, TypeVar

from booley.core import docker_cli
from booley.core.boundary import BoundaryError, is_str_list
from booley.runtime.images.image_provenance import LABEL_RUNTIME_BASE_CONTRACT

DEFAULT_MANIFEST = "src/booley/data/docker/stable-base-inputs.txt"
CONTRACT_TAG_PREFIX = "contract-"
# The base image installs only ``[project].dependencies`` from this file, so
# only that export contributes to the contract (#2553).
PROJECT_METADATA = "pyproject.toml"
# These registry and image calls are unbounded (the CI job timeout bounds them),
# so _docker ignores the timeout that docker_cli.Runner passes.
_CI_TIMEOUT = 0
_T = TypeVar("_T")
_DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")
# OCI tags cap at 128 characters; CONTRACT_TAG_PREFIX uses 9 of them.
_TAG_VALUE_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,119}")
_IMAGE_INDEX_MEDIA_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
_IMAGE_MANIFEST_MEDIA_TYPES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}
_IMAGE_CONFIG_MEDIA_TYPES = {
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
}


def _repo_file(repo: Path, relative: str, purpose: str) -> Path:
    """Resolve a declared repository file without permitting path escapes."""
    pure = PurePosixPath(relative)
    if pure.is_absolute() or ".." in pure.parts:
        raise ValueError(f"unsafe {purpose}: {relative}")
    unresolved = repo.joinpath(*pure.parts)
    try:
        path = unresolved.resolve(strict=True)
    except OSError as error:
        raise ValueError(f"missing {purpose}: {relative}") from error
    if not path.is_relative_to(repo) or unresolved.is_symlink():
        raise ValueError(f"unsafe {purpose}: {relative}")
    if not path.is_file():
        raise ValueError(f"missing {purpose}: {relative}")
    return path


def input_paths(repo: Path, manifest: str = DEFAULT_MANIFEST) -> tuple[Path, ...]:
    repo = repo.resolve()
    manifest_path = _repo_file(repo, manifest, "stable-base manifest")
    paths: list[Path] = []
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        relative = line.strip()
        if not relative or relative.startswith("#"):
            continue
        paths.append(_repo_file(repo, relative, "stable-base input"))
    if not paths:
        raise ValueError("stable-base input manifest is empty")
    return tuple(paths)


def stable_base_inputs(repo: Path, manifest: str = DEFAULT_MANIFEST) -> tuple[str, ...]:
    repo = repo.resolve()
    return tuple(path.relative_to(repo).as_posix() for path in input_paths(repo, manifest))


def contract_contents(relative: str, contents: bytes) -> bytes:
    """Return the bytes an input contributes to the contract.

    ``pyproject.toml`` contributes its exported runtime requirements, the same
    text the base image build installs. Every other input contributes whole.
    Raises ``ValueError`` when the project metadata cannot be exported.
    """
    if relative != PROJECT_METADATA:
        return contents
    # Imported lazily: most importers of this module never fingerprint inputs.
    from booley.data.docker.export_project_dependencies import project_dependency_requirements

    return project_dependency_requirements(contents.decode("utf-8")).encode("utf-8")


def contract(repo: Path, manifest: str = DEFAULT_MANIFEST) -> str:
    repo = repo.resolve()
    digest = hashlib.sha256()
    for path in input_paths(repo, manifest):
        relative = path.relative_to(repo).as_posix().encode()
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        contents = contract_contents(path.relative_to(repo).as_posix(), path.read_bytes())
        digest.update(len(contents).to_bytes(8, "big"))
        digest.update(contents)
    return digest.hexdigest()


def contract_tag(expected_contract: str) -> str:
    """Return the registry tag naming *expected_contract*."""
    if _TAG_VALUE_PATTERN.fullmatch(expected_contract) is None:
        raise ValueError(f"invalid contract tag value: {expected_contract!r}")
    return f"{CONTRACT_TAG_PREFIX}{expected_contract}"


def contract_reference(reference: str, expected_contract: str) -> str:
    """Return *reference*'s repository tagged with ``:contract-<expected_contract>``."""
    if "@" in reference:
        raise ValueError(
            f"contract-tag lookup requires a tag reference, not a digest: {reference}"
        )
    return f"{_repository(reference)}:{contract_tag(expected_contract)}"


def _is_missing_tag(reference: str, stderr: str) -> bool:
    """Return whether *stderr* is buildx's exact report of a missing tag."""
    return stderr.strip() == f"ERROR: {reference}: not found"


def _resolve_candidates(
    reference: str, expected_contract: str, *, try_contract_tag: bool
) -> tuple[str, ...]:
    if not try_contract_tag:
        return (reference,)
    tagged = contract_reference(reference, expected_contract)
    return (tagged,) if tagged == reference else (tagged, reference)


def _resolve_candidates_remote(candidates: tuple[str, ...], expected_contract: str) -> str:
    expected_labels = {LABEL_RUNTIME_BASE_CONTRACT: expected_contract}
    *fallbacks, final = candidates
    for candidate in fallbacks:
        try:
            return resolve_labeled_image_remote(candidate, expected_labels).digest_reference
        except subprocess.CalledProcessError as error:
            if not _is_missing_tag(candidate, str(error.stderr or "")):
                raise
    return resolve_labeled_image_remote(final, expected_labels).digest_reference


def publish_needed(
    reference: str, expected_contract: str, *, try_contract_tag: bool = False
) -> bool:
    """Return whether the base image published at ``reference`` must be rebuilt.

    The published image is current only when it resolves and carries
    ``expected_contract``. Any resolution failure (label mismatch, missing tag,
    registry error) means rebuild. Invalid caller arguments still raise
    ``ValueError``.
    """
    candidates = _resolve_candidates(
        reference, expected_contract, try_contract_tag=try_contract_tag
    )
    try:
        _resolve_candidates_remote(candidates, expected_contract)
    except (ValueError, subprocess.SubprocessError):
        return True
    return False


def _repository(reference: str) -> str:
    repository = reference.rsplit("@", 1)[0]
    last_slash = repository.rfind("/")
    last_colon = repository.rfind(":")
    return repository[:last_colon] if last_colon > last_slash else repository


def _require_digest(value: object, purpose: str) -> str:
    if not isinstance(value, str) or _DIGEST_PATTERN.fullmatch(value) is None:
        raise ValueError(f"invalid {purpose} digest")
    return value


def _require_schema_v2(document: dict, purpose: str) -> None:
    if document.get("schemaVersion") != 2:
        raise ValueError(f"{purpose} requires schema version 2")


def _docker(args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:  # noqa: ARG001 — docker_cli.Runner signature; calls are unbounded (see _CI_TIMEOUT)
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=False)


def _checked(read: Callable[[], _T], invalid: str) -> _T:
    """Run *read*, raising ``CalledProcessError`` or ``ValueError(invalid)`` on its failure."""
    try:
        return read()
    except docker_cli.InspectError as error:
        failed = error.result
        if failed is None:
            raise ValueError(invalid) from error
        raise subprocess.CalledProcessError(
            failed.returncode, failed.args, failed.stdout, failed.stderr
        ) from error


def _remote_document(reference: str, field: str) -> dict[str, Any]:
    template = f"{{{{json .{field}}}}}"
    return _checked(
        lambda: docker_cli.inspect_registry_image(
            _docker, reference, timeout=_CI_TIMEOUT, template=template
        ),
        f"invalid remote {field} response for {reference}",
    )


def _remote_raw_manifest(reference: str) -> dict[str, Any]:
    return _checked(
        lambda: docker_cli.inspect_registry_image(_docker, reference, timeout=_CI_TIMEOUT),
        f"invalid remote raw manifest for {reference}",
    )


def _linux_amd64_descriptor(index: dict, reference: str) -> dict:
    manifests = index.get("manifests")
    if not isinstance(manifests, list):
        raise ValueError(f"invalid OCI image index for {reference}")
    candidates = []
    for descriptor in manifests:
        if not isinstance(descriptor, dict):
            raise ValueError(f"invalid OCI image index for {reference}")
        annotations = descriptor.get("annotations", {})
        if isinstance(annotations, dict) and annotations.get("vnd.docker.reference.type") == (
            "attestation-manifest"
        ):
            continue
        platform = descriptor.get("platform")
        if (
            isinstance(platform, dict)
            and platform.get("os") == "linux"
            and platform.get("architecture") == "amd64"
        ):
            if descriptor.get("mediaType") not in _IMAGE_MANIFEST_MEDIA_TYPES:
                raise ValueError(
                    f"Linux/AMD64 descriptor is not an image manifest for {reference}"
                )
            candidates.append(descriptor)
    if len(candidates) != 1:
        raise ValueError(f"expected one Linux/AMD64 image in OCI index for {reference}")
    return candidates[0]


def _verify_remote_image_config(
    image: dict, expected_labels: Mapping[str, str], reference: str
) -> None:
    if image.get("os") != "linux" or image.get("architecture") != "amd64":
        raise ValueError(f"remote image configuration is not Linux/AMD64: {reference}")
    config = image.get("config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    for name, expected in expected_labels.items():
        label = labels.get(name) if isinstance(labels, dict) else None
        if label != expected:
            raise ValueError(
                f"{name} label mismatch: expected {expected}, image has {label or '<none>'}"
            )


def _is_attestation_manifest(manifest: dict) -> bool:
    annotations = manifest.get("annotations")
    reference_type = (
        annotations.get("vnd.docker.reference.type") if isinstance(annotations, dict) else None
    )
    return manifest.get("artifactType") is not None or reference_type == "attestation-manifest"


@dataclass(frozen=True)
class RemoteImage:
    """A label-verified registry image.

    ``digest_reference`` pins the tag's top-level index or manifest.
    ``platform_manifest`` is the Linux/AMD64 image manifest digest Docker pulls;
    two references with equal ``platform_manifest`` run identical bytes even
    when their indexes differ (for example, by an index annotation).
    """

    digest_reference: str
    platform_manifest: str


def resolve_image_remote(
    reference: str, expected_contract: str, *, try_contract_tag: bool = False
) -> str:
    """Resolve and validate a stable-base registry image without pulling its layers."""
    candidates = _resolve_candidates(
        reference, expected_contract, try_contract_tag=try_contract_tag
    )
    return _resolve_candidates_remote(candidates, expected_contract)


def resolve_labeled_image_remote(
    reference: str, expected_labels: Mapping[str, str]
) -> RemoteImage:
    """Resolve a Linux/AMD64 registry image and verify its labels.

    Reads only manifests and the image configuration, never layers. Raises
    ``ValueError`` when the image is malformed or any expected label differs,
    and ``subprocess.CalledProcessError`` when the registry lookup fails.
    """
    if not expected_labels:
        raise ValueError("at least one expected label is required")
    repository = _repository(reference)
    top = _remote_document(reference, "Manifest")
    if "schemaVersion" in top:
        _require_schema_v2(top, f"OCI index or image manifest for {reference}")
    top_digest = _require_digest(top.get("digest"), "OCI index or image manifest")
    media_type = top.get("mediaType")
    if media_type in _IMAGE_INDEX_MEDIA_TYPES:
        descriptor = _linux_amd64_descriptor(top, reference)
        image_digest = _require_digest(descriptor.get("digest"), "Linux/AMD64 image manifest")
        image_reference = f"{repository}@{image_digest}"
    elif media_type in _IMAGE_MANIFEST_MEDIA_TYPES:
        image_digest = top_digest
        image_reference = f"{repository}@{image_digest}"
    else:
        raise ValueError(f"unsupported OCI media type for {reference}: {media_type}")
    manifest = _remote_raw_manifest(image_reference)
    _require_schema_v2(manifest, f"image manifest for {image_reference}")
    if manifest.get("mediaType") not in _IMAGE_MANIFEST_MEDIA_TYPES:
        raise ValueError(f"selected descriptor is not an image manifest: {image_reference}")
    if _is_attestation_manifest(manifest):
        raise ValueError(f"selected manifest is an attestation: {image_reference}")
    config = manifest.get("config")
    if not isinstance(config, dict) or config.get("mediaType") not in _IMAGE_CONFIG_MEDIA_TYPES:
        raise ValueError(f"invalid image configuration descriptor: {image_reference}")
    _require_digest(config.get("digest"), "image configuration")
    image = _remote_document(image_reference, "Image")
    _verify_remote_image_config(image, expected_labels, image_reference)
    return RemoteImage(f"{repository}@{top_digest}", image_digest)


def _digest_list(value: object, *, field: str) -> list[str]:
    if not is_str_list(value) or not value:
        raise BoundaryError(f"{field} must be a non-empty list of strings, got {value!r}")
    return value


def _pulled_repo_digests(reference: str) -> list[str]:
    return _checked(
        lambda: docker_cli.inspect_value(
            _docker,
            "image",
            reference,
            timeout=_CI_TIMEOUT,
            template="{{ json .RepoDigests }}",
            require=_digest_list,
        ),
        f"invalid Docker RepoDigests response for {reference}",
    )


def _pulled_contract_label(reference: str) -> str | None:
    return _checked(
        lambda: docker_cli.inspect_label(
            _docker, "image", reference, LABEL_RUNTIME_BASE_CONTRACT, timeout=_CI_TIMEOUT
        ),
        f"invalid {LABEL_RUNTIME_BASE_CONTRACT} label response for {reference}",
    )


def resolve_image_pull(reference: str, expected_contract: str) -> str:
    """Resolve and validate an image by pulling it into the Docker daemon."""
    subprocess.run(["docker", "pull", reference], check=True)
    digests = _pulled_repo_digests(reference)
    repository = _repository(reference)
    digest_pattern = re.compile(rf"{re.escape(repository)}@sha256:[0-9a-f]{{64}}")
    immutable = next((value for value in digests if digest_pattern.fullmatch(value)), None)
    if immutable is None:
        raise ValueError(f"image did not resolve to an immutable digest: {reference}")
    label = _pulled_contract_label(immutable)
    if label != expected_contract:
        raise ValueError(
            f"stable-base contract mismatch: expected {expected_contract}, image has {label or '<none>'}"
        )
    return immutable


def resolve_image(reference: str, expected_contract: str) -> str:
    """Shadow-compare remote metadata resolution with the pull-based result."""
    remote = resolve_image_remote(reference, expected_contract)
    pulled = resolve_image_pull(reference, expected_contract)
    if remote != pulled:
        raise ValueError(
            f"remote and pull resolvers disagree for {reference}: remote {remote}, pull {pulled}"
        )
    return remote


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--manifest", default=DEFAULT_MANIFEST)
    parser.add_argument("--github-output", type=Path)
    exclusive = parser.add_mutually_exclusive_group()
    exclusive.add_argument("--resolve-image")
    exclusive.add_argument(
        "--publish-decision",
        metavar="REFERENCE",
        help="write publish=true|false: whether REFERENCE lacks this contract",
    )
    parser.add_argument("--resolver", choices=("shadow", "remote", "pull"), default="shadow")
    parser.add_argument(
        "--try-contract-tag",
        action="store_true",
        help="probe :contract-<hash> before the given tag reference",
    )
    return parser.parse_args()


def _validate_try_contract_tag(args: argparse.Namespace) -> None:
    if not args.try_contract_tag:
        return
    if not args.resolve_image and not args.publish_decision:
        raise ValueError("--try-contract-tag requires --resolve-image or --publish-decision")
    if args.resolve_image and args.resolver != "remote":
        raise ValueError("--try-contract-tag with --resolve-image requires --resolver remote")


def _resolve_cli_image(args: argparse.Namespace, expected_contract: str) -> str:
    if args.resolver == "remote":
        return resolve_image_remote(
            args.resolve_image, expected_contract, try_contract_tag=args.try_contract_tag
        )
    resolvers = {"shadow": resolve_image, "pull": resolve_image_pull}
    return resolvers[args.resolver](args.resolve_image, expected_contract)


def main() -> int:
    args = _parse_args()
    try:
        _validate_try_contract_tag(args)
        value = contract(args.repo.resolve(), args.manifest)
        image = _resolve_cli_image(args, value) if args.resolve_image else None
        publish = (
            publish_needed(args.publish_decision, value, try_contract_tag=args.try_contract_tag)
            if args.publish_decision
            else None
        )
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        detail = (
            str(error.stderr).strip()
            if isinstance(error, subprocess.CalledProcessError) and error.stderr
            else ""
        )
        print(f"error: {detail or error}", file=sys.stderr)
        return 2
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as stream:
            print(f"contract={value}", file=stream)
            if image:
                print(f"image={image}", file=stream)
            if publish is not None:
                print(f"publish={str(publish).lower()}", file=stream)
    if publish is not None:
        print(f"publish={str(publish).lower()}")
        return 0
    print(image or value)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
