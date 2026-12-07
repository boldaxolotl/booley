"""Public facade for Booley's Sandbox Image lifecycle, inspection, and build subsystem."""

from __future__ import annotations

from typing import TYPE_CHECKING

from booley.runtime.images import image_inspection, project_image
from booley.runtime.images._capacity import (
    HEAVY_BUILD_REQUIRED_GIB,
    RISCV_BUILD_REQUIRED_GIB,
    STANDARD_BUILD_REQUIRED_GIB,
    THIN_OVERLAY_REQUIRED_GIB,
    DockerCapacityError,
    ensure_docker_build_capacity,
)
from booley.runtime.images.build_execution import (
    ImageBuildReporter,
    host_required_capacity_gib,
    plan_project,
    reconcile_host,
    reconcile_project,
    remote_tag,
    wheel_build_environment_error,
)
from booley.runtime.images.build_stamp import (
    development_wheel_build_stamp,
    embedded_wheel_source_fingerprint,
    resolve_build_commit,
    validate_development_wheel_inputs,
)
from booley.runtime.images.image_identity import Status as IdentityStatus
from booley.runtime.images.image_lifecycle import (
    TAG_RETAINED,
    Diagnostic,
    ImageLifecycleError,
    ImageReference,
    ImageRole,
    Intent,
    LifecyclePlan,
    LifecycleResult,
    OwnedImages,
    PlanAction,
    ProjectImageScope,
    Status,
    baked_project_requirements,
    cleanup_owned_images,
    is_externally_managed,
    sweep_absent_owned_images,
)
from booley.runtime.images.image_provenance import ImageProvenanceError, is_local_image_id
from booley.runtime.images.project_image import (
    DockerImageError,
    NativeDependencyRequest,
    base_image_packages,
    curated_overrides,
    inspect_native_dependencies,
)

if TYPE_CHECKING:
    from pathlib import Path

    from booley.runtime.images.image_identity import Comparison
    from booley.runtime.images.project_image import HostMemory


def probe_docker_host_memory(image: str) -> HostMemory:
    """Read the Docker host's memory and swap with a short probe container of *image*."""
    return project_image.probe_docker_host_memory(image)


def project_data_alias_capable(image_id: str) -> bool:
    """Return whether *image_id* supports the project data alias."""
    return project_image.project_data_alias_capable(image_id)


def compare_issued_build(image: str, *, executable: str = "docker") -> Comparison:
    """Compare one exact issued image with the canonical host installation."""
    return image_inspection.compare_issued_build(image, executable=executable)


def compare_issued_image(
    spec_image: str, configured: str, *, project_root: Path, executable: str = "docker"
) -> Comparison:
    """Compare issued selection using managed provenance or external exact IDs."""
    return image_inspection.compare_issued_image(
        spec_image, configured, project_root=project_root, executable=executable
    )


__all__ = [
    "HEAVY_BUILD_REQUIRED_GIB",
    "RISCV_BUILD_REQUIRED_GIB",
    "STANDARD_BUILD_REQUIRED_GIB",
    "TAG_RETAINED",
    "THIN_OVERLAY_REQUIRED_GIB",
    "Diagnostic",
    "DockerCapacityError",
    "DockerImageError",
    "IdentityStatus",
    "ImageBuildReporter",
    "ImageLifecycleError",
    "ImageProvenanceError",
    "ImageReference",
    "ImageRole",
    "Intent",
    "LifecyclePlan",
    "LifecycleResult",
    "NativeDependencyRequest",
    "OwnedImages",
    "PlanAction",
    "ProjectImageScope",
    "Status",
    "baked_project_requirements",
    "base_image_packages",
    "cleanup_owned_images",
    "compare_issued_build",
    "compare_issued_image",
    "curated_overrides",
    "development_wheel_build_stamp",
    "embedded_wheel_source_fingerprint",
    "ensure_docker_build_capacity",
    "host_required_capacity_gib",
    "inspect_native_dependencies",
    "is_externally_managed",
    "is_local_image_id",
    "plan_project",
    "probe_docker_host_memory",
    "project_data_alias_capable",
    "reconcile_host",
    "reconcile_project",
    "remote_tag",
    "resolve_build_commit",
    "sweep_absent_owned_images",
    "validate_development_wheel_inputs",
    "wheel_build_environment_error",
]
