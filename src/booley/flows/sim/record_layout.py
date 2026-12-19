"""Where a Simulation run keeps its Record.

This is the one module that names the layout. It sits outside the
``booley.flows.sim.record`` package so every build and check site can import
the constants at module level without an import cycle.
"""

from __future__ import annotations

# ``<invocation>/targets/<Target>/record/`` holds the Simulation Record's attempts and bundles;
# ``<invocation>/targets/<Target>/simulation.json`` is its authority.
RECORD_DIRECTORY = "record"
# ``.../attempts/<attempt>/coverage-record/`` is one attempt's Coverage Record.
COVERAGE_RECORD_DIRECTORY = "coverage-record"
