# ASIC synthesis (`synth`)

`synth` maps a Target's RTL to the standard cells of a cell library, the
[open 45 nm library](SUPPORTED-EDA-TOOLS.md), and
reports area, cell count, per-clock timing and Fmax. It also fails the run on
structural problems such as unintended latches and combinational loops. Use it
while you change RTL to see whether a change makes the design smaller or
faster, usually by comparing against another revision. It is an estimate, not
sign-off: there is no clock tree, no routing and a single process corner, wire
delays are estimated from placement, and power is not measured. Trust the
direction and rough size of a change between two runs; expect absolute numbers
to differ from your foundry flow. For what all Flows share (choosing Targets,
options, logs, exit codes), see [Running Flows](FLOW_REFERENCE.md).

## Running synthesis

1. **Check for a synthesis Target.** `booley targets --for synth` lists
   them. Each needs a timing constraints file that defines at least one
   clock. Project Setup normally creates both; to add them yourself, name the
   Target `synth_<subject>` and see [Timing constraints](#timing-constraints)
   and the [Synthesis Target recipe](#synthesis-target).
2. **Ask the agent**, naming the Target and, to compare, a git revision:

    > *"Synthesize `synth_core` and compare area and Fmax with `main`."*
    >
    > *"Try the `max_frequency` profile on `synth_core` and tell me what Fmax it reaches."*

3. **Read the result.** The agent runs synthesis at the current code and,
   when you gave a revision, again at that revision, then reports the area,
   timing and verdict of each Target with the change in percent.

To reproduce a run yourself inside the Sandbox:

```bash
booley flow synth --target synth_core --baseline main
```

The Target's `flow_options` set how it is built. Most also have an option that
overrides the Target for one run; with `--baseline`, the override applies to
the baseline build too:

| Target setting | Option for one run | Effect |
|---|---|---|
| `synth_mode` | `--synth-mode logical` | `physical` (default) runs placement and timing; `logical` stops after mapping. The option lowers a physical Target to logical for one run; it cannot raise a logical Target. See [Fast logical estimates](#fast-logical-estimates). |
| `ppa_profile` | `--ppa-profile <compact\|balanced\|max_frequency>` | What to optimize for. Default: `balanced`. See [Optimization profiles](#optimization-profiles). |
| `flatten` | `--flatten` / `--no-flatten` | Flatten the hierarchy before mapping, or keep it. Default: flatten. See [Finding where the area is](#finding-where-the-area-is). |
| `frontend` | `--frontend <sv2v\|slang\|verilog>` | How the RTL is read. Default: `sv2v`; use `slang` when it fails, or `verilog` for plain Verilog without conversion. See [RTL frontend](#rtl-frontend-sv2v-vs-slang). |
| `slang_options` | none | Options passed unchanged to the `slang` frontend. Add `--single-unit` when the RTL relies on macros from a header included only once at the top of the file list. |
| `advanced_settings_yosys`, `advanced_settings_openroad` | expert options (`booley flow synth --help`) | Override single settings of the profile. See [Optimization profiles](#optimization-profiles). |
| none | `--baseline <git-ref>` | Also synthesize the Target at that revision and add the change in percent to every row. Its timing reports are kept beside the current run's; the JSON report names both. Shared rules: [Running Flows](FLOW_REFERENCE.md#common-options). |
| none | `--no-cache` | Run OpenROAD even when [its results could be reused](#reusing-earlier-runs), and store the new results instead. |

## Reading results

The run prints one row per Target. Example (Yosys and OpenROAD), with
`--baseline main`:

```text
baseline: main
  Target       Area                      Δ       Crit path   Δ       Fmax          Setup slack   Time    Status
  ──────────   ───────────────────────   ─────   ─────────   ─────   ───────────   ───────────   ─────   ──────
  synth_core   45.2 kGE (36,069.6 µm²)   +2.7%   2,380 ps    +3.5%   420.168 MHz   +0.120 ns     61.0s   PASS

  synth_core: 12,345 cells, hold slack +0.020 ns, reg2reg Fmax 420.168 MHz
  synth_core: worst reg2reg path: u_ctrl.state[1] -> u_core.acc[95], slack +0.120 ns, 41 levels; full path: .booley/build/flow-reports/synth/3/artifacts/synth_synth_core/timing/reg2reg.rpt
  synth_core: log: .booley/build/flow-reports/synth/3/artifacts/synth_synth_core/run.log

RESULT: PASS
```

| Column | Meaning |
|---|---|
| Area | Cell area in kGE (thousands of NAND2 gates of the same area) and µm². |
| Crit path | Delay of the worst path on the slowest clock that has one, in ps. |
| Fmax | Highest frequency that clock's worst path would meet; the clock is named when there are several. |
| Setup slack | Worst setup slack across clocks; negative means the constraints are not met. |
| Δ | With `--baseline`: change from the baseline. |

Each clock's critical path is its period minus the setup slack of its worst
path, and its Fmax is 1 divided by that critical path. The register-to-register
Fmax is derived the same way from the worst path between registers, using the
period of the clock that path ends on. Only the clocks a path actually runs on
count: a clock that times no path changes none of these numbers. When the worst
path starts on one clock and ends on another, no period applies to it, so
Booley shows its slack and leaves out the critical path and Fmax; for the
register-to-register path, the note below the table shows its slack instead.

Below the table come the cell count, worst hold slack, the register-to-register
Fmax, a warning count with the log path, and any failure reason. In physical
mode, a line also names the worst path between registers: the register it
starts at, the register it ends at, its slack, the number of cells between them
(levels), and the report that holds the full path. A register is named by the
net it drives, so you can find it in the RTL (a register whose outputs have no
net shows its cell name). When the worst path of the whole
design is a different one, a second line names that path too. When the
worst path starts at an input or ends at an output, a note says so: such a
path's slack depends on the input and output delays in your constraints, not on
the logic between registers, so fix those constraints rather than the RTL.
In physical mode, another note appears when some endpoints or ports are
[unconstrained](#timing-constraints): it gives the number of unconstrained
endpoints, of inputs and of outputs without a delay, and the log path, where
the full lists are. It does not change the verdict.

Everything else is in the run's numbered directory (`synth/3/` above; see
[Reading results](FLOW_REFERENCE.md#reading-results) for where it lives):

| File | What it holds |
|---|---|
| `targets/<target>.json` | The Target's results as JSON, all under `implementation`: the numbers of the table under `metrics`, the structure counts and the named worst paths (`worst_paths`) under `conditions` and, with `--baseline`, the baseline's numbers under `comparison`. `recipe.snapshot.synth_mode_override` (`declared`, `effective`) appears when `--synth-mode` lowered the Target for this run. |
| `artifacts/synth_<target>/run.log` | The full Yosys and OpenROAD output: every warning and error. |
| `artifacts/synth_<target>/timing/` | The STA reports, physical mode only (see [`timing_report_paths`](#configuration-flowssynth)). |
| `artifacts/synth_<target>/baseline_timing/` | With `--baseline` (fresh baseline run): the baseline run's STA reports. Absent when the baseline was reused from a stored Measurement Run. |

For the rest of the EDA tools' output, such as the netlist and OpenROAD's
intermediate files, go to the build directory in your checkout,
`.booley/build/edalize/synth/<target>/synth/`. The next run of the same
Target overwrites it, and when a Flow starts, Booley deletes it once no run
has used it for 14 days (`[retention] build_trees_days`; see
[Cleaning up build folders](FLOW_REFERENCE.md#cleaning-up-build-folders)).

`build/flow-reports/synth_<target>.json`, next to `synth/`, is a copy of the
latest run's `targets/<target>.json`.

| Verdict | Meaning | Exit |
|---|---|---:|
| `PASS` | Synthesis finished, the netlist is clean, timing is met. | `0` |
| `WARN` | Timing is violated or the EDA tools reported actionable warnings. | `0` |
| `FAIL` | The design cannot be synthesized; it has a latch or combinational loop that no [Synth Waiver](#synth-waivers) accepts, or a multi-driven net; the final netlist has logic that never became cells, or a tristate port with no tristate buffer in the cell library; or timing is violated while `fail_on_timing_violation = true`. | `1` |
| `ERROR` | No verdict: missing constraints, bad configuration, timeout, out of memory, or a crash. | `2` |

A timing violation is `WARN` by default, unlike an
[FPGA build](FLOW-FPGA.md#reading-results), where it is `FAIL`: synthesis
timing is an estimate, and early constraints are often placeholders. Set
[`fail_on_timing_violation`](#configuration-flowssynth) to make it `FAIL`.

Warnings known to be harmless, and warnings Yosys reports against your own
source lines, are counted but don't cause `WARN`. Loop and multi-driven
warnings don't cause `WARN` either: the structure check fails each
multi-driven net and each latch or loop no [Synth Waiver](#synth-waivers)
accepts.

### Tristate buses

A tristate bus is not a multi-driven net. Write each driver as
`en ? data : 'z`: a `case` or `if` that assigns `'z` in only one branch can
silently become an always-driven signal.

- A bus that stays inside the design becomes ordinary logic.
- A tristate that drives a top-level `inout` or `output` port maps to the cell
  library's tristate buffer, and its area is counted.
- If the cell library has no tristate buffer, the run fails and names the
  ports. Drive those ports without high impedance.
- With flatten off (`--no-flatten`), drivers in different submodule instances
  on one net still fail as multi-driven. Keep flatten on (the default).

### Finding where the area is

Ask the agent to rerun the synthesis with `--no-flatten` and read the
breakdown the run prints below its result row. It lists up to 10 modules,
largest first, with each module's own cells times its instances in kGE and
µm², its share of the design, and its instance count when above 1:

```text
  lite: NOTE -- area by module, pre-placement Yosys mapped area with hierarchy kept (differs from a flattened run and, in physical mode, from the Area column):
    leaf: 0.1 kGE (80.864 µm²), 72.4%, 4 instances
    dut: 0.0 kGE (18.088 µm²), 16.2%
    mid: 0.0 kGE (12.768 µm²), 11.4%, 2 instances
```

The numbers are Yosys mapped area before placement, so they differ from a
flattened run and, in physical mode, from the Area column. Keeping hierarchy
with `slang` is experimental.

### Measuring the logic that feeds critical endpoints

After a physical synthesis run, ask the Developer Agent to use OpenROAD and the
run's register-to-register timing report to trace the logic feeding the most
timing-critical endpoints. Ask for the cell count and area of each fan-in cone,
and keep hierarchy if you want to identify the modules involved.

## Synth Waivers

A latch or a combinational loop fails the run unless a Synth Waiver accepts
it. Most are mistakes, such as a signal an `always_comb` block assigns in
only some branches. A few are on purpose, such as the latch in a clock gate
or the loop of a ring oscillator. A Synth Waiver lets one module hold them,
with the reason, in `.booley/config/booley.toml`; it is reviewed and merged
like any other change:

```toml
[[synth_waivers]]
module = "icg_wrap"   # the module name in the RTL, not an instance name
kind = "latch"        # latch or comb_loop
reason = "Clock gate: the latch holds the enable while the clock is high"

[[synth_waivers]]
module = "ring_osc"
kind = "comb_loop"
reason = "Ring oscillator for the entropy source"
```

A waiver accepts every latch, or every loop, in every instance of its module,
in every Target, in synthesis and in
[FPGA builds](FLOW-FPGA.md#synth-waivers-in-fpga-builds). A loop belongs to
the deepest instance that holds all its cells, so a loop through several
instances inside one module is the loop of that module. A waiver never
accepts:

- A loop whose deepest instance holding all its cells is not an instance of a
  waived module. A loop through two sibling instances in the top module
  belongs to the top module, even when both instances' modules are waived. A
  loop wholly inside a child instance belongs to the child, so waiving the
  parent does not accept it.
- A latch or loop Booley cannot trace to a module.
- A multi-driven net. Fix its drivers.

Put each intentional latch or loop in a small wrapper module that holds
nothing else, and waive that module. A waiver also accepts a second,
accidental latch or loop in the same module; a module that holds nothing
else is small enough to check by eye.

A ring oscillator whose stages must be separate instances is waived through
the module that holds only those instances, not through the stage modules:

```systemverilog
module ring_osc (input logic en, output logic y);
  logic s0, s1, s2;
  nand2 u_nand (.a(s2), .b(en), .y(s0));
  inv u_inv0 (.a(s0), .y(s1));
  inv u_inv1 (.a(s1), .y(s2));
  assign y = s0;
endmodule
```

The `ring_osc` waiver above accepts this loop, which runs through three
instances. Waiving `nand2` and `inv` does not.

Synthesis judges the RTL as you wrote it, before optimization: a latch or
loop that optimization later removes still fails unless a waiver accepts it.

Under the Target's row, the run lists what the waivers decided:

- `WAIVED`: an accepted latch or loop, with the waiver's reason.
- `CRITICAL`: a latch, loop or multi-driven net that fails. When a waiver
  could accept it, a ready-to-paste `[[synth_waivers]]` entry follows. Add it
  only if the structure is intended, and replace its `TODO` reason. For a loop
  through instances in the top module, a hint to move the loop into a wrapper
  module follows instead, because a top-module waiver would accept every loop
  there.
- `NOTE`: a waiver that matched nothing in this Target. It does not change
  the result.

## Synthesis Target

A synthesis Target selects the RTL plus an SDC timing-constraints fileset. The
`flow_options` after `arch` are optional. The uncommented ones show their
defaults; the commented ones have no default and show examples:

```yaml
CAPI=2:
name: acme:ip:core:1.0
filesets:
  rtl:
    files: [rtl/core.sv]
    file_type: systemVerilogSource
  timing_constraints:
    files:
      - constraints/core.sdc: {file_type: SDC}
targets:
  synth_core:
    flow: generic
    flow_options:
      tool: yosys
      arch: xilinx               # required by Edalize; Booley ignores it
      synth_mode: physical       # physical (default) | logical
      ppa_profile: balanced      # compact | balanced (default) | max_frequency
      flatten: true              # default true
      frontend: sv2v             # sv2v (default) | slang | verilog
      # slang_options: [--single-unit]   # raw options for the slang frontend
      # advanced_settings_yosys: {abc_recipe: balanced}   # expert settings nest here
      # advanced_settings_openroad: {utilization_pct: 50}  # physical mode only
    filesets: [rtl, timing_constraints]
    toplevel: core
```

The table under [Running synthesis](#running-synthesis) explains each option.
The SDC fileset is described under [Timing constraints](#timing-constraints).
To keep a large RAM from distorting results, swap in a Memory Timing Surrogate
with a define and a synthesis-only fileset, not a Target option; see
[Large memories](#large-memories).

## Timing constraints

A synthesis Target reads its timing constraints from SDC files in a
`file_type: SDC` fileset. At least one file must create a clock; Booley adds
no constraints of its own, so the clock periods and I/O delays you write are
what the timing numbers mean. A path that starts at an input without
`set_input_delay` or ends at an output without `set_output_delay` is not timed,
and neither is any other unconstrained endpoint, so the numbers cover only the
constrained paths. To declare the fileset, see the
[Synthesis Target recipe](#synthesis-target).

```tcl
# constraints/core.sdc
create_clock -name clk_i -period 2.5 [get_ports clk_i]
set_input_delay  -clock clk_i 0.0 [all_inputs]
set_output_delay -clock clk_i 0.0 [all_outputs]
set_false_path -from [get_ports test_mode_i]
```

Files load in the order the Target lists them. A Target without SDC stops with
an error before synthesis starts, and one whose SDC creates no clock stops
with an `ERROR` when the constraints are read. Booley sets no fanout limit: the
library's limit applies, or 50 when it sets none. If very high-fanout nets
dominate timing, set your own with `set_max_fanout <n> [current_design]`.

## Optimization profiles

A profile states what to optimize for. Set it on the Target as
`ppa_profile`, or try one for a single run with `--ppa-profile`:

| Profile | Intent | Mapping recipe (`--abc-recipe`) | Placement utilization / density | Setup repair (physical mode) |
|---|---|---|---|---|
| `compact` | Smaller area. | `default` | 40% / 0.65 | Gate cloning off, no setup margin, OpenROAD's default share of violating endpoints |
| `balanced` | Default trade-off. | `balanced` | 50% / 0.80 | Gate cloning off, no setup margin, OpenROAD's default share of violating endpoints |
| `max_frequency` | Higher Fmax. | `balanced` | 40% / 0.70 | Gate cloning on, 0.2 ns setup margin, all violating endpoints |

`max_frequency` maps like `balanced` and adds stronger setup repair, which
runs in physical mode only, so in logical mode it gives the same netlist as
`balanced`. Set `--abc-delay-ps` yourself to map to a target under any
profile.

A profile states intent, not a guaranteed result; compare runs to see which
suits your design. Name the profile on the Target so results stay comparable over
time. `--ppa-profile` replaces any expert settings on the Target for that run,
so you see the clean profile.

For tuning experiments, expert options override single settings of the
profile. A custom `--abc-script` starts with `+` and needs `{D}` where the
delay target goes (`+strash;map,{D}`); without it the script ignores
`--abc-delay-ps`. `--abc-recipe fast` is a shortened `balanced` script and
does not map for speed. `booley flow synth --help` and the
[CLI reference](CLI-REFERENCE.md#booley-flow-synth) list the expert options.
Pass one for a single run, or set it on the Target: drop the leading
`--`, write the name with underscores, and nest the Yosys mapping options
(`abc_*` and `generic_abc_before_mapping`) under `advanced_settings_yosys` and
the placement and repair options under `advanced_settings_openroad`. An option
given for one run beats the Target's `flow_options`. `--ppa-profile` for one
run drops the Target's expert settings, while expert options on the same
command line still apply.

```yaml
flow_options:
  ppa_profile: balanced
  advanced_settings_yosys: {abc_recipe: default}
  advanced_settings_openroad: {utilization_pct: 60, gate_cloning: true}
```

The `advanced_settings_openroad` options apply in physical mode only; a
logical-mode Target that sets them is rejected. How many paths the timing
reports list is a project setting, not a Target setting; see
[Configuration](#configuration-flowssynth).

After changing the mapping options, rerun the baseline with the same options;
otherwise the comparison mixes two recipes.

## Reusing earlier runs

In physical mode Yosys always runs. OpenROAD, usually the slow part, is skipped
when the frontend is the same and everything OpenROAD reads (the netlist Yosys
wrote, the library and SDC, the tool and image versions) matches this Target's
last completed run in this checkout. The run then says it was reused and reports
that run's numbers, which count like a fresh run. A comment-only or
testbench-only RTL edit usually gives the same netlist and reuses; a changed
clock period, or any logic change that alters the netlist, runs OpenROAD again.
An SDC with Tcl beyond plain
constraint commands, a run outside the Sandbox, a library that includes other
files, and a preloaded library (`LD_PRELOAD`) always run OpenROAD. Booley
deletes the stored results once no run has used the Target for 14 days. Pass
`--no-cache`, or ask the agent for a fresh run, to run OpenROAD anyway, run
`--baseline` fresh instead of reusing a stored Measurement Run, and replace the
stored results.

## Fast logical estimates

By default a Target runs physical synthesis: mapping, then placement, timing
repair and timing analysis. Set `synth_mode: logical` on the Target to stop
after mapping. It runs much faster and needs no SDC, and reports mapped area
and an estimated Fmax from the longest chain of mapped logic. Both are usually
optimistic. The Fmax ignores placement and wires; every run prints that
warning, and the Crit path column reads `logical estimate`. The area and cell
count leave out the buffers and larger cells that timing repair adds in
physical mode.
Use logical mode for quick area trends on large designs, and physical mode
whenever timing matters. `--synth-mode logical` runs one logical pass on a
physical Target. Screen with it for area-only exploration. Run physical for
timing, Fmax, changes on the critical path, and anything you measure or report.
The run still needs the Target's SDC and checks the Target's OpenROAD settings,
but does not apply them; a physical run afterward is unaffected. With
`--baseline`, the baseline runs logical too and a stored Measurement Run is
not reused.

## Large memories

`synth` does not synthesize memories. The cell library has no SRAM or
register-file macros, so Yosys would build every RAM out of flip-flops and
logic, and a large one would swamp the area and timing of the rest of the
design. For a design with large memories, `synth` measures the logic around
them instead. Results leave out each memory's own area, contents and internal
timing; add the macro's figures from its datasheet when you need a total.

Project Setup decides how each memory is handled. Its plan (Step 0, see
[Setup](SETUP.md#2-run-the-setup-skill)) lists every
memory it finds in a synthesis Target and picks one of:

- **Kept at the boundary:** the memory is outside the synthesized top, so its
  ports are the top's ports and the SDC constrains them.
- **Replaced by a surrogate:** Setup writes a Memory Timing Surrogate and wires
  it into the synthesis Target (Step 2).
- **Blocked:** no safe way to swap the memory out, for example an asynchronous
  read or a multiport memory with independent clocks. The plan marks that
  synthesis Target red until you resolve it.

You write a surrogate by hand only for a memory added after setup, or ask the
agent to do it with the same rules.

A Memory Timing Surrogate is a small standard-cell stand-in that keeps the
memory's ports, latency, reset behavior and data dependence but not its
capacity. The Target selects it with a define and a synthesis-only fileset,
so simulation and lint keep the real memory:

```yaml
# <design>.core
filesets:
  synth_memory:
    files:
      - synth/ram_surrogate.sv: {file_type: systemVerilogSource}
parameters:
  SYNTH_MEMORY_SURROGATE: {datatype: bool, paramtype: vlogdefine, default: true}
targets:
  synth_core:
    filesets: [rtl, timing_constraints, synth_memory]
    parameters: [SYNTH_MEMORY_SURROGATE]
```

Every read-data bit of a valid surrogate depends, through registers only, on
the write data, address, write enables and byte enables, with no combinational
write-to-read arc. A surrogate whose read data depends only on the address or
on constants lets synthesis delete the surrounding logic, so area and timing
look better than they are. Project Setup checks each surrogate it writes with
a no-pruning probe: synthesis with the surrogate must keep the same flip-flops and nearly the
same logic as synthesis with the memory left out.

## RTL frontend (sv2v vs slang)

Yosys reads the RTL through one of three frontends. Set it on the synthesis
Target as `flow_options.frontend`, or override it for one run with
`--frontend`:

- **`sv2v`** (default): converts SystemVerilog to plain Verilog first, then
  Yosys reads that.
- **`slang`**: Yosys reads SystemVerilog directly. It needs Yosys 0.67 or
  newer, which the standard image meets; see
  [the image versions](SUPPORTED-EDA-TOOLS.md#versions-in-the-sandbox-image).
- **`verilog`**: Yosys reads plain Verilog sources directly, with no
  conversion. A SystemVerilog RTL source file (`file_type:
  systemVerilogSource`) ends in `ERROR`; testbench files and include headers do
  not count.

For SystemVerilog, stay on `sv2v` unless it fails. Use `slang` when the design
puts parameterized interfaces on module ports, or reads an interface's
parameters hierarchically (`localparam KEEP_W = s_axis_tx.KEEP_W`); sv2v cannot
convert either. All frontends feed the same mapping and timing steps, so the
choice does not change how area and timing are measured.

Neither SystemVerilog frontend handles everything, so when one rejects the
design, try the other. Known failures and workarounds:
[under `slang`](TROUBLESHOOTING.md#rtl-simulates-cleanly-but-synth-rejects-it-under-slang)
and [after `sv2v`](TROUBLESHOOTING.md#yosys-rejects-transpiled-verilog-after-sv2v-succeeds).

Assertions: `sv2v` drops SVA, `slang` reads it but Booley removes it before
mapping, and `verilog` takes plain Verilog only, which has no SVA, so no
frontend puts assertions into the netlist. If the design can switch
its assertions off with a define (such as `NO_ASSERTIONS`), set that define on
the synthesis Target anyway; it keeps the frontend's work small.

## Configuration (`[flows.synth]`)

Besides the shared `enabled` and `timeout_ms` (default `1800000`, 30 minutes
per Target), synthesis has two settings:

```toml
[flows.synth]
timeout_ms = 5400000
fail_on_timing_violation = false   # true: timing violations are FAIL (exit 1)
timing_report_paths = 10           # worst paths listed per timing report
```

List intentional latches and loops as [Synth Waivers](#synth-waivers).

Keep `fail_on_timing_violation = false` while the constraints are
placeholders. Turn it on once they are real, so a CI step that reads only the
exit code doesn't treat a design missing timing as success.

`timing_report_paths` (integer, at least 1; a smaller value stops the run
with a configuration error) sets how many paths the timing reports in
`artifacts/synth_<target>/timing/` list: `overall.rpt` and `overall.csv.rpt`
(setup), `hold.rpt` (hold / min-delay), the `pre_repair` setup pair (written
only when timing repair runs), and `reg2reg.rpt` (setup between registers,
only when the design has registers). Each lists the worst path to each of
the N worst endpoints, worst first; a design with fewer paths lists those it
has. Worst setup and hold slack, critical path, Fmax, and the verdict still
come from the single worst path.

Everything about how the design is built lives on the Target in the `.core`
file, not in `booley.toml`: see the [Target settings](#running-synthesis) and
the full [Synthesis Target recipe](#synthesis-target), with its SDC
fileset.
