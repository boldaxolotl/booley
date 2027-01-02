# ASIC synthesis

Hunt bugs in the `synth` Flow (Yosys and OpenROAD): first a **reused result of
an older design**, which is silent, then wrong numbers and wrong verdicts. The
areas run one small fixture Project whose expected results were written by
hand. Everything runs in the Sandbox and needs no license. The
`booley-qa-run` skill runs this mission. Skim
[the fixture runbook](../../shared/synth/RUNBOOK.md) first.

## Pins and prerequisites
- Booley: the candidate under test (set by the run skill; not pinned here),
  installed the normal way. Reuse declines in a Sandbox whose image does not
  say which Booley it holds.
- Fixture Project: `../../shared/synth/project`, with its expected results in
  `../../shared/synth/expected.json`.
- The issued Sandbox with the managed PDK. No agent CLI credentials are needed.
- Budget: 4 h: 240 minutes, of which 30 staging (no contingency). Areas run
  one at a time in one checkout, in priority order, because they share each
  Target's reuse slots; log areas not reached as skipped. A fixture run takes
  seconds.

## Staging the fixture (~30 min)
1. Follow "Staging" in `../../shared/synth/RUNBOOK.md`, which ends with one
   plain run of each Target.
2. Feature Flag: add these lines to the staged `booley.toml`, commit them and
   note it in `log.md`.

   ```toml
   [features]
   enable = ["synth-yosys-reuse"]
   ```

   If Booley refuses the name as an unknown Feature Flag, take the lines out
   again and skip this step: the flag is gone, and the candidate's own
   `FLOW-SYNTH.md` says whether Yosys reuse is part of every run. If it says
   so, the Yosys checks apply as written; if not, only the OpenROAD column
   applies.
3. Start every area from this commit.

## Mission-specific rules
- **Expected results are fixed.** Never edit the fixture or `expected.json` to
  make a run match. When a `rule` is wrong, the finding is a `qa-bug`.
