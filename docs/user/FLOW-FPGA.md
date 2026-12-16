# FPGA implementation (`fpga`)

`fpga` synthesizes, places, and routes a Target for a specific FPGA part, then
reports resource use (LUTs, flip-flops, block RAMs, DSPs) and routed timing for
each clock. AMD Vivado runs the build. Use it to see whether the design fits the device
and meets its clocks, and to measure how an RTL change moves those numbers. A
build can take minutes to hours, so run [Lint](FLOW-LINT.md) and
[Simulation](FLOW-SIM.md) first; for a fast area and timing estimate without
an FPGA part, use [ASIC synthesis](FLOW-SYNTH.md). Power is not measured. For
what all Flows share (choosing Targets, options, logs, exit codes), see
[Running Flows](FLOW_REFERENCE.md).

## Running an FPGA build

1. **Get Vivado into the Sandbox.** Vivado 2025.2 is not in the standard
   Sandbox Image: a host administrator registers an installation and grants it
   to the Project, and Booley mounts it read-only into the Sandbox, where
   Vivado runs. This works only on a Linux x86-64 host. If your part needs a
   paid license, the grant also names a license profile; floating (FlexNet)
   licenses are experimental. Steps:
   [Commercial EDA provisioning](SANDBOX.md#commercial-eda-provisioning).
2. **Check for an FPGA Target.** `booley targets --for fpga` lists them. Each
   needs the FPGA part, the top module, and at least one XDC constraints file
   that defines your clocks and, for a full build, pin locations. The agent
   can write one if you tell it the part and the clocks; to add it yourself,
   name the Target `fpga_<subject>` and see
   [Timing constraints](#timing-constraints) and the
   [FPGA Target recipe](#fpga-target).
3. **Ask the agent**, naming the Target:

    > *"Run the FPGA build for `fpga_soc` and tell me LUTs and Fmax."*
    >
    > *"Compare `fpga_soc` resources and timing against `main`."*
    >
    > *"Try `fpga_soc` with the `max_frequency` profile and see if Fmax improves."*

4. **Read the result.** The agent reports utilization, timing, and the verdict
   for each Target, plus percentage changes against the baseline when you asked
   for a comparison.

To reproduce a run yourself inside the Sandbox:

```bash
booley flow fpga --target fpga_soc
booley flow fpga --target fpga_soc --ppa-profile max_frequency --baseline main
```

The Target's `flow_options` set how it is built. Some also have an option
that overrides the Target for one run; with `--baseline`, the override applies
to the baseline build too:

| Target setting | Option for one run | Effect |
|---|---|---|
| `part` | none | The FPGA part. Required. |
| `ppa_profile` | `--ppa-profile <compact\|balanced\|max_frequency>` | What to optimize for. Default: `balanced`. See [Optimization profiles](#optimization-profiles). |
| `out_of_context` | none | `true` builds the block without I/O buffers. Default: `false`. See [Out-of-context builds](#out-of-context-builds). |
| none | `--baseline <git-ref>` | Compare the Target against that revision and add the change in percent. Shared rules: [Running Flows](FLOW_REFERENCE.md#common-options). |
| none | `--no-cache` | Build again even when [an earlier build could be reused](#reusing-earlier-runs) and run `--baseline` fresh instead of reusing a stored [Measurement Run](METRIC-DRIVEN-DEVELOPMENT.md#measure-a-commit). |

## Reading results

A run you start yourself prints one row per Target, then the path of its log.
Example (Vivado):

```text
  Target     LUT      FF      BRAM   DSP   WNS        WHS        Fmax                  Time      Status
  ────────   ──────   ─────   ────   ───   ────────   ────────   ───────────────────   ───────   ──────
  fpga_soc   12,034   8,100   4      2     0.312 ns   0.045 ns   114.1 MHz [clk_sys]   1843.2s   PASS

  fpga_soc: log: .booley/build/flow-reports/fpga/3/artifacts/fpga_fpga_soc/run.log

RESULT: PASS
```

WNS and WHS are the worst setup and hold slack over all clocks. Fmax is that
of the slowest clock, derived from the clock period in your XDC and its setup
slack; with several clocks, the row names that clock. Time reads `cached` when
the build was [reused](#reusing-earlier-runs); a reused build prints no log.
With `--baseline`, a `baseline: <commit> (reused from Measurement Run <id>)` or
`baseline: <commit> (fresh)` line comes first and a second row under each Target
shows the LUT, FF, BRAM and DSP changes, such as `Δ -3.7%`.
Notes under the table list what the
[Synth Waivers](FLOW-SYNTH.md#synth-waivers) decided (`WAIVED`, `CRITICAL`
and `NOTE` rows), for a passing Target too; when Vivado fails, they also hold
the end of its output.

The run's files are under `build/flow-reports/` in the Booley Directory (or
`--report-dir`), in the numbered run directory (`fpga/3/` above):

| File | What it holds |
|---|---|
| `fpga/<N>/targets/<target>.json` | Per Target: `passed`, and under `metrics` the `lut_count`, `ff_count`, `bram_count` and `dsp_count`; `per_clock`, each clock's `period_ns`, `wns_ns`, `whs_ns`, `critical_path_ps` and `fmax_mhz`; and `latches`, `comb_loops` and `multi_driven`. On an `ERROR`, `infra_error` says why and `metrics.failure_output` holds Vivado's last output. With `--baseline`, `baseline_reused` and `baseline_measurement_run_id` record whether a stored Measurement Run was reused, `baseline_metrics` has the baseline's numbers, and on a fresh baseline run `baseline_metrics.log_path` points to the baseline run log at `.booley/build/edalize/fpga/<target>-baseline/run.log`. A copy of the newest run's file is kept as `fpga_<target>.json` beside `fpga/`. |
| `fpga/<N>/artifacts/fpga_<target>/run.log` | The build's output, followed by Vivado's placed utilization report and its routed timing-summary and DRC reports. |

For the rest of Vivado's output, such as the full timing paths or
checkpoints to open in the Vivado GUI, go to the build directory in your
checkout, `.booley/build/edalize/fpga/<target>/`. It holds the Vivado
project, with each stage's reports, logs and checkpoints under
`fpga_<target>.runs/synth_1/` and `fpga_<target>.runs/impl_1/`; the JSON
report lists these directories under `metrics.artifacts.live_dirs`. The next
build of the same Target overwrites them, and a `--baseline` build's are
deleted when the run ends. When a Flow starts, Booley deletes the directory
once no run has used it for 14 days (`[retention] build_trees_days`; see
[Cleaning up build folders](FLOW_REFERENCE.md#cleaning-up-build-folders)).

| Verdict | Meaning | Exit |
|---|---|---:|
| `PASS` | Routing completed, LUT and FF counts were found, setup and hold slack are both ≥ 0 on every clock, a [Synth Waiver](#synth-waivers-in-fpga-builds) accepts every latch and combinational loop, and there are no multi-driven nets. | `0` |
| `FAIL` | Vivado rejected the RTL (a syntax or port error), setup or hold slack is negative (`timing not met`), or the design has a latch or combinational loop that no Synth Waiver accepts, or a multi-driven net (`critical conditions`). | `1` |
| `ERROR` | No verdict: Vivado missing, crashed, or timed out; routing did not complete or reported no resource or timing numbers; a Target error such as a missing part or XDC; or a baseline that could not be compared. | `2` |

A timing violation is `FAIL`, unlike [ASIC synthesis](FLOW-SYNTH.md#reading-results),
where it is `WARN` by default: routed timing on a real part is the result
itself, not an estimate. A latch or combinational loop that no
[Synth Waiver](#synth-waivers-in-fpga-builds) accepts fails the build.

### Synth Waivers in FPGA builds

FPGA builds read the same `[[synth_waivers]]` list as
[synthesis](FLOW-SYNTH.md#synth-waivers), with the same rules: a waiver
names a module and accepts its latches or its loops, a loop passes only when
all its cells sit in one instance of a waived module, and a multi-driven net
always fails. Keep each intentional latch or loop in a wrapper module that
holds nothing else.

An FPGA build judges the netlist Vivado synthesizes, not the RTL as written:

- Booley keeps each waived module as its own block through synthesis, so
  Vivado does not optimize across its boundary.
- Unwaived modules can be flattened into the top module during synthesis, so
  a combinational loop inside an unwaived leaf module may be reported against
  the top module. Booley suppresses the ready-to-paste `[[synth_waivers]]`
  entry for a top-attributed loop so you do not waive the whole design; name
  the dedicated leaf wrapper module in `[[synth_waivers]]` (or run
  `booley flow synth` to see the unflattened module).
- A loop that an `ALLOW_COMBINATORIAL_LOOPS` constraint allows still needs a
  waiver.
- A latch or loop that Vivado removes is not seen, so it cannot fail the
  build.

A waiver does not set `ALLOW_COMBINATORIAL_LOOPS`. Vivado's
`write_bitstream` refuses a combinational loop unless a net on the loop
carries that property, so set it on each intentional loop in the Target's
XDC; a bitstream built outside Booley needs it too.

## FPGA Target

An FPGA Target selects the RTL plus an XDC constraints fileset for one part:

```yaml
CAPI=2:
name: acme:soc:top:1.0
filesets:
  rtl:
    files: [rtl/top.sv]
    file_type: systemVerilogSource
  fpga_constraints:
    files:
      - constraints/top.xdc: {file_type: xdc}
targets:
  fpga_soc:
    flow: generic
    flow_options:
      tool: vivado
      part: xc7a100tcsg324-1     # required
      ppa_profile: balanced      # compact | balanced (default) | max_frequency
      out_of_context: false      # default false
    filesets: [rtl, fpga_constraints]
    toplevel: top
```

The table under [Running an FPGA build](#running-an-fpga-build) explains each
option, and [Timing constraints](#timing-constraints) the XDC fileset. Keep
`tool: vivado`; other `flow_options`, such as `synth` or `pnr`, do not change
the build.

## Timing constraints

An FPGA Target reads its constraints from XDC files in a `file_type: xdc`
fileset. At least one file must create a clock; Booley adds no constraints of
its own, so the clock periods, I/O delays and pin locations you write are what
the build is timed and placed against. To declare the fileset, see the
[FPGA Target recipe](#fpga-target).

```tcl
# constraints/soc.xdc
create_clock -name clk_sys -period 8.0 [get_ports clk_i]
set_property PACKAGE_PIN E3 [get_ports clk_i]
set_property IOSTANDARD LVCMOS33 [get_ports clk_i]
```

A Target without XDC stops with an `ERROR` before Vivado starts. An XDC
without `create_clock` gives Vivado nothing to time against, so no slack is
reported and the run ends in `ERROR` (missing timing evidence). An
[out-of-context build](#out-of-context-builds) needs no pin locations.

## Optimization profiles

A profile states what to optimize for; it is not a guaranteed result.

| Profile | Optimizes for |
|---|---|
| `compact` | Fewer resources. |
| `balanced` (default) | Vivado's default trade-off. |
| `max_frequency` | Higher Fmax. |

Set it on the Target (`ppa_profile`) to make it stick, or with `--ppa-profile`
for one run.

## Reusing earlier runs

When every input matches an earlier passing build of this Target in this
checkout (sources, constraints, part, profile, parameters, Target options, and
tool versions), Booley reuses its results instead of running Vivado again; the
row shows `cached`. Pass `--no-cache`, or ask the agent for a fresh build, to
force a new one.

## Out-of-context builds

A block that is not a whole chip, such as an IP core with more ports than the
package has pins, cannot be placed with I/O buffers on real pins. Set
`out_of_context: true` on its Target: Vivado then synthesizes the block without
I/O buffers, so it places and routes for resource and timing numbers without a
pinout. Such a build produces no bitstream.

## Configuration (`[flows.fpga]`)

Besides the shared `enabled` and `timeout_ms` (default `7200000`, two hours
per Target build), FPGA implementation has no setting of its own in
`booley.toml`. List intentional latches and loops as
[Synth Waivers](#synth-waivers-in-fpga-builds).

Everything about how the design is built lives on the Target in the `.core`
file, not in `booley.toml`: see the [Target settings](#running-an-fpga-build)
and the full [FPGA Target recipe](#fpga-target), with its XDC
fileset. How the Flow picks RTL and constraint files:
[Fileset file types](TARGETS.md#fileset-file-types).
