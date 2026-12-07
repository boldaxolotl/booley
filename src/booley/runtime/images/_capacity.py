"""Fail fast when Docker image builds would leave unsafe disk pressure."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from booley.core import docker_cli
from booley.core.boundary import require_positive_int
from booley.runtime.platform_paths import run_captured_bounded

GIB = 2**30
THIN_OVERLAY_REQUIRED_GIB = 10
HEAVY_BUILD_REQUIRED_GIB = 35
STANDARD_BUILD_REQUIRED_GIB = 40
RISCV_BUILD_REQUIRED_GIB = 47
SKIP_PREFLIGHT_ENV = "BOOLEY_SKIP_IMAGE_DISK_PREFLIGHT"


class DockerCapacityError(OSError):
    """A Docker image build is predictably unsafe on the observed storage."""


def _is_docker_build(command: Sequence[str]) -> bool:
    if len(command) < 2 or Path(command[0]).stem.lower() != "docker":
        return False
    return command[1] == "build" or list(command[1:3]) == ["buildx", "build"]


def _run_docker_probe(
    command: Sequence[str], timeout: int = 15
) -> subprocess.CompletedProcess[str]:
    """Run one bounded Docker inspection command or fail the preflight."""
    try:
        return run_captured_bounded(list(command), timeout=timeout)
    except (FileNotFoundError, OSError, subprocess.SubprocessError) as exc:
        raise DockerCapacityError(
            f"could not run Docker capacity probe {' '.join(command[1:])}: {exc}"
        ) from exc


def _probe_detail(result: subprocess.CompletedProcess[str]) -> str:
    return docker_cli.failure_detail(result, f"Docker exited {result.returncode}")


def _docker_storage(docker: str) -> Path:
    result = _run_docker_probe([docker, "info", "--format", "{{.DockerRootDir}}"])
    if result.returncode != 0:
        raise DockerCapacityError(f"could not query Docker storage root: {_probe_detail(result)}")
    value = result.stdout.strip()
    path = Path(value)
    if not value or not path.is_absolute():
        raise DockerCapacityError(f"Docker reported an invalid storage root: {value or '<empty>'}")
    return path


def _gib(value: int) -> str:
    return f"{value / GIB:.1f} GiB"


def ensure_docker_build_capacity(
    required_gib: int = STANDARD_BUILD_REQUIRED_GIB,
    *,
    command: Sequence[str] | None = None,
    image: str | None = None,
    docker: str = "docker",
) -> None:
    """Reject a Docker build when Docker storage has less than *required_gib* free."""
    validated_gib = require_positive_int(required_gib, field="required_gib")
    if command is not None:
        if not _is_docker_build(command):
            return
        docker = command[0]
    if os.environ.get(SKIP_PREFLIGHT_ENV) == "1":
        return
    storage = _docker_storage(docker)
    try:
        available = shutil.disk_usage(storage).free
    except OSError as exc:
        raise DockerCapacityError(f"could not inspect Docker storage at {storage}: {exc}") from exc
    required = validated_gib * GIB
    if available < required:
        target = f" for Docker build {image}" if image else " for Docker build"
        raise DockerCapacityError(
            f"Insufficient disk capacity{target}: {_gib(available)} available on Docker "
            f"storage at {storage}, but {_gib(required)} required. "
            "Free unused build cache with `docker builder prune` if appropriate. "
            "Booley will not delete cache, images, volumes, Project artifacts, or user data. "
            f"Retry after cleanup, or bypass once with {SKIP_PREFLIGHT_ENV}=1 to accept the "
            "risk of disk exhaustion or when Docker storage is reported elsewhere."
        )