- **What is right.** The user docs. For Yosys reuse it is the flag's
  description and [#8257](https://github.com/boldaxolotl/booley/issues/8257);
  missing user docs are no finding while the flag exists.
- **One relation at a time,** from a clean commit, as "Reading `relations`" in
  the runbook says. Names in backticks below are relations, Targets or facts of
  `expected.json`.
- Compare numbers only between two runs of this candidate, never with a number
  from this file or from another build.
- Keep `run.log` and the JSON report of each mismatch in `evidence/`.

## Areas

### 1. reuse — Yosys and OpenROAD result reuse (~60 min)
Intent: an earlier result is used only when nothing that matters changed.
Try, on `synth_reuse` and `synth_rom`:
- Must reuse: `reuse_unchanged`, `reuse_memory`, `reuse_sdc`, `reuse_comment`.
- Must not reuse: `rerun_logic`, `rerun_header`, `rerun_define`,
  `rerun_memory`, `rerun_no_cache`.
- After each edit that changes the netlist, compare registers, gates and area
  with the earlier run: they move as the relation says.
- Then `undo_logic` and `rerun_after_no_cache`.
Look for: a `REUSED` line after a change, numbers of an older design, a
`REUSED` line that names another run than the one whose numbers are shown, a
stage that runs again for no reason.

### 2. reading — Worst paths, unconstrained ports and area (~30 min)
Intent: what the run names is what the design has.
Try:
- The facts of `synth_timing`: both worst path lines, the I/O note, the
  unconstrained counts and the lists in `run.log`. Open `reg2reg.rpt` and check
  start, end and slack against the line, and the same for the overall path in
  `overall.rpt`.
- `late_input_on_time` and `constrained_input`.
- `area_list_option` on `synth_area`. Its area list also matches the one of a
  plain run of `synth_area_modules`.
Look for: a path that names a cell where the RTL has a register, a second line
that repeats the first, a missing or stale note, counts that do not fit the
lists, shares that do not fit the instances.

### 3. waivers — Latches, loops and multi-driven nets (~25 min)
Intent: a latch or loop fails until a Synth Waiver accepts it.
Try:
- The facts of `synth_waived`, `synth_latch`, `synth_loop` and `synth_multi`.
- `waive_loop`, then `unwaive_loop`.
- The ready-to-paste entry that `synth_loop` prints names the module and kind
  that `waive_loop` writes.
- `synth_multi` offers no waiver entry for its multi-driven net.
Look for: a waiver that matches another module, a pasted entry that does not
match, an unused waiver without a `NOTE`, a `PASS` with an unwaived structure.

### 4. modes — Logical and physical runs of one Target (~20 min)
Intent: `--synth-mode logical` is one cheap pass that leaves physical results
alone.
Try:
- `logical_run`, `physical_after_logical`, `physical_after_logical_edit`.
- `logical_run_no_sdc` on `synth_no_sdc`.
- `raise_logical` on `synth_area`.
- After `logical_run`, open `targets/synth_reuse.json` in that run's
  directory: it records the declared and the effective mode.
Look for: a logical result presented as a physical one, a physical run that
reports the logical numbers, a refusal that does not say what is allowed.

### 5. baseline — Comparison with a revision (~25 min)
Intent: the change in percent is against the revision named.
Try:
- `baseline_smaller`, `baseline_larger`, `baseline_broken`.
- The numbers of the current side equal those of a plain run of the same state.
- A broken baseline names the baseline, not the current RTL.
Look for: a wrong sign, a baseline built from the working tree, a delta against
a baseline that did not build.

### 6. failures — Misses, missing constraints and syntax errors (~20 min)
Intent: each failure gives the documented verdict and exit code.
Try:
- The plain runs of `synth_miss`, `synth_no_sdc` and `synth_syntax`.
- `threshold_miss` and `threshold_met`.
- `syntax_break` after a passing run, then `syntax_fixed`.
Look for: `PASS` or a stored result for a design that does not build, `FAIL`
where `ERROR` is right or the reverse, an exit code that disagrees with the
verdict, a message that names the wrong file or line.

### 7. frontends — One Verilog module, three frontends (~20 min)
Intent: the frontend changes how the RTL is read, not what it means.
Try:
- `synth_plain` under its default `sv2v`, then `frontend_slang` and
  `frontend_verilog`.
- `frontend_verilog_on_sv`.
Look for: a difference in registers, a result of one frontend reused for
another, a SystemVerilog source accepted under `verilog`.

### 8. cleanup — Product cleanup (~10 min)
- Copy the reports of mismatches to `evidence/` first, and
  `common/measurements/` of the Booley Directory if it holds a finding.
- `booley session down`, then `booley projects forget --purge <project>`; no
  container of this run is left. Delete the copies and release the rows in
  `resources.md`.

## Known traps
- Open bugs at the time of writing. Look each up first. An open one is no new
  finding; test a closed one again.
  - [#8659](https://github.com/boldaxolotl/booley/issues/8659): under `sv2v`
    the cell count includes metadata cells. Compare registers and gates, never
    cell counts across frontends.
  - [#8660](https://github.com/boldaxolotl/booley/issues/8660): an accepted
    latch gives `WARN` under `sv2v`, which is why `synth_waived` uses `slang`.
  - [#8661](https://github.com/boldaxolotl/booley/issues/8661): a memory file
    is not found by bare name; the fixture names the staged path.
  - [#8662](https://github.com/boldaxolotl/booley/issues/8662): the
    multi-driven finding names an input.
  - [#8663](https://github.com/boldaxolotl/booley/issues/8663): not every
    logical run prints the Fmax warning.
- Runs of other Targets print `NOTE`s for the waivers they do not use.
- A reused stage says `REUSED`, not `cached`.
- A `--baseline` build can come from a stored Measurement Run.
