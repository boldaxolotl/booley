"""Sandbox Image names, the registry tag, and the wheel-environment probe.

The build, pull, and verification steps live in ``booley.harness.image_lifecycle``,
behind the image lifecycle's build ports. This module holds the project-agnostic
names that doctor, session start, and the lifecycle share.
"""

from __future__ import annotations

import sys
from importlib.util import find_spec

DOCKER_IMAGE = "booley-sandbox"
GHCR_IMAGE = "ghcr.io/boldaxolotl/booley-sandbox"
LOCAL_RUNTIME_BASE_IMAGE = "booley-runtime-base:local"

# Booley-SHIPPED sandbox flavors: purpose-built images a project selects by name
# via ``[sandbox].image``, each ``FROM booley-sandbox`` plus a domain toolchain.
# They are Booley's images, not the user's: this registry maps each tag to the
# Dockerfile shipped beside this module in ``booley/data/docker/``. Doctor
# reads it to recognise a shipped flavor; the image lifecycle
# (``booley.harness.image_lifecycle``) builds and refreshes them.
FLAVOR_IMAGES = {"booley-sandbox-riscv": "Dockerfile.riscv"}


def remote_tag(image: str, version: str) -> str:
    """The GHCR tag *image* is published under. Public: init prints it as a hint."""
    registry = GHCR_IMAGE.rsplit("/", 1)[0]
    return f"{registry}/{image}:{version}"


def wheel_build_environment_error() -> str | None:
    """Name the fix when this Python cannot create the wheel build's environment."""
    # pypa build makes its isolated environment with virtualenv when importable,
    # otherwise with venv, which needs ensurepip (pythonX.Y-venv on Debian/Ubuntu).
    if find_spec("virtualenv") is not None or find_spec("ensurepip") is not None:
        return None
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    return (
        f"Python {version} ({sys.executable}) cannot build the Booley wheel: neither "
        f"ensurepip nor virtualenv is importable; run `sudo apt install "
        f"python{version}-venv`, or reinstall Booley on a uv-managed Python, then retry"
    )
