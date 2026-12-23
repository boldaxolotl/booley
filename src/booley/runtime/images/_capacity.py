"""Fail fast when Docker image builds would leave unsafe disk pressure."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath

from booley.core import docker_cli
from booley.core.boundary import (
    as_dict,
    as_str,
    require_dict,
    require_positive_int,
    require_str_value,
)
from booley.runtime.platform_paths import run_captured_bounded

GIB = 2**30
THIN_OVERLAY_REQUIRED_GIB = 10
HEAVY_BUILD_REQUIRED_GIB = 35
STANDARD_BUILD_REQUIRED_GIB = 43
RISCV_BUILD_REQUIRED_GIB = 47
SKIP_PREFLIGHT_ENV = "BOOLEY_SKIP_IMAGE_DISK_PREFLIGHT"
_OVERRIDE_HINT = f"Set {SKIP_PREFLIGHT_ENV}=1 to bypass this check once."
_LOCAL_DOCKER_ENDPOINT_SCHEMES = ("unix://", "npipe://", "fd://")


class DockerCapacityError(OSError):
    """A Docker image build is predictably unsafe on the observed storage."""


def _is_docker_build(command: Sequence[str]) -> bool:
    if len(command) < 2 or Path(command[0]).stem.lower() != "docker":
        return False
    return command[1] == "build" or list(command[1:3]) == ["buildx", "build"]


def _run_docker_probe(
    command: Sequence[str], timeout: int = 15
) -> subprocess.CompletedProcess[str]:
    """Run one bounded Docker query, retrying one timeout, or fail the preflight."""

    def run(args: list[str], limit: int) -> subprocess.CompletedProcess[str]:
        return run_captured_bounded([command[0], *args], timeout=limit)

    try:
        return docker_cli.query_runner(run)(list(command[1:]), timeout)
    except (FileNotFoundError, OSError, subprocess.SubprocessError) as exc:
        raise DockerCapacityError(
            f"could not run Docker capacity probe {' '.join(command[1:])}: {exc}. {_OVERRIDE_HINT}"
        ) from exc


def _probe_detail(result: subprocess.CompletedProcess[str]) -> str:
    return docker_cli.failure_detail(result, f"Docker exited {result.returncode}")


def _is_remote_docker_endpoint(endpoint: str) -> bool:
    value = endpoint.strip()
    return bool(value) and not value.lower().startswith(_LOCAL_DOCKER_ENDPOINT_SCHEMES)


def _docker_context_endpoint(docker: str, context: str) -> str:
    try:
        return docker_cli.inspect_value(
            lambda args, timeout: _run_docker_probe([docker, *args], timeout=timeout),
            "context",
            context,
            timeout=15,
            template="{{json .Endpoints.docker.Host}}",
            require=require_str_value,
        )
    except docker_cli.InspectError as exc:
        detail = str(exc) if exc.result is None else _probe_detail(exc.result)
        raise DockerCapacityError(
            f"could not inspect Docker context {context}: {detail}. {_OVERRIDE_HINT}"
        ) from exc


def _has_remote_daemon_endpoint(docker: str, context: str) -> bool:
    docker_host = os.environ.get("DOCKER_HOST", "").strip()
    if docker_host:
        return _is_remote_docker_endpoint(docker_host)
    active_context = context or os.environ.get("DOCKER_CONTEXT", "").strip()
    if not active_context or active_context == "default":
        return False
    return _is_remote_docker_endpoint(_docker_context_endpoint(docker, active_context))


def _query_docker_storage_info(docker: str) -> tuple[str, str, str]:
    result = _run_docker_probe([docker, "info", "--format", "{{json .}}"])
    if result.returncode != 0:
        raise DockerCapacityError(
            f"could not query Docker storage root: {_probe_detail(result)}. {_OVERRIDE_HINT}"
        )
    try:
        payload = require_dict(json.loads(result.stdout), field="docker info")
    except ValueError as exc:
        raise DockerCapacityError(
            f"could not parse Docker info output: {exc}. {_OVERRIDE_HINT}"
        ) from exc
    root_dir = as_str(payload.get("DockerRootDir")) or ""
    operating_system = (as_str(payload.get("OperatingSystem")) or "").strip()
    client_info = as_dict(payload.get("ClientInfo")) or {}
    context = (as_str(client_info.get("Context")) or "").strip()
    return root_dir, operating_system, context


def _resolve_local_storage(
    docker: str, root_dir: str, operating_system: str, context: str
) -> tuple[Path | None, str | None]:
    if not root_dir or not root_dir.strip() or "\n" in root_dir or "\r" in root_dir:
        shown = repr(root_dir) if ("\n" in root_dir or "\r" in root_dir) else "<empty>"
        raise DockerCapacityError(
            f"Docker reported an invalid storage root: {shown}. {_OVERRIDE_HINT}"
        )
    is_windows = sys.platform == "win32"
    win_abs = PureWindowsPath(root_dir).is_absolute()
    posix_abs = PurePosixPath(root_dir).is_absolute()
    native_abs, foreign_abs = (win_abs, posix_abs) if is_windows else (posix_abs, win_abs)
    if not native_abs and not foreign_abs:
        raise DockerCapacityError(
            f"Docker reported an invalid storage root: {root_dir}. {_OVERRIDE_HINT}"
        )
    if not native_abs:
        return None, f"Docker storage root {root_dir} is not a local host path"
    if operating_system.startswith("Docker Desktop"):
        return (
            None,
            f"Docker Desktop daemon storage root {root_dir} is not measurable on this host",
        )
    if _has_remote_daemon_endpoint(docker, context):
        return None, f"remote Docker daemon storage root {root_dir} is not measurable on this host"
    return Path(root_dir), None


def _emit_skip_notice(reason: str, *, image: str | None) -> None:
    target = f" for {image}" if image else ""
    print(f"Skipping image disk preflight{target}: {reason}.", file=sys.stderr)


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
    root_dir, operating_system, context = _query_docker_storage_info(docker)
    storage, skip_reason = _resolve_local_storage(docker, root_dir, operating_system, context)
    if storage is None:
        assert skip_reason is not None
        _emit_skip_notice(skip_reason, image=image)
        return
    try:
        available = shutil.disk_usage(storage).free
    except FileNotFoundError:
        _emit_skip_notice(
            f"Docker storage root {root_dir} is not present on this host", image=image
        )
        return
    except OSError as exc:
        raise DockerCapacityError(
            f"could not inspect Docker storage at {root_dir}: {exc}. {_OVERRIDE_HINT}"
        ) from exc
    required = validated_gib * GIB
    if available < required:
        target = f" for Docker build {image}" if image else " for Docker build"
        raise DockerCapacityError(
            f"Insufficient disk capacity{target}: {_gib(available)} available on Docker "
            f"storage at {root_dir}, but {_gib(required)} required. "
            "Free unused build cache with `docker builder prune` if appropriate. "
            "Booley will not delete cache, images, volumes, Project artifacts, or user data. "
            f"Retry after cleanup, or bypass once with {SKIP_PREFLIGHT_ENV}=1 to accept the "
            "risk of disk exhaustion or when Docker storage is reported elsewhere."
        )
