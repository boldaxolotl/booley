"""Strict line grammar for SDC and wire-RC Tcl that cannot read anything unkeyed.

Re-exports :func:`booley.flows.constraint_grammar.tcl_decline_reason`.
"""

from __future__ import annotations

from booley.flows.constraint_grammar import tcl_decline_reason

__all__ = ["tcl_decline_reason"]
