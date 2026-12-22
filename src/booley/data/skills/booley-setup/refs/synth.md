# Synthesis (booley-setup reference)

Load this when Step 0: Part A finds a candidate synthesis flow (a native ASIC or
FPGA synthesis script, Makefile or CI target, or TCL flow) or the user asks for
`synth` or `fpga`; read the Step 0 section **before** writing the `synth` and
`fpga` verdicts, and again if the user opts in later. Steps 2 and 4: plan row 1
enables `synth` or `fpga`. It extends `steps/0-plan.md` (determinants, rows 10,
10a, 13, 23), `steps/2-project-config.md` (2a, 2c) and `steps/4-doctor.md` (item
3).

## Step 0: determinants, rows 10, 10a, 13 and 23

- **Tech Cell Replacement.** For every enabled synthesis Target, identify the
  physical-library family supplied by the selected synthesis Flow and verify
  the actual Liberty input and, for physical mode, the LEF input. Treat the
  Flow's fixed reference-library choice as an evidence-forced Project Setup
  fact, not as a Target field. If Project requirements or a native Flow need a
  different family, mark the built-in synthesis Flow Red rather than claiming
  that its reference technology validates the Project's library.

  Build one Project inventory by following every source, include, generated
  input, dependency core, define, parameter, and synthesis script reachable
  from each enabled synthesis Target. Classify every finding as exactly one of:

  - **documented technology-integration seam**;
  - **direct library-cell instantiation**;
  - **behavioral primitive intended for inference or replacement**;
  - **existing synthesis-time binding or post-inference mapping**;
  - **other library-dependent cell use requiring review**.

  For each finding, record its defining file, owning hierarchy or dependency
  core, applicable Targets, governing define or parameter, and whether it is
  active for a Target or repository-only evidence. Repository-only evidence can
  explain intent but is not silently added to a Target. Preserve enough
  hierarchy and dependency-core provenance that partial top-level coverage
  cannot look complete.

  Group the inventory into one Project-wide **Tech Cell Replacement** mapping
  and a per-Target coverage matrix. The matrix names the subset used by each
  enabled synthesis Target, including embedded cores, and exposes every
  discovered-but-unhandled remainder. Counts are expectations to validate, not
  proof. For each entry, record the RTL intent, chosen library cell, mechanism,
  one authoritative Project-owned source location, frontend definition,
  semantic evidence, and required checks.

  A mechanism may preserve a valid direct instantiation, configure a documented
  technology-integration seam, or use an approved Project-owned hook and adapter
  module. When several mechanisms are credible, explain the hardware consequence
  of each and recommend one. Interactive: ask the user to choose. Unattended:
  select the mechanism supported by the strongest Project evidence and record
  the resolution and confidence for review. Stop when ambiguity could change
  hardware semantics, leave hierarchy coverage incomplete, or introduce
  conflicting definitions; a reversible choice between otherwise valid
  mechanisms may be recorded as `review`.

  If no replacement mechanism exists, ask for approval to add a Project-owned
  hook or adapter module. If the RTL is vendored or approval is absent, record
  the incomplete mapping and mark every affected synthesis Target Yellow;
  Project Setup does not claim completion. Existing Project-authored
  post-inference latch maps are migration evidence only. Do not create a new
  post-inference mapping as a fallback. Record a Synth Waiver only for an
  intentional latch the evidence shows remains after replacement: a waiver is
  not evidence that replacement occurred.
- **Synth Waivers.** In the plan, list each module definition whose RTL
  holds an intentional latch or combinational loop, as the
  `[[synth_waivers]]` entry Step 2 writes: the module, its kind (`latch` or
  `comb_loop`) and the reason the RTL evidence gives; list none where the
  evidence shows none. One list serves the synth and FPGA Flows. Where an
  intentional latch or loop shares a module with other logic, propose moving
  it into a wrapper module that holds nothing else, and waive the wrapper:
  a waiver accepts every latch or loop of its kind in its module. A loop
  through several instances belongs to the deepest instance holding all its
  cells: for a ring whose stages must be separate instances, waive the
  wrapper that holds only those instances, not the stage modules. A loop
  through instances in the top module has no wrapper to waive; move it into
  one. A
  multi-driven net is never waivable; record it as an RTL defect.

