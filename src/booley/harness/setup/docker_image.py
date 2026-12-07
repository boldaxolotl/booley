"""Sandbox Image names, the registry tag, and the wheel-environment probe.

The build, pull, and verification steps live in ``booley.runtime.images.build_execution``,
adapted for the CLI by ``booley.harness.image_lifecycle``. This module holds the
project-agnostic names that doctor, session start, and the lifecycle share.
"""

from __future__ import annotations

from booley.runtime.images import remote_tag, wheel_build_environment_error

__all__ = [
    "DOCKER_IMAGE",
    "FLAVOR_IMAGES",
    "GHCR_IMAGE",
    "LOCAL_RUNTIME_BASE_IMAGE",
    "remote_tag",
    "wheel_build_environment_error",
]

DOCKER_IMAGE = "booley-sandbox"
GHCR_IMAGE = "ghcr.io/boldaxolotl/booley-sandbox"
LOCAL_RUNTIME_BASE_IMAGE = "booley-runtime-base:local"

# Booley-SHIPPED sandbox flavors: purpose-built images a project selects by name
# via ``[sandbox].image``, each ``FROM booley-sandbox`` plus a domain toolchain.
# They are Booley's images, not the user's: this registry maps each tag to the
# Dockerfile shipped beside this module in ``booley/data/docker/``. Doctor
# reads it to recognise a shipped flavor; ``booley.runtime.images.build_execution``
# (through ``booley.harness.image_lifecycle``) builds and refreshes them.
FLAVOR_IMAGES = {"booley-sandbox-riscv": "Dockerfile.riscv"}
