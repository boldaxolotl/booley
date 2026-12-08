"""Structured outcomes for Project resource cleanup and stamp-prune operations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

LeftoverKind = Literal["image", "volume", "container", "network"]
LeftoverReason = Literal["unused", "in-use", "shared", "unrecorded", "labelled"]


@dataclass(frozen=True, slots=True)
class Leftover:
    """One Docker resource a forgotten Project still leaves on the host."""

    kind: LeftoverKind
    name: str
    reason: LeftoverReason
    size: str | None = None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PurgeResult:
    """What one purge removed, and what it kept with the reason."""

    removed: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StampPrune:
    """Which stamp-only removal candidates exist, and what a named removal did."""

    candidates: tuple[str, ...]
    withdrawn: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
