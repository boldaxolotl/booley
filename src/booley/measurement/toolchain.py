"""The toolchain fingerprint recorded with every Measurement Run (ADR 0092, #3045).

It says which Sandbox image, Booley build and EDA tool versions produced a run.
It is recorded, never keyed: a differing fingerprint does not change the
Measurement Key. It is collected once per Measurement Run, never per Flow.
"""

from __future__ import annotations

from booley.evidence.measurement_runs import (
    UNKNOWN_VERSION,
    ToolchainFingerprint,
    collect_toolchain_fingerprint,
)

__all__ = ["UNKNOWN_VERSION", "ToolchainFingerprint", "collect_toolchain_fingerprint"]
