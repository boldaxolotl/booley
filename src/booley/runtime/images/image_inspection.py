"""Image metadata inspection and issued-image identity comparison."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from booley.core.boundary import BoundaryError, require_dict
from booley.runtime import host_docker
from booley.runtime.images import image_contract, image_identity, project_image
from booley.runtime.images.image_identity import Comparison, ImageMetadata, Status
from booley.runtime.images.image_provenance import is_local_image_id

_METADATA_TIMEOUT = 15


def inspect_image_metadata(reference: str, *, executable: str = "docker") -> ImageMetadata | None:
    """Return the full metadata of exactly *reference*, or ``None`` when it does not exist.

    Same contract as :func:`booley.runtime.host_docker.image_id`: only "no such image"
    is absent. Failures to run Docker and malformed output raise
    :class:`booley.runtime.host_docker.ImageInspectError`.
    """
    record: dict[str, Any] | None = host_docker.inspect_image(
        reference,
        "{{json .}}",
        require_dict,
        invalid="invalid metadata",
        timeout=_METADATA_TIMEOUT,
        executable=executable,
    )
    if record is None:
        return None
    try:
        return image_identity.decode_image_metadata(reference, [record])
    except BoundaryError as exc:
        raise host_docker.ImageInspectError(
            f"cannot inspect Docker image {reference!r}: invalid metadata: {exc}"
        ) from exc


def compare_issued_build(image: str, *, executable: str = "docker") -> Comparison:
    """Compare one exact issued image with the canonical host installation."""
    expected = image_identity.current_host_build_identity()
    try:
        observed = inspect_image_metadata(image, executable=executable)
    except host_docker.ImageInspectError as exc:
        return Comparison(Status.UNKNOWN, str(exc))
    if expected is None or observed is None:
        return Comparison(Status.UNKNOWN)
    return image_identity.compare_build_identity(expected, image_identity.build_identity(observed))


def compare_issued_image(
    spec_image: str, configured: str, *, project_root: Path, executable: str = "docker"
) -> Comparison:
    """Compare issued selection using managed provenance or external exact IDs."""
    if not is_local_image_id(spec_image):
        return Comparison(Status.MISMATCH)
    if project_image.is_managed_sandbox_image(project_root, configured):
        return compare_issued_selection(spec_image, configured, executable=executable)
    return compare_issued_reference(spec_image, configured, executable=executable)


def compare_issued_selection(
    issued_reference: str, configured_reference: str, *, executable: str = "docker"
) -> Comparison:
    """Inspect and compare issued/configured selection without mutation."""

    def inspect(reference: str) -> ImageMetadata | None:
        return inspect_image_metadata(reference, executable=executable)

    try:
        return image_contract.compare_logical_selection(
            issued_reference, configured_reference, inspect
        )
    except host_docker.ImageInspectError as exc:
        return Comparison(Status.UNKNOWN, str(exc))


def compare_issued_reference(
    issued_reference: str, configured_reference: str, *, executable: str = "docker"
) -> Comparison:
    """Compare exact IDs when no trusted logical provenance contract exists."""
    try:
        issued = inspect_image_metadata(issued_reference, executable=executable)
        configured = inspect_image_metadata(configured_reference, executable=executable)
    except host_docker.ImageInspectError as exc:
        return Comparison(Status.UNKNOWN, str(exc))
    if issued is None or configured is None:
        return Comparison(Status.UNKNOWN)
    status = Status.MATCH if issued.image_id == configured.image_id else Status.MISMATCH
    return Comparison(status)
