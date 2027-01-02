# FPGA builds with Yosys and nextpnr

Hunt bugs in the `fpga` Flow's `nextpnr` tool set (Lattice ECP5 and iCE40):
above all a **PASS the design did not earn**. nextpnr judges few paths between
two clocks and gives some of them too much time, so Booley works out the slack
itself, and a mistake there is silent. The areas build small designs whose
slack you work out by hand, and two open-source board projects whose own
Makefile is the reference. Everything runs in the Sandbox and needs no license.
The `booley-qa-run` skill runs this mission. Host-provisioned Vivado is
[taxi](../taxi/MISSION.md)'s area 14.

## Pins and prerequisites
- Booley: the candidate under test (set by the run skill; not pinned here).
- Fixture Project: `fixtures/project/`. One register-to-register path crosses
  from clock `f` to clock `g` through a multiplier; each `fpga_*` Target makes
  `f` and `g` another way, once per family. `synth_crossing` gives the same RTL
  to `booley flow synth`.
- Boards: https://github.com/YosysHQ/picorv32 @
  `ef203c2b0a3fb793280f5114941416c425c5b461` (PicoSoC, iCE40 HX8K) and
  https://github.com/YosysHQ/prjtrellis @
  `8e1feb3a8f8740962c409f85dc2e90bc2b178306` (ULX3S `hello`, ECP5),
  without submodules.
- Sandbox: `nextpnr-ecp5 --version`, `nextpnr-ice40 --version` and `yosys -V`
  answer in it. Any host that runs the Sandbox will do, Windows included. No
  agent CLI credentials are needed.
- Every Project of this mission has this in its `booley.toml`:

  ```toml
  [flows.sim]
  enabled = false
  [flows.lint]
  enabled = false
  [flows.synth]
  enabled = true
  [flows.fpga]
  enabled = true
  ```

  The board Projects disable `synth` too.
- Feature Flag: if the candidate refuses `tool: nextpnr` with this file, it
  still has the `fpga-nextpnr` flag. Add the lines below, and note it in
  `log.md`. If Booley refuses the flag as unknown, leave them out.

  ```toml
  [features]
  enable = ["fpga-nextpnr"]
  ```

- Budget: 4 h: 240 area minutes (no contingency). Areas run in priority order;
  log areas not reached as skipped. Fixture builds take seconds, PicoSoC about
  a minute.

