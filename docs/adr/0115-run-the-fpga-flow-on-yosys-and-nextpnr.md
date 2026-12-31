# Run the FPGA Flow on Yosys and nextpnr

Status: accepted (2026-12-22)

Decided in [#3603](https://github.com/boldaxolotl/booley/issues/3603).

The `fpga` Flow drives one EDA tool, Vivado, from a host installation on
Linux x86-64 only. So there is no FPGA build in the Codespaces demo, on
Windows, without a Vivado installation, or in Booley's own CI. Yosys and
nextpnr need no licence and fit in the Sandbox Image, but they read
different constraints, report less, and offer fewer settings than Vivado.

## Decision

- **One Flow, two EDA tool sets.** The Target's `tool` selects them, as it
  selects the simulator for `sim`: `vivado`, or `nextpnr` for Yosys
  synthesis and nextpnr place and route. The part names the family; Lattice
  ECP5 comes first, then iCE40. The command, options, result table, report
  files, verdicts, Synth Waivers, `--baseline` and build reuse stay the
  same. Inside the Flow one seam holds what differs per tool set, and Vivado
  moves behind it first, with no change in behavior.
- **Native constraints.** Each tool set reads its own constraints fileset
  type: XDC for Vivado, LPF for ECP5, PCF for iCE40. The fileset's
  `file_type` names the format, never the file extension. Booley does not
  translate constraints between formats.
- **PASS means setup timing is met.** nextpnr reports no hold slack, so the
  result says it is not reported, never zero, and hold does not decide the
  verdict.
- **Profiles.** `balanced` runs the tools' defaults. A profile gets other
  options only when they reach its goal on most projects of the ECP5 parity
  corpus (see Verification; rule and results in
  [#8306](https://github.com/boldaxolotl/booley/issues/8306)). `compact`
  keeps Yosys from building LUTs wider than four inputs, which costs some
  Fmax. `max_frequency` is refused for `nextpnr`: no measured option raised
  Fmax by 3 % or more on most projects.
- **Out-of-context builds** run on ECP5 with nextpnr's experimental
  out-of-context mode. iCE40 has none, so they are refused there.
- **Repeatable runs.** Booley fixes and records the placer seed, and pins the
  thread count whenever a chosen setting makes results depend on it.
- **Provisioning.** nextpnr is built from source in the Sandbox Image, pinned
  and tracked by Renovate as Yosys is, and only the binary and the device
  database are copied into the image.
- **Frontend.** A `verilog` frontend reads plain Verilog with Yosys's own
  reader, beside `sv2v` and `slang`, for both `synth` and `fpga`. Defaults do
  not change.
- **Feature Flag.** The `nextpnr` tool set ships behind a Feature Flag
  ([ADR 0095](0095-gate-major-features-behind-feature-flags.md)).

## Verification

Numbers are not compared with Vivado. One contract suite runs against both
tool sets. Small designs with known answers pin counts and verdicts. An
internal parity corpus of open-source projects with their own nextpnr builds
runs each native build once as a golden copy, and Booley must reproduce it
exactly where the native build uses tool defaults and the `verilog` frontend.

## Considered Options

- **A portable clock specification.** Rejected: pin placement is
  per-family anyway, and translating XDC would accept constraints nextpnr
  silently ignores.
- **Infer the tool set from the part.** Rejected: a Xilinx part could later
  run on either tool set.
- **Ubuntu packages, OSS CAD Suite, or a separate image.** Rejected: apt
  versions are not pins, the suite bundles its own Yosys and libraries, and a
  separate image fails the goal of a standard-image build.
- **Guessed flag sets for every profile.** Rejected: a profile that changes
  nothing misleads.

## Consequences

- Numbers from the two tool sets are not comparable; a baseline compares
  within one tool set, and build reuse keys on the tool set and its versions.
- Synth Waivers read the Yosys netlist under `nextpnr`, as the synth Flow
  does ([ADR 0109](0109-waive-latches-and-loops-per-module.md)).
- The image-size contract grows by about one device database per family.
