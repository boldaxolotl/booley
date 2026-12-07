"""Pure work-item and attempt directory name validation for Simulation Records."""

from __future__ import annotations

import re

from .codec import SimulationRecordIntegrityError, validate_relative_path

_HEX16 = re.compile(r"[0-9a-f]{16}")
_WORK_ITEM_ORDINAL = re.compile(r"[0-9]{4}")


def work_item_directory_name(work_item_id: str) -> str:
    """Validate *work_item_id* and return its single contained directory component."""
    if not isinstance(work_item_id, str):
        raise SimulationRecordIntegrityError(f"invalid work item identity {work_item_id!r}")
    prefix, sep1, rest = work_item_id.partition(":")
    ordinal_text, sep2, digest = rest.partition(":")
    if (
        prefix != "item"
        or sep1 != ":"
        or sep2 != ":"
        or _WORK_ITEM_ORDINAL.fullmatch(ordinal_text) is None
    ):
        raise SimulationRecordIntegrityError(f"invalid work item identity {work_item_id!r}")
    name = f"{int(ordinal_text) + 1:04d}-{digest}"
    if "/" in name or "\\" in name:
        raise SimulationRecordIntegrityError(
            f"work-item directory name {name!r} is not one contained path component"
        )
    if _HEX16.fullmatch(digest) is None:
        raise SimulationRecordIntegrityError(f"invalid work item identity {work_item_id!r}")
    return name


def validate_attempt_id(attempt_id: str) -> str:
    """Validate *attempt_id* as a non-empty stripped single-segment identifier."""
    if (
        not isinstance(attempt_id, str)
        or not attempt_id
        or attempt_id != attempt_id.strip()
        or "/" in attempt_id
        or "\\" in attempt_id
        or "\x00" in attempt_id
    ):
        raise SimulationRecordIntegrityError(f"invalid attempt identity {attempt_id!r}")
    return attempt_id


def attempt_directory_name(attempt_ordinal: int, attempt_id: str) -> str:
    """Validate attempt ordinal and identity and return ``<NNNN>-<attempt_id>``."""
    validate_attempt_id(attempt_id)
    if type(attempt_ordinal) is not int or not (1 <= attempt_ordinal <= 9_999):
        raise SimulationRecordIntegrityError(f"invalid attempt ordinal {attempt_ordinal!r}")
    name = f"{attempt_ordinal:04d}-{attempt_id}"
    validate_relative_path(name)
    return name


__all__ = ["attempt_directory_name", "validate_attempt_id", "work_item_directory_name"]
