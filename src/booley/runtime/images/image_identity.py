"""Read-only identity comparison for issued Sandbox Images."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum

from booley.core.boundary import (
    BoundaryError,
    is_str_list,
    require_dict,
    require_list,
    require_str,
    require_str_value,
)
from booley.core.differences import format_differences
from booley.runtime.images.image_provenance import (
    ENV_REVISION,
    ENV_VERSION,
    LABEL_PAYLOAD_FINGERPRINT,
    LABEL_REVISION,
    LABEL_VERSION,
    LABEL_WHEEL_SOURCE_FINGERPRINT,
)

_HEX_REVISION = re.compile(r"[0-9a-fA-F]+")


class Status(StrEnum):
    """Whether available identity evidence proves equality or inequality."""

    MATCH = "match"
    MISMATCH = "mismatch"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Comparison:
    """One tri-state comparison with safe, named mismatch detail."""

    status: Status
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ImageMetadata:
    """Docker metadata for one exact image reference."""

    reference: str
    image_id: str
    labels: Mapping[str, str]
    environment: Mapping[str, str]
    layers: tuple[str, ...]

    def label(self, name: str) -> str | None:
        """Return the stripped label value; a blank label reads as absent."""
        return self.labels.get(name, "").strip() or None


@dataclass(frozen=True, slots=True)
class BooleyBuildIdentity:
    """Operator-visible Booley code identity embedded in a Sandbox Image."""

    version: str | None
    revision: str | None
    payload_fingerprint: str | None
    wheel_source_fingerprint: str | None


def _available(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized or normalized.lower() == "unknown":
        return None
    return normalized


def decode_image_metadata(reference: str, document: object) -> ImageMetadata:
    """Decode one ``docker image inspect`` document without guessing.

    Raises :class:`BoundaryError` for any shape Docker does not produce. A
    ``null``/absent ``Config`` means no labels or environment; an absent
    ``RootFS`` or an omitted ``Layers`` list (metadata-only images) means no layers.
    """
    records = require_list(document, field="docker image inspect response")
    if len(records) != 1:
        raise BoundaryError("docker image inspect response must hold exactly one image")
    record = require_dict(records[0], field="docker image inspect record")
    image_id = require_str(record, "Id")
    raw_config = record.get("Config")
    config = {} if raw_config is None else require_dict(raw_config, field="Config")
    raw_labels, raw_env = config.get("Labels"), config.get("Env")
    labels = {} if raw_labels is None else require_dict(raw_labels, field="Config.Labels")
    labels = {
        require_str_value(key, field="label name"): require_str_value(
            value, field=f"label {key!r}", allow_empty=True
        )
        for key, value in labels.items()
    }
    items = [] if raw_env is None else require_list(raw_env, field="Config.Env")
    items = [require_str_value(item, field="Config.Env item", allow_empty=True) for item in items]
    environment = {
        key: value for item in items if "=" in item for key, value in (item.split("=", 1),)
    }
    return ImageMetadata(reference, image_id, labels, environment, _decode_layers(record))


def _decode_layers(record: dict[object, object]) -> tuple[str, ...]:
    """Read ``RootFS.Layers``; absent sections and omitted lists mean no layers."""
    if "RootFS" not in record:
        return ()
    rootfs = require_dict(record["RootFS"], field="RootFS")
    layers = rootfs.get("Layers", [])
    if not is_str_list(layers):
        raise BoundaryError("RootFS.Layers must be a list of strings")
    return tuple(layers)


def build_identity(metadata: ImageMetadata) -> BooleyBuildIdentity:
    """Extract typed code identity; ambiguous legacy environment hashes are ignored."""
    labels = metadata.labels
    environment = metadata.environment
    return BooleyBuildIdentity(
        _available(labels.get(LABEL_VERSION)) or _available(environment.get(ENV_VERSION)),
        _available(labels.get(LABEL_REVISION)) or _available(environment.get(ENV_REVISION)),
        _available(labels.get(LABEL_PAYLOAD_FINGERPRINT)),
        _available(labels.get(LABEL_WHEEL_SOURCE_FINGERPRINT)),
    )


def current_host_build_identity() -> BooleyBuildIdentity | None:
    """Return the recorded canonical host's comparable embedded wheel identity."""
    from booley.runtime.build_metadata import embedded_payload_fingerprint
    from booley.runtime.host_install import HostInstallationError, load_host_installation
    from booley.runtime.images.build_stamp import embedded_wheel_source_fingerprint

    try:
        recorded = load_host_installation()
    except HostInstallationError:
        return None
    embedded_payload = embedded_payload_fingerprint()
    payload = embedded_payload if embedded_payload == recorded.payload_fingerprint else None
    return BooleyBuildIdentity(
        _available(recorded.version),
        _available(recorded.revision),
        _available(payload),
        _available(embedded_wheel_source_fingerprint()),
    )


def _clean_revisions_match(left: str, right: str) -> bool | None:
    if _HEX_REVISION.fullmatch(left) is None or _HEX_REVISION.fullmatch(right) is None:
        return None
    return left.lower().startswith(right.lower()) or right.lower().startswith(left.lower())


def _mismatch(expected: BooleyBuildIdentity, observed: BooleyBuildIdentity) -> Comparison:
    expected_values = asdict(expected)
    observed_values = asdict(observed)
    differing_expected = {
        field: value
        for field, value in expected_values.items()
        if value is not None
        and observed_values[field] is not None
        and value != observed_values[field]
    }
    differing_observed = {field: observed_values[field] for field in differing_expected}
    return Comparison(Status.MISMATCH, format_differences(differing_expected, differing_observed))


def compare_build_identity(
    expected: BooleyBuildIdentity, observed: BooleyBuildIdentity
) -> Comparison:
    """Compare only same-kind content identities, with clean revision as fallback."""
    for field in ("wheel_source_fingerprint", "payload_fingerprint"):
        left = getattr(expected, field)
        right = getattr(observed, field)
        if left is not None and right is not None:
            return Comparison(Status.MATCH) if left == right else _mismatch(expected, observed)
    if expected.revision is None or observed.revision is None:
        return Comparison(Status.UNKNOWN)
    revisions_match = _clean_revisions_match(expected.revision, observed.revision)
    if revisions_match is None:
        return Comparison(Status.UNKNOWN)
    return Comparison(Status.MATCH) if revisions_match else _mismatch(expected, observed)
