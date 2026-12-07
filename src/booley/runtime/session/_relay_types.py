"""Leaf value types for the host-side T3 Code relay.

Kept separate from ``t3_relay`` so importing ``booley.runtime.session`` never
eagerly loads ``booley.runtime.session.t3_relay`` before ``python -m
booley.runtime.session.t3_relay`` executes it via ``runpy``.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RelayStart:
    """The relay's port, and the port it left when that port was held."""

    port: int
    moved_from: int | None
