# Merge coverage across Targets

Booley does not combine coverage from several Targets into one number. Each
Target's coverage run produces its own Coverage Record
([COVERAGE.md](../docs/user/COVERAGE.md), Reading results), and each Target
can declare its own coverage Target Metrics in `metrics.toml`
([METRIC-DRIVEN-DEVELOPMENT.md][mdd-metrics]). A module covered by both a
unit-level and a top-level Target gets one result per Target.

## Why this is out of scope

A Coverage Point belongs to one instance path, so the same `if` under
`tb.dut` in a unit testbench and under `tb.soc.u_core.u_fifo` at top level
are two unrelated points. Merging them is not a union. It needs one of:

- a per-module roll-up that ignores instance paths, which hides real
  per-instance gaps;
- a declared mapping from the unit Target's DUT instance onto a subtree of
  the top Target, which every Project must write and keep current.

Both approaches then have to handle problems a single Target never has:

- **Parameters:** `DEPTH=4` in the unit test and `DEPTH=64` at top level
  produce different generate blocks and toggle bits, so the points don't
  line up one-to-one.
- **Masking:** a unit testbench can drive inputs the full system never
  produces, so a merged number can count logic as covered that is
  unreachable in the real design.
- **Waivers and readers:** Coverage Waivers are keyed to points, and
  Measurement and the Coverage Analyst each read one Coverage Record.

Per-Target metrics already let a Project hold each level to its own bound,
and running all of a suite's tests in one coverage run covers the common
case. No user has asked for a combined number.

## When to reconsider

Reopen this when a Project reports that it needs one coverage number for a
module that two or more Targets exercise, and per-Target metrics can't
express its bar. Start by deciding whether that Project accepts coverage per
module or per instance.

## Prior requests

- #2748: "Idea: combine coverage across Targets (unit-level + top-level)"

[mdd-metrics]: ../docs/user/METRIC-DRIVEN-DEVELOPMENT.md#write-metricstoml
