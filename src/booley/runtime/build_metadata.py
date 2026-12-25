"""Runtime provenance for the Booley package and sandbox image."""

from __future__ import annotations

import os
from dataclasses import dataclass

from booley.core.timefmt import format_human_datetime
from booley.runtime.version_attribution import VersionAttribution


@dataclass(frozen=True)
class BuildMetadata:
    """The Booley code and sandbox-image provenance visible at runtime."""

    version: str
    revision: str
    source_updated_at: str
    payload_fingerprint: str


def _baked_revision() -> str:
    """Read the legacy wheel-build revision stamp when available."""
    try:
        from booley._build_commit import COMMIT  # pyright: ignore[reportMissingImports]
    except (ImportError, AttributeError):
        return ""
    return COMMIT


def embedded_payload_fingerprint() -> str | None:
    """Return the canonical fingerprint embedded in an installed wheel, if any."""
    try:
        from booley._build_commit import PAYLOAD_FINGERPRINT  # pyright: ignore[reportMissingImports]
    except (ImportError, AttributeError):
        return None
    return PAYLOAD_FINGERPRINT or None


_SOURCE_GIT_CACHE: dict[VersionAttribution, tuple[str, str]] = {}


def _cached_source_git_metadata(attribution: VersionAttribution) -> tuple[str, str]:
    """Cache complete Git metadata for the source checkout imported by this process.

    Transient failures (empty revision or commit time on a Git checkout) are not
    cached so a long-lived process recovers on the next lookup.
    """
    cached = _SOURCE_GIT_CACHE.get(attribution)
    if cached is not None:
        return cached
    metadata = attribution.source_git_metadata()
    if metadata[0] and metadata[1]:
        _SOURCE_GIT_CACHE[attribution] = metadata
    return metadata


def current_build_metadata() -> BuildMetadata:
    """Return provenance for the code actually imported by this process.

    A bind-mounted development checkout takes precedence over image metadata;
    installed wheels fall back to values baked into the image build.
    """
    import booley

    attribution = booley.version_attribution
    checkout_revision, checkout_updated_at = _cached_source_git_metadata(attribution)
    image_version = os.environ.get("BOOLEY_VERSION", "")
    package_matches_image = not image_version or image_version == booley.__version__
    image_revision = os.environ.get("BOOLEY_SOURCE_REVISION", "")
    image_updated_at = os.environ.get("BOOLEY_SOURCE_UPDATED_AT", "")
    is_distribution = attribution.distribution_name is not None
    return BuildMetadata(
        version=booley.__version__,
        revision=(
            checkout_revision
            or (_baked_revision() if is_distribution else "")
            or (image_revision if is_distribution and package_matches_image else "")
        ),
        source_updated_at=(
            checkout_updated_at
            or (image_updated_at if is_distribution and package_matches_image else "")
        ),
        payload_fingerprint=(
            (embedded_payload_fingerprint() if is_distribution else "")
            or (
                os.environ.get("BOOLEY_PAYLOAD_FINGERPRINT", "")
                if is_distribution and package_matches_image
                else ""
            )
        ),
    )


def _format_timestamp(value: str) -> str:
    """Render a timestamp in the user's local timezone."""
    if not value or value == "unknown":
        return "unknown"
    try:
        return format_human_datetime(value)
    except ValueError:
        return value


def format_status_line() -> str:
    """Return the one-line build provenance shown by ``booley_status``."""
    metadata = current_build_metadata()
    revision = f" ({metadata.revision})" if metadata.revision else ""
    return (
        f"Booley: {metadata.version}{revision}; last updated "
        f"{_format_timestamp(metadata.source_updated_at)}."
    )
