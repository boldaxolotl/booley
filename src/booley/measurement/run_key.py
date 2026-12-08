"""The Measurement Key: what a stored Measurement Run is filed under (ADR 0092, #3045).

A run belongs to the Git tree of the measured commit and, because its rules live
in the Booley Directory, to the tree of the Versioned Booley Directory commit the
rules were read from. Commit id, message and parents are recorded, never keyed, so
an amended commit with the same tree finds the same runs, and changing only a rule
changes the key while the project tree (the base lookup) stays the same.

Whether the rules come from a Versioned Booley Directory is decided by the
invoking checkout's structure; only the in-tree placement is read from the
measured commit. Commit exports refuse such a checkout, so there the key only
looks up stored runs.
"""

from __future__ import annotations

from booley.evidence.measurement_runs import (
    KeyedCommit,
    MeasurementKey,
    RulesNotVersionedError,
    resolve_measurement_key,
)

__all__ = ["KeyedCommit", "MeasurementKey", "RulesNotVersionedError", "resolve_measurement_key"]
