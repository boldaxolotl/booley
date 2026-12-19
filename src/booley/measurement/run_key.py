"""The Measurement Key: what a stored Measurement Run is filed under (ADR 0092, #3045).

A run belongs to the Git tree of the measured commit, which holds the rules in its
Booley Directory. Commit id, message and parents are recorded, never keyed, so an
amended commit with the same tree finds the same runs. ``booley_tree`` is set only
on runs stored by older releases that read the rules from a separate ``.booley``
repository.
"""

from __future__ import annotations

from booley.evidence.measurement_runs import (
    KeyedCommit,
    MeasurementKey,
    RulesNotVersionedError,
    resolve_measurement_key,
)

__all__ = ["KeyedCommit", "MeasurementKey", "RulesNotVersionedError", "resolve_measurement_key"]