## Mission-specific rules
- **What is right.** The user docs. They do not cover `nextpnr` while the flag
  exists; then it is
  [ADR 0115](../../../docs/adr/0115-run-the-fpga-flow-on-yosys-and-nextpnr.md)
  and the limits listed in
  [#8309](https://github.com/boldaxolotl/booley/issues/8309), and missing user
  docs are not a finding.
- **Predict, then build.** Write the budget and the expected verdict in
  `log.md` before the build that is judged. Never take them from Booley's table
  or source.
- **Skip what CI pins.** `tests/docker/test_sandbox_ecp5_e2e.py` and
  `tests/ecp5_corpus/` hold designs with known answers. Read their names once,
  then try other designs: a repeat of one of them finds nothing.
- **Start each area clean.** Area 1 ends with a commit of a Project that
  builds. Every later area works in its own worktree or copy of that commit, so
  an area still runs when an earlier one broke or was skipped.
- Change copies, never the fixture or upstream files. Keep each design that
  gives a wrong verdict, with its `.core`, constraints, `report.json` and
  `nextpnr.log`, in `evidence/`.

### Working out the slack
1. **Budget:** the shortest time from a launching edge of `f` to the next
   capturing edge of `g`, from the waveforms of the two clocks. Write it as a
   share of the `clk` period, before any build.
2. **Path:** nextpnr's own delay for the crossing. It exists only after a
   build, so build once at any rate and read it in
   `.booley/build/edalize/fpga/<target>/`:

   ```sh
   jq -r '.critical_paths[] |
     "\([.path[].delay] | add) ns  \(.from) -> \(.to)"' report.json
   ```

3. **Bracket it:** pick one rate whose budget is about 30 % below that path
   (must be `FAIL`) and one about 30 % above (must be `PASS`, if nothing else in
   the design misses its time or fails the structure checks). Write both
   verdicts down, then build.
4. **Slack** = budget − path, with the path of *that* build: another rate,
   frontend or source gives another path. The Target's WNS is the smallest
   slack over all constrained paths, so a WNS more than 0.01 ns above this one
   is a finding. A WNS below it needs another path that explains it; on a
   derived clock up to 1 % can be rounding, because nextpnr logs its rate with
   one decimal.

In a design with a latch or a combinational loop the path list may be
incomplete, so there only a WNS above budget − path is a finding.

## Areas

### 1. setup — Projects, discovery and Doctor (~30 min)
Intent: a Project gets from nothing to a first ECP5 and iCE40 build.
Try:
- Make a Project from a copy of `fixtures/project/`: `git init`, `booley init`,
  the `booley.toml` above; commit, then `booley session up`.
- `booley targets --for fpga` lists ten Targets; `booley targets <name>`
  resolves one of each family; `--dry-run` names the part, sources, constraints
  and profile, and builds nothing.
- Build `fpga_ecp5_same` and `fpga_ice40_same`, then both in one command. Check
  the table, `fpga_<target>.json` in the newest report and the tools' own
  output against each other: WNS and Fmax from `report.json`, and the counts
  from `run.log`. iCE40 LUTs and flip-flops are Yosys's final `SB_LUT4` and
  `SB_DFF*` counts; nextpnr's `ICESTORM_LC` counts packed cells. Hold slack
  reads `not reported`, never a number.
- `booley doctor`, then `booley doctor --deep --skip-agent-checks`. The two
  `same` Targets and `synth_crossing` carry the Doctor mark, so deep Doctor
  builds them, and a small ECP5 design of its own. Break the part of a marked
  Target, then its constraints fileset, and rerun: each time Doctor fails and
  names that Target.
- Add a `tool: vivado` Target to a copy. The nextpnr Targets still list, build
  and pass without a Seat Cap or a Vivado installation.
- Only if the candidate has the flag: without it a `nextpnr` Target is refused
  with the accepted `tool` values. Apart from repeating what the Target says,
  the output does not mention nextpnr.
- Commit the Project that builds.
Look for: a Target that builds but does not resolve, Doctor clean on a broken
Target, advice that only fits Vivado (XDC, license, host provisioning).

### 2. clocks — Paths between related clocks (~75 min)
Intent: every path gets the time its clocks really leave it, or the output says
that it was not judged.
Do first:
- Bracket the fixture Targets. Constrain `clk` and, except for `same` and
  `inverted`, `g` (`FREQUENCY NET "g"` or `set_frequency g`). The rates below
  fit the delays at the time of writing; move them if the path moved:

  | Target suffix | Budget in `clk` periods | ECP5 `clk` MHz, FAIL / PASS | iCE40 `clk` MHz, FAIL / PASS | `g` |
  |---|---|---|---|---|
  | `same` | 1 | 150 / 80 | 100 / 56 | none |
  | `inverted` | 1/2 | 90 / 40 | 50 / 28 | none |
  | `muxed` (`clk` or its inverse) | 1/2 | 90 / 40 | 50 / 28 | as `clk` |
  | `gated` (enable from a falling edge) | 1 | 150 / 80 | 100 / 56 | as `clk` |
  | `divided` (one flip-flop) | 1 | 150 / 80 | 100 / 56 | half of `clk` |

- Two outputs of one PLL at 3:2, on one family: derive the shortest distance
  between their edges, then bracket.
- One register on a falling edge inside a cell: at the pad (ECP5 output
  register, `SB_IO`), DDR output (`ODDRX1F`, `SB_IO` with `D_OUT_1`), or a RAM
  read on the falling edge (`SB_RAM40_4KNR`). Move the same register into the
  fabric: the budget is the same, the path is not, so judge each build by its
  own.
- Turn one fixture crossing around (`g` to `f`), and give both clocks long
  paths of their own, so that the crossing is not the only candidate for WNS.
Then pick from these, each with its budget written first:
- Clocks: a PLL output against its input; `CLKDIVF`; an iCE40 PLL with
  `GENCLK_HALF`; a mux of two PLL outputs; a clock that goes through two
  modules and an inverter in each; a path launched on a falling edge of one net
  and captured on another net. A divider by 3, a counter bit, or a gated copy of
  a divided clock only once
  [#8646](https://github.com/boldaxolotl/booley/issues/8646) is closed.
- A crossing into a clocked cell nextpnr has no timing for, such as `SB_MAC16`
  on an UP5K: a note says what was not judged.
- Leave one clock unconstrained, then all. Each is named as unconstrained, and
  none reports slack. Compare with the same clock at an explicit 12 MHz,
  nextpnr's own default. Two independent input clocks are not judged against
  each other.
- Names: a clock in a vector bit (`clks[1]`), in a `[0:3]` vector, in a
  generate block, with an escaped name, or named like one of nextpnr's own
  (`g_$glb_clk`). The name in the report is one the RTL has.
- Rebuild one failing design with `frontend: sv2v`, `slang` and `verilog`. The
  budget stays; each verdict must fit the path of its own build.
Look for: `PASS` where the hand budget is missed, slack above budget − path, a
`FAIL` on a path that has the time, a skipped crossing with no note, one clock
reported twice or under a wrong name.

### 3. structure — Latches, loops and Synth Waivers (~25 min)
Intent: a latch or loop fails until a Synth Waiver accepts it, and a waived one
does not hide a timing miss.
Try, on both families:
- A latch-based clock gate in a module of its own: unwaived it is `FAIL`, exit
  1, with a ready-to-paste `[[synth_waivers]]` entry; paste it and the build
  passes and prints the waiver's reason. Then bracket a path into the gated
  clock that is not one CI holds.
- Waive a module that is parameterized and instantiated twice with different
  parameters, inside a generate loop, or that also holds ordinary registers.
  Every instance is covered, and a latch in a neighbor module still fails.
- A loop through a clock buffer, and one through two instances under one
  wrapper.
- Misspell the waiver's module or swap its `kind` after a pass: no cached pass.
  An unused waiver gets a `NOTE` and changes no verdict.
- The same RTL through `booley flow synth --target synth_crossing`, with your
  clocks file in its `same` fileset. Every module `fpga` names, `synth` names
  too. `synth` may name more, because it judges the RTL as written and `fpga`
  what its tools build
  ([ADR 0109](../../../docs/adr/0109-waive-latches-and-loops-per-module.md)).
Look for: a waived module dissolved into its parent, a pasted entry that does
not match, a latch lost by one frontend only, a latch or loop count that
changes with a waiver.

### 4. boards — Real projects against their own build (~45 min)
Intent: Booley's result is the one the project's own Makefile gives.
Try:
- Clone both pins. Copy `fixtures/boards/hx8kdemo.core` to the picorv32 root,
  `fixtures/boards/ulx3s_hello.core` to the prjtrellis root and
  `fixtures/boards/native.sh` to both, and make each a Project as in area 1.
- Build `fpga_hx8kdemo` and `fpga_ulx3s_hello`. After each build run
  `sh native.sh <target>` in the Sandbox from the Project Root. It repeats the
  upstream commands on the files FuseSoC copied, after checking those copies
  against the Project's, and prints `exact: <target>` when the two
  `report.json` files are equal.
- Change one thing at a time, build and compare again: a CPU parameter, edited
  in the RTL (`native.sh` does not see parameters of the `.core`), a PLL
  divider, a pin, a pin constraint removed, a clock the design cannot meet.
  Booley's report stays `exact`, and its verdict fits it.
- If time is left, write the `.core` for a third project yourself, as a user
  would: one with a `$readmemh` file, `` `define``s on the command line, and an
  include folder. Compare it with its Makefile in the same way.
Look for: a report that differs, a memory file read by one build only, a
`define` or include lost, an upstream constraint dropped without a word.

### 5. inputs — Bad constraints, refused options, devices (~30 min)
Intent: what nextpnr would misread or skip is refused or named.
Try:
- Clock constraints in every spelling you can think of: another unit, no unit,
  lower case, no semicolon, `PERIOD`, a comment in the middle, two rates on one
  net, CRLF line ends, a net that does not exist.
- Pin and other constraints: a site the package lacks, a port the design lacks,
  one site for two ports, `MULTICYCLE`, `BLOCK ASYNCPATHS`. nextpnr skips some
  of these; note which ones Booley passes over in silence.
- An XDC or the other family's file in the fileset, a constraints file with the
  wrong `file_type`, none at all.
- Devices: build one small design on each size of each family the docs list
  (`LFE5U`, `LFE5UM`, `LFE5UM5G`; `iCE40LP`, `HX`, `UP`, `iCE5LP`), and one with
  a block RAM on both families. Every build gives a verdict and real counts.
- Parts: another speed grade and package, lower case, a shortened name, a
  Xilinx part. `compact` works on ECP5 and is refused on iCE40; `max_frequency`
  is refused on both, whether the Target or `--ppa-profile` sets it.
- `out_of_context: true` on ECP5: a block with more ports than pins builds and
  uses no I/O cells, and the clock constraint holds (bracket it). iCE40 refuses
  the option.
- Frontends: `frontend: verilog` on a `systemVerilogSource` file, and
  `slang_options` with and without `frontend: slang`.
- Verdicts: a syntax error or a missing module is `FAIL`, exit 1; a design too
  big for the part, a killed build and one that runs into `--timeout` are
  `ERROR`, exit 2.
Look for: an ignored constraint with a `PASS`, `FAIL` where `ERROR` is right or
the reverse, a refusal that does not say what to write instead.

### 6. reuse — Build reuse, baselines and measurement (~25 min)
Intent: a stored result is used only when nothing that matters changed.
Try:
- Build twice: the second is `cached` with equal numbers; `--no-cache` builds
  again with the same numbers. Change one input at a time, and each gives a
  fresh build: a source, an included file, the constraints, the part, the
  profile, a parameter, the frontend. A comment-only edit may do either.
- A design that reads a `$readmemh` file is never reused; change only that file
  and the result follows it.
- `--baseline` on a commit with other RTL gives deltas; on one where the same
  Target used `tool: vivado`, or lacked the Target, it is refused with the
  reason.
- Commit `fixtures/metrics.toml` as `config/metrics.toml` in the Booley
  Directory; `booley measure --validate` is clean. In a worktree cut from that
  commit, add a register stage to `rtl/crossing.v`, commit, and run
  `booley measure --base <commit that added metrics.toml>`: a Measured Commit
  whose FPGA numbers equal the Flow's. Then commit a clock the path cannot
  meet: the bound is unmet and the report names it.
- Measure a Target with two clocks whose crossing misses its time
  (`fpga_ecp5_muxed` at 90 MHz): compare the measurement with the Flow's
  `FAIL`.
Look for: a stale result, numbers that differ between two fresh builds, a
missing metric reported as zero, a metric offered that no nextpnr build has.

### 7. cleanup — Product cleanup (~10 min)
- Copy `common/measurements/` of each Booley Directory that holds a finding to
  `evidence/` first.
- `booley session down`, then `booley projects forget --purge <project>` for
  each Project; no container of this run is left. Delete the clones and copies,
  release the rows in `resources.md`.

## Known traps
- Open bugs at the time of writing. Look each up first. An open one is no new
  finding; test a closed one again with another design.
  - [#8646](https://github.com/boldaxolotl/booley/issues/8646): a divided
    clock's path is not judged, so `divided` passes at its FAIL rate.
  - [#8614](https://github.com/boldaxolotl/booley/issues/8614): ECP5 I/O
    registers on a falling edge.
  - [#8621](https://github.com/boldaxolotl/booley/issues/8621): a clock through
    a loop of LUTs.
  - [#8632](https://github.com/boldaxolotl/booley/issues/8632): a clock behind
    the design's own `IB`.
  - [#8556](https://github.com/boldaxolotl/booley/issues/8556): `booley targets
    <name>` and Doctor fail on a Target without `arch`, as all of these are.
  - [#8567](https://github.com/boldaxolotl/booley/issues/8567): only one LPF or
    PCF file, and memory files placed with `copyto`.
  - [#8647](https://github.com/boldaxolotl/booley/issues/8647): every
    iCE40LP384 build ends in `ERROR`.
  - [#8648](https://github.com/boldaxolotl/booley/issues/8648): Doctor asks a
    nextpnr-only Project for a Vivado Seat Cap and a Vivado that starts.
  - [#8651](https://github.com/boldaxolotl/booley/issues/8651): a path between
    two clocks that misses its time fails the Flow and still meets every
    `wns_ns` bound in `booley measure`.
  - [#8652](https://github.com/boldaxolotl/booley/issues/8652): `booley cheat
    --metrics` offers `whs_ns`, which nextpnr never reports, so a bound on it
    ends in `error`.
- A constraint on an internal net needs `(* keep *)` on that net. Without it
  Yosys renames the net, and Booley rightly reports that nextpnr ignored the
  constraint.
- Fmax is the clock's own fastest rate, so it can be far above the constraint
  while WNS, which counts crossings, is negative.
- A waived module keeps its hierarchy, so LUT count and slack may change with a
  waiver.
- A native ECP5 build that names its sources as `yosys` arguments instead of in
  the script gets another Fmax (10 % on ULX3S `hello`) with the same counts.
  `native.sh` uses the form that matches; do the same in yours.
- nextpnr's result depends on the relative paths of the sources. Build a native
  copy beside the Flow's build directory, as `native.sh` does.
- A UP5K build with `synth_ice40 -dsp`, such as PicoSoC's iCEBreaker, has no
  Booley equivalent: without `-dsp` the design does not fit and ends in `ERROR`.
  Booley's table does not count the UP5K's SPRAM.
- `hx8kdemo.pcf` has no clock constraint, so its build passes with a note and
  no WNS.
- FuseSoC prints `Parse error. Ignoring file` for picorv32's own
  `picorv32.core`, and `booley targets` warns that FuseSoC rejects it. That is
  upstream's file.
- Numbers are not comparable with Vivado's.
