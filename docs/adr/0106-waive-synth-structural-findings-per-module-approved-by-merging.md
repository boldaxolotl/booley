# Waive synth structural findings per module, approved by merging

Status: accepted (2026-12-09)

Decided in [#5251](https://github.com/boldaxolotl/booley/issues/5251).

The synth and FPGA Flows accept an intentional latch or combinational loop
through Project-wide counts. A count says how many, not which: a reviewed loop
can vanish and a new one take its place unflagged, one count serves every
Target, and none records a reason. Synth Waivers replace the counts with the
model of [ADR
0097](0097-record-coverage-waivers-as-per-point-entries-approved-by-merging.md):
one entry per finding, bound to its own source lines, approved by merging.
They reuse its conventions and code, not a shared engine.

## Decision

- **Scope.** The synth and FPGA Flows, for latches, combinational loops and
  multi-driven nets. Other Flows keep their own mechanisms: lint uses the
  linters' native waiver files, and coverage uses ADR 0097.
- **Module definition, not instance.** A waiver names a module definition and
  covers every instance of it. Instance paths are never part of a waiver.
- **Identity.** A finding matches on its module plus its signal name or
  names. A loop that names no signal matches on its module plus a digest of
  the source lines its cells point to. Every entry stores a digest of its
  source lines to detect staleness; line numbers never take part in matching.
- **Verdict.** A matched finding counts as passing and is listed as waived
  with its reason. An unmatched finding keeps the verdict it would have
  without waivers. A stale waiver, whose source changed or whose finding is
  gone, is reported by name and ignored; it never changes the verdict.
- **Multi-driven nets.** Waivable in the synth Flow only, and only when
  optimization removed the net. A multi-driven net in the final netlist is a
  failure no waiver accepts. A tristate bus is not a multi-driven net
  ([#7057](https://github.com/boldaxolotl/booley/issues/7057)).
- **FPGA.** A latch uses the same identity, read from Vivado's latch
  inference message. A loop is identified by its Target plus the net name in
  Vivado's LUTLP-1 report, with no module and no digest: the report names
  nothing more. Vivado stops on a multi-driven net itself, so the FPGA Flow
  has none to waive.
- **Files.** A top-level `[synth_waivers]` table, with an anchor and a
  directory like `[coverage.waivers]`, serves both Flows. There is one waiver
  file per RTL file, mirroring its path. FPGA loops, which have no RTL source,
  go in one file per Target under a reserved subfolder.
- **Entries.** An entry holds its kind (latch, combinational loop or
  multi-driven net), module, signal name or names, an optional Target, a
  reason, a justification and the source-line digest. An FPGA loop entry
  holds the net name instead of a module, signals and digest.
- **Approval is merging.** A waiver takes effect when the change that adds it
  merges. Booley records no approver.
- **Retirement.** While the feature is enabled, the `expected_latches` and
  `expected_comb_loops` keys under `[flows.synth]` and `[flows.fpga]` are
  refused with an error that names the key and points to waivers. Runs print
  each unwaived finding as a ready-to-paste waiver entry. The feature ships
  behind one Feature Flag
  ([ADR 0095](0095-gate-major-features-behind-feature-flags.md)), deleted in
  a minor release.

## Considered Options

- **Keep the counts.** Rejected: a count is not an identity, and one value
  covers every Target.
- **Instance-path identity.** Rejected: too fragile; a path changes with the
  hierarchy around the module, not with the finding.
- **Line-range identity.** Rejected: every edit above the finding makes the
  waiver stale.
- **Waived findings end WARN.** Rejected: a design whose findings are all
  reviewed could never reach a clean PASS.
- **A deprecation window for the four keys.** Rejected: the Feature Flag
  already holds the change until a minor release, which may break, and the
  refusal says what to do.
- **Netlist queries for Vivado loop identity.** Rejected in favor of the
  LUTLP-1 net name, at the cost below.

## Consequences

- Any restructuring of an FPGA loop's logic makes its waiver stale. Each
  stale entry is reported by name and costs only itself.
- A waiver is as strong as the review of the change that merges it.
