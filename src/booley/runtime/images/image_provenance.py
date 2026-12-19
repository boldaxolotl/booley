"""Shared Sandbox Image provenance schema and canonical recipe hashing."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from pathlib import Path

LABEL_PAYLOAD_FINGERPRINT = "io.booley.payload.fingerprint"
LABEL_WHEEL_SOURCE_FINGERPRINT = "io.booley.wheel.source-fingerprint"
LABEL_WHEEL_SHA256 = "io.booley.wheel.sha256"
LABEL_RUNTIME_BASE_CONTRACT = "io.booley.runtime-base.contract"
LABEL_STANDARD_SUBSTRATE_CONTRACT = "io.booley.standard-substrate.contract"
LABEL_VERSION = "org.opencontainers.image.version"
LABEL_REVISION = "org.opencontainers.image.revision"
ENV_VERSION = "BOOLEY_VERSION"
ENV_REVISION = "BOOLEY_SOURCE_REVISION"
ENV_SANDBOX_FLAVOR = "BOOLEY_SANDBOX_FLAVOR"

_LOCAL_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
_REGISTRY_DIGEST_RE = re.compile(r"(?P<repository>[^\s@]+)@(?P<digest>sha256:[0-9a-fA-F]{64})")


class ImageProvenanceError(RuntimeError):
    """A required provenance input could not be read exactly."""


def is_local_image_id(value: str) -> bool:
    """Whether *value* is one full Docker image ID."""
    return _LOCAL_IMAGE_ID_RE.fullmatch(value) is not None


def normalize_registry_digest(value: str) -> str | None:
    """Return one canonical digest-qualified image reference, if valid."""
    match = _REGISTRY_DIGEST_RE.fullmatch(value)
    if match is None:
        return None
    return f"{match.group('repository')}@{match.group('digest').lower()}"


def _read_input(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ImageProvenanceError(f"could not read provenance input {path}: {exc}") from exc


def resolve_recipe_fingerprint(paths: Iterable[Path]) -> str:
    """Return the canonical fingerprint for one ordered image-build recipe."""
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.name.encode())
        digest.update(b"\0")
        digest.update(_read_input(path))
        digest.update(b"\0")
    return digest.hexdigest()
