"""Sandbox Image names, labels, and the staleness and wheel-environment probes.

The build, pull, and verification steps live in ``booley.harness.image_lifecycle``,
behind the image lifecycle's build ports. This module holds the project-agnostic
names and build-fingerprint labels that doctor, session start, and the lifecycle
share, plus the advisory probes built on them.
"""

from __future__ import annotations

import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path

from booley.core import docker_cli
from booley.runtime import host_docker as idk
from booley.runtime.build_stamp import (
    embedded_payload_fingerprint,
    resolve_payload_fingerprint,
    resolve_wheel_source_fingerprint,
)
from booley.runtime.image_provenance import LABEL_WHEEL_SOURCE_FINGERPRINT
from booley.runtime.paths import docker_data_dir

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

# Docker image label carrying a content hash of the sources baked into the
# sandbox image. ``booley init`` stamps it at build time and compares it on a
# re-run so an image built from now-stale source is rebuilt instead of skipped
# (the failure that hid the container-side skill deployment from a stale image).
LABEL_FINGERPRINT = "booley.build-fingerprint"
LABEL_VERSION = "org.opencontainers.image.version"


def _source_version(booley_root: Path) -> str | None:
    """Return the checkout's authoritative ``VERSION``, when available."""
    version_file = booley_root / "VERSION"
    try:
        value = version_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def _image_label(image: str, label: str) -> str | None:
    """Return *image*'s *label* value, or ``None`` if absent/unavailable."""
    try:
        return docker_cli.inspect_label(idk.relay_docker, "image", image, label, timeout=15)
    except (docker_cli.InspectError, subprocess.SubprocessError, FileNotFoundError):
        return None


def source_fingerprint_mismatch(image: str) -> bool | None:
    """Exact staleness verdict for *image* from its build-fingerprint label.

    This is an *advisory* probe for session start and doctor: it answers only when both sides of the
    comparison exist, so a hand-authored image without the label is never
    nagged about.

    - ``None``: no verdict — pip-installed Booley (no checkout to hash), or the
      image is unlabeled / deliberately ``pulled:*``.
    - ``True``: the image bakes sources that no longer match this checkout.
    - ``False``: up to date.

    Derived project images (``FROM booley-sandbox``) inherit the base's label,
    so a project image built from a since-rebuilt base reads as stale here —
    exactly the drift that used to surface only as mysterious in-container
    behavior.
    """
    booley_root = docker_data_dir().parent.parent.parent.parent
    wheel_source = resolve_wheel_source_fingerprint(booley_root)
    wheel_label = _image_label(image, LABEL_WHEEL_SOURCE_FINGERPRINT)
    if (
        wheel_source is not None
        and wheel_label is not None
        and len(wheel_label) == 64
        and all(character in "0123456789abcdef" for character in wheel_label)
    ):
        return wheel_label != wheel_source
    fingerprint = resolve_payload_fingerprint(booley_root) or embedded_payload_fingerprint()
    if fingerprint is None:
        return None
    label = _image_label(image, LABEL_FINGERPRINT)
    if label is None or label.startswith("pulled:"):
        return None
    if label != fingerprint:
        return True
    expected_version = _source_version(booley_root)
    return bool(expected_version and _image_label(image, LABEL_VERSION) != expected_version)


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
