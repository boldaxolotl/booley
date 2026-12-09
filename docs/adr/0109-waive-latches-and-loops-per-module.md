# Waive latches and loops per module definition

Status: accepted (2026-12-09)

Decided in [#5251](https://github.com/boldaxolotl/booley/issues/5251).

Agents that edit RTL add latches, combinational loops and multi-driven nets
and move on: Project-wide counts (`expected_latches`, `expected_comb_loops`)
accept them, and a structure that optimization removed ends `WARN`. A few are
intentional, such as clock gates and ring oscillators. Tying a finding to a
signal is fragile, because Yosys renames nets between passes, after
flattening and per frontend. The module definition is stable.

## Decision

- **A Synth Waiver names a module definition, a kind and a reason.** The kind
  is `latch` or `comb_loop`. It approves every present and future structure
  of that kind in the module, in every instance and every Target of the synth
  and FPGA Flows. Waivers are a list in `booley.toml`, approved by merging.
- **Each Flow judges its own design.** The synth Flow judges the RTL as
  written: a structure that optimization later removes still counts. The FPGA
  Flow judges what Vivado builds.
- **The synth Flow** checks the elaborated design before optimization. It
  looks for loops on the flattened design and traces each loop's cells back to
  the module instance they came from.
- **The FPGA Flow** reads the post-synthesis netlist. It traces every latch
  cell and every loop alert, allowed by a constraint or not, to its module
  instance. Booley keeps the hierarchy of waived modules through synthesis.
- **Verdict.** A latch passes when it sits in a module waived for latches. A
  loop passes only when all its cells sit in one instance of a module waived
  for loops. Everything else fails, including a loop through two instances
  and a structure Booley cannot trace to a module. A run lists a waiver that
  matched nothing as unused in its Target; this never changes the verdict.
- **Multi-driven nets always fail,** in both Flows, and nothing waives one. A
  legal tristate bus is not a multi-driven net, so tristate support
  ([#7057](https://github.com/boldaxolotl/booley/issues/7057)) lands first.
- **One structure per waived module.** Docs and the setup skill tell users to
  put each intentional latch or loop in a leaf wrapper module that holds
  nothing else.
- **Retirement.** While the feature is on, `expected_latches` and
  `expected_comb_loops` under `[flows.synth]` and `[flows.fpga]` are refused
  with an error that points to Synth Waivers. Each unwaived but waivable
  finding prints a ready-to-paste waiver. One Feature Flag
  ([ADR 0095](0095-gate-major-features-behind-feature-flags.md)) gates the
  feature until a minor release.

## Considered Options

- **Keep the counts.** Rejected: a count is not an identity.
- **Module plus signal, or a source-line digest.** Rejected: recovering the
  signal depends on frontend, pass and flattening.
- **Lint detects.** Rejected: Verilator misses common latches, such as an
  `if` nested in a `case` item.
- **Vivado's `ALLOW_COMBINATORIAL_LOOPS` for loops.** Rejected: loops and
  latches would be approved in two places.

## Consequences

- Inside a waived module, a second accidental latch or loop passes, and so
  does one that replaces the reviewed one. The leaf wrapper keeps that module
  small enough to review by eye.
- A structure that optimization removed fails the synth Flow where it ended
  `WARN`. Vivado can delete one silently, so the FPGA Flow never sees it.
- The sv2v and slang frontends must agree; regression cases on both cover a
  loop that optimization removes and a vector chain that only looks like one.
- Waived modules keep their hierarchy in Vivado, which blocks optimization
  across their boundary.
- Vivado's timing summary counts allowed loops too, so the FPGA Flow reads its
  design-rule alerts instead.
- Outside Booley, `write_bitstream` refuses a loop unless one of its nets
  carries `ALLOW_COMBINATORIAL_LOOPS`.
