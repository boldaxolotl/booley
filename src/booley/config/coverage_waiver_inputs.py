"""Declarative configuration and path rules for coverage waivers."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal, cast

from booley.core.boundary import BoundaryError, as_str, require_dict, require_str

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_ANCHORS = frozenset({"rtl_repository", "project_data_repository"})


WaiverAnchor = Literal["rtl_repository", "project_data_repository"]


@dataclass(frozen=True)
class CoverageWaiverConfig:
    """Explicit repository anchor and safe relative waiver directory."""

    anchor: WaiverAnchor
    directory: str


def parse_coverage_waiver_config(config: Mapping[str, object]) -> CoverageWaiverConfig | None:
    """Parse the optional closed ``coverage.waivers`` table."""
    coverage = require_dict(config.get("coverage", {}), field="coverage")
    raw = coverage.get("waivers")
    if raw is None:
        return None
    return CoverageWaiverConfig(*parse_waiver_directory_table(raw, "coverage.waivers"))


def parse_waiver_directory_table(raw: object, table: str) -> tuple[WaiverAnchor, str]:
    """Validate one closed waiver table: a known anchor and a safe relative directory."""
    try:
        waiver_config = require_dict(raw, field=table)
        anchor = require_str(waiver_config, "anchor")
        directory = require_str(waiver_config, "directory")
    except BoundaryError as exc:
        raise ValueError(f"{table} requires anchor and directory") from exc
    if set(waiver_config) != {"anchor", "directory"}:
        raise ValueError(f"{table} requires anchor and directory")
    if anchor not in _ANCHORS:
        raise ValueError(f"{table} anchor is invalid")
    if not is_safe_relative_posix(directory):
        raise ValueError(f"{table} directory must be a safe relative POSIX path")
    return cast(WaiverAnchor, anchor), directory


def is_safe_relative_posix(value: object) -> bool:
    """Return whether *value* is one normalized relative POSIX identity."""
    text = as_str(value)
    if not text or "\\" in text or "\x00" in text:
        return False
    if unicodedata.normalize("NFC", text) != text:
        return False
    path = PurePosixPath(text)
    return (
        not path.is_absolute()
        and _WINDOWS_DRIVE_RE.match(text) is None
        and bool(path.parts)
        and all(part not in {"", ".", ".."} for part in path.parts)
        and path.as_posix() == text
    )


def is_sha256(value: object) -> bool:
    """Return whether *value* is one lowercase SHA-256 identity."""
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None