10. **Constraints** — physical ASIC synth needs an SDC per synth Target that
    creates at least one clock (hard error without one); FPGA needs an XDC
    fileset. Timing constraints encode design intent that only the design owner
    knows: clock periods, which clocks are asynchronous, which clocks leave the
    design, and I/O budgets. **Never author, generate, or guess one.** With
    `synth` and `fpga` disabled, leave this row out of the plan (row 1, "No
    native synthesis flow"). Otherwise resolve it from exactly one source:

    - **The repo ships it.** Record its path and reference it in place from the
      Target's constraints fileset. Use it as-is. Do not edit, relax, or add
      exceptions to it (periods, false paths, clock groups) unless the user
      explicitly asks.
    - **The user supplies it.** If the repo ships none, the Target is
      **blocked** until the user provides a file. Interactive: ask for it in
      the grill (a path, or file contents to save beside the Target's `.core` as
      `<target>.sdc` or `.xdc`). Record the
      exact file as `user-confirmed`. Copying a file the user supplied into
      the project is not authoring.
      Unattended: leave that Target unconfigured. Star the row `review`, and
      name the missing file in the final report as an open question.

    Offer a real alternative while the file is missing: `synth_mode: logical`
    needs no SDC and gives mapped area and an approximate Fmax. Offer it as a
    choice; never switch to it silently. An SDC that is only a placeholder
    (for example a single made-up clock) is still authoring and is forbidden.
10a. **Memory implementation** — for every enabled ASIC synthesis Target,
    scan its reachable RTL and native synthesis scripts for instantiated
    SRAM/RAM/register-file modules, large unpacked arrays,
    implementation-selection defines/wrappers, and exported memory ports. With
    synthesis disabled, leave this row out of the plan.
    Record each candidate's source evidence, logical size, interface and clock
    domains, synchronous/asynchronous read kind, visible latency, replacement
    seam, one disposition (`exported_boundary`, `timing_surrogate`, or
    `blocked`), and confidence.

    An exported boundary retains Target-authored SDC I/O intent. An internal
    memory may use a timing surrogate only when its project-owned
    replacement seam and timing shape are understood; scale alone never
    decides the disposition.
    Unsupported asynchronous reads, ambiguous collision-visible behavior,
    unsupported independently clocked/multiported topology, or no source-level
    replacement seam are `blocked` rather than guessed.

    Use a safe read-only Yosys warning/statistics probe when one already exists,
    but do not run a synthesis that can expand a substantial unclassified
    memory. The synth verdict is Yellow while an adapter or timing semantics
    still need authoring/confirmation, and Red for that Target when no safe seam
    exists. RTL elaboration alone never makes this row Green. An enabled synth
    Target with any unclassified candidate cannot be approved.

13. **Timeouts, synthesis calibration & memory** —
    `[flows.<flow>].timeout_ms` where evidence (CI runtimes, log stamps)
    suggests the defaults will not fit. Mark every supported synthesis
    configuration that Doctor must validate with `booley: {doctor: [synth]}`.
    Step 4 synthesizes the complete marked matrix end-to-end and retains the
    largest measured boundary-command process-tree peak RSS to size
    `[sandbox].memory`, which sets the Memory Budget. For Vivado, record the
    license seats in `[jobs.seats]`. Record an execution-time check
    that every intended matrix member ran; do not guess one representative from
    filename or LOC. With synthesis disabled, record no synthesis calibration.

23. **Tech Cell Replacement** — one Project-wide mapping shared by all enabled
    synthesis Targets, with each Target recording only the subset it reaches.
    Record the Flow-supplied physical-library family and verified Liberty/LEF
    inputs, the authoritative replacement location, the classified Project
    inventory, the per-Target coverage matrix, each semantic decision and
    frontend definition, approved Project-owned inputs, incomplete or Yellow
    Targets, open questions, and execution-time checks for every validation
    layer. When synthesis is disabled, leave out this row
    and the replacement subsection.
    Never satisfy this row with a list of cell names alone.

Immediately after the decision sheet, write the row-23 subsection in the plan
with these headings: **Flow/library and authoritative location**, **Project
inventory**, **per-Target coverage matrix**, **replacement table and semantic
decisions**, **approved Project-owned inputs**, **incomplete/Yellow Targets and
open questions**, and **execution-time checks**. The replacement table must
name each entry's RTL intent, cell, mechanism, source location, frontend
definition, semantic evidence, and validation layers; the coverage matrix must
retain hierarchy and dependency-core provenance.

**Execution-time checks.** include semantic, frontend, mapped-netlist, and
physical-link checks for every enabled synthesis Target, plus CDC preservation
checks when applicable.

## Step 2: authoring and validation

**Phase 1 re-confirm.** Before authoring anything, re-confirm the active inputs
that the approved plan selected: every enabled synthesis Target, its reachable
filesets and dependencies, defines and parameters, generated sources, and native
synthesis scripts. Re-check the Flow's actual Liberty input and, for physical
mode, LEF input, the one authoritative Tech Cell Replacement location, and the
plan's per-Target coverage matrix. A changed source, define, parameter,
dependency, or Flow input is a decision-level contradiction; stop under the
deviation rule instead of silently widening the mapping.

- **Timing constraints (SDC/XDC) are never authored here.** Wire exactly the
  file that plan row 10 recorded: the repo's own file, referenced in place, or
  the user-supplied file. Use `file_type: SDC` for synthesis and
  `file_type: xdc` for FPGA. Do not change its contents. If a timing
  violation, an STA warning, or a Doctor finding looks like a constraint
  problem (an undeclared clock, an I/O delay on a clock port, a false path
  hiding a clock), report it to the user with the evidence and leave the file
  unchanged. A Target whose row 10 is still unresolved stays unconfigured.
  Never write a placeholder SDC to unblock Doctor.
- **Memory timing surrogates.** Implement every approved plan row 10a
  disposition in the ASIC synthesis Target only. Prefer an existing
  project-owned replacement seam: an implementation-selection define, wrapper,
  or module hook; do not edit vendored/upstream RTL unless the approved plan
  explicitly authorizes it. A timing surrogate is a project-owned module with
  the original data, address,
  enable, byte-enable, clock, and reset ports. Preserve clock domains,
  synchronous/asynchronous read behavior, visible latency, registered output
  stages, reset and zeroize behavior, and data dependence—not contents,
  capacity, collision semantics, macro area/power/placement, or internal
  timing arcs. Every read-data bit must depend, **through registers only**, on
  the memory's write-side inputs: **write data, address, write enables, and
  byte-enables**. Make every such input observable at some read output by
  **combining it bit-wise** (for example, a registered XOR of write data and
  address), **never through a reduction across bits**. **Never create a
  combinational write-to-read arc** (from write data, write enables, or
  byte-enables to read data). An asynchronous-read memory keeps its own
  combinational read-address-to-read-data path; that read path is not a
  write-to-read arc, and the registered dependence above still applies. Each
  read port's own address and enable also reach its read data with the
  memory's read latency. Keep the state small, fixed, and scalar/packed; never
  use an unpacked depth-by-width array or other storage that scales with
  depth. Read data driven only by the address or by constants lets synthesis
  delete the logic around the memory and understates area and Fmax.
  Unsupported shapes remain blocked.

  Write the surrogate as an ordinary Verilog/SystemVerilog source in a
  synthesis-only fileset. Select it through a Target-owned
  `paramtype: vlogdefine` implementation switch used by the project's RTL;
  include neither the fileset nor the define in simulation, lint, or FPGA
  Targets. Do not introduce a manifest or custom file type. Immediately run a
  focused elaboration/Yosys statistics check proving that the intended module
  was selected, the surrogate contributes zero inferred-memory cells, and its
  mapped storage cost does not scale with the original memory depth. Measure
  that standalone cost with the same generic synthesis as the probe below,
  once per distinct parameter set the Target instantiates. A mismatch
  invalidates the plan instead of inviting a guessed model.

  Then run the **no-pruning probe** with raw Yosys in **logical mode**: run
  Yosys directly on the Target's resolved sources (not `booley flow synth`),
  reading them with the same frontend, defines, parameters, and include
  directories the Target's synthesis uses. Use generic flattening synthesis
  (`synth -flatten -top <toplevel>` followed by `stat`), with **no liberty**
  file and no physical flow.
  (1) Synthesize the Target with the surrogate selected. (2) Synthesize the
  Target without the surrogate fileset and define, with the memory module that
  define replaces as a **black box**: `blackbox <module>` before `synth` after
  `read_verilog`, or `--blackboxed-module <module>` on `read_slang`
  (`blackbox` does nothing under `read_slang`). (3) Subtract the surrogate's
  **standalone cost** (the `stat` of the surrogate module alone, built with the
  parameters of each instance) from run 1's totals, and compare the result
  with run 2's totals, excluding its black-box cells. Count every `$_DFF*`,
  `$_SDFF*`, `$_ALDFF*`, `$_DLATCH*` and `$_SR*` cell as a flop and all other
  cells as combinational. The surrogate passes only if **flop counts match
  exactly** and combinational cell counts agree **within ±2%** of run 2. A
  probe failure invalidates the surrogate, not the plan: **fix it and
  re-run** the probe. A surrogate whose read data comes **only from the
  address or from constants** is invalid even when the probe passes: the
  probe compares whole-design totals, so on a large design it can miss a small
  deleted cone, and the authoring rules above are the primary guard.

### Tech Cell Replacement implementation

Implement only the approved Project-wide mapping from Step 0. The Target owns
its filesets, defines, parameters, and top; the synthesis Flow owns its current
reference Liberty/LEF selection; and `booley.toml` owns the Synth Waivers
(`[[synth_waivers]]`). Neither gains Tech Cell Replacement configuration.

- Preserve a semantically valid direct library-cell instantiation or existing
  Project mechanism when the plan selected it. Configure documented
  technology-integration seams through the Target's defines and parameters.
- Author only approved Project-owned hooks, adapter modules, and
  library-cell models/declarations at the single authoritative location in the
  plan. Add those same authoritative sources to every applicable Target; each
  Target may reference a different subset, but no Target receives a copied or
  divergent mapping.
- Make each physical cell visible to the selected frontend through exactly one
  compatible definition. Prefer the Project-authoritative model used by its
  native synthesis Flow, then the selected library's supplied Verilog model,
  then a minimal Project-owned synthesis declaration. Detect duplicate or
  conflicting module definitions before synthesis and keep simulation behavior
  separate from synthesis-only declarations in appropriately scoped filesets.
- Treat an existing Project-authored post-inference latch map as migration
  evidence only. Do not author or recommend a new post-inference latch-map
  fallback. Write a Synth Waiver only for an evidenced intentional latch that
  remains after replacement; a passing waiver is not replacement evidence.

If the approved plan records an incomplete mechanism or Yellow Target, leave
that status visible and preserve vendored/upstream RTL. Do not silently edit
vendored or upstream sources; an upstream edit requires the plan's explicit
ownership approval.

### Tech Cell Replacement validation

Record evidence for the Project mapping as a whole and for every enabled
synthesis Target. Name matching is not semantic evidence: derive behavior from
Project integration documentation, RTL, authoritative cell models, Liberty,
and LEF, and run a focused simulation probe when static evidence cannot settle
it. Check clock/enable/output polarity, scan or test enable, reset behavior,
latch transparency or stage behavior, output sense, and power-pin assumptions
where applicable.

Run all four validation layers:

1. **Semantic:** show that the selected cell and mechanism implement the RTL
   intent, including the checks above; retain a focused probe or native
   equivalence evidence when needed.
2. **Frontend:** elaborate the exact Target sources and defines successfully;
   prove every referenced library-cell module has one compatible definition and
   no competing definition is active.
3. **Mapped-netlist:** inspect expected physical cell types and counts, prove
   replaced behavioral or generic forms disappeared, and account for every
   approved remainder by Target and hierarchy against the Step 0 matrix.
4. **Physical-link:** for a physical Target, prove OpenROAD resolves every
   referenced master from the Flow-supplied LEF/Liberty inputs. A Project that
   requires a different physical library remains Red for the built-in Flow;
   successful reference-technology linking does not validate that Project
   library.

For CDC or synchronizer replacement, also verify exact stage count and reset
semantics, preservation or `dont_touch` intent, applicable timing exceptions,
and that the selected cell/library data supports the claimed metastability use.

## Step 2: Synth Waivers and the synthesis matrix

- **Synth Waivers — only evidenced entries.** Write one top-level
  `[[synth_waivers]]` entry (`module`, `kind` = `latch` or `comb_loop`,
  `reason`) for each module and kind the plan recorded from RTL evidence,
  and none when the plan records none. Never add a waiver to make a run
  pass: a failing run prints a ready-to-paste entry, but each entry is a
  claim about the design that review approves.

- **Doctor runs the whole synthesis matrix.** Mark every synthesis Target that
  setup must validate with `booley: {doctor: [synth]}`. Deep Doctor runs all of
  them, and `booley resources` reports their peak memory, which sizes
  `[sandbox].memory` in Step 4; there is no separately configured calibration
  Target.
- **Size the Memory Budget.** Booley admits each EDA Job against a Memory Budget
  taken from `[sandbox].memory`, the one container cgroup limit; do not write
  `[jobs].heavy_memory`, `[jobs].max_heavy`, `[jobs].max_light` or
  `[jobs].queue_max`: these keys are removed (memory admission replaced the
  first two and `max_light`; the Job queue has no limit) and `booley.toml`
  refuses them. Step 4 sizes `[sandbox].memory` from the real heaviest-target
  synthesis. For a Project that uses Vivado, write `[jobs.seats] vivado =
  <seats>` from the license; Doctor fails without it.

## Step 4: memory calibration

### Heaviest synthesis and memory calibration

This runs only when synthesis is enabled, as workflow item 3, before the deep
gate. The deep synthesis lines are not lightweight smokes: Doctor runs every
Target whose `flow_options.booley.doctor` contains `synth`.
Mark the complete supported synthesis matrix; do not finish setup while an
intended matrix member is unmarked.

Run each marked Target once with
`booley flow synth --target <target> --quiet`. Each run must reach a terminal,
completed PPA report. Then read the largest synthesis peak memory from
`booley resources`, add 15% rounded-up headroom, and set `[sandbox].memory` to
cover it plus the agents. The host visit applies a changed limit. The deep
gate then runs over the calibrated config.

- `termination = "oom"`: increase the container limit
  when the host has capacity, recreate the Sandbox (`booley init`, then
  `booley session up --rebuild`, both on the host), and rerun. If the
  host cannot provide the required memory, stop and report setup blocked; do
  not waive a target that the project claims to support.
- `termination = "resource_killed"`: rc137/SIGKILL was observed without a
  corroborating cgroup OOM counter. Inspect host/container events before calling
  it OOM; do not blindly retry unchanged inputs.
- `termination = "timeout"`: inspect the last completed stage and live progress.
  For Simulation, raise `[flows.sim].build_timeout_ms` for credible compiler
  progress and `timeout_ms` for credible simulator or standalone-sweep
  progress. For other Flows, raise `timeout_ms` only when the Flow is still
  making credible progress. A
  frontend/optimization explosion is an RTL/recipe scalability defect, not a
  memory-limit calibration.
- Partial area, cell, or latch counts are diagnostic only. They never satisfy
  the calibration and must not be copied into the final PPA table.
