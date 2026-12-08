"""The Measurement Key: what a stored Measurement Run is filed under (ADR 0092, #3045).

A run belongs to the Git tree of the measured commit and, because its rules live
in the Booley Directory, to the tree of the Versioned Booley Directory commit the
rules were read from. Commit id, message and parents are recorded, never keyed, so
an amended commit with the same tree finds the same runs, and changing only a rule
changes the key while the project tree (the base lookup) stays the same.

Whether the rules come from a Versioned Booley Directory is decided by the
invoking checkout's structure, as in the commit export; only the in-tree
placement is read from the measured commit.

Contract for the caller (``booley measure``, #3507): resolve the key without
``booley_commit`` for the lookup before the export, then again with
``booley_commit=CommitExport.paired_commit`` for the run it stores, so a stored
key names the Booley Directory tree the rules were actually read from even if
the Paired Checkout's ``HEAD`` moved in between.
"""

from __future__ import annotations

from booley.evidence.measurement_runs import (
    KeyedCommit,
    MeasurementKey,
    RulesNotVersionedError,
    resolve_measurement_key,
)

__all__ = ["KeyedCommit", "MeasurementKey", "RulesNotVersionedError", "resolve_measurement_key"]
