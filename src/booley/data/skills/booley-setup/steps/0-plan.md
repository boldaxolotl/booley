# Step 0 — Plan (feasibility + decision grill → SETUP-PLAN.md)

> Part of the `booley-setup` skill. This step runs on the **host**, before
> anything runs in the Sandbox. It is **read-only with respect to the
> repository** — its only write is `.booley/common/SETUP-PLAN.md` (the Booley
> Directory; `booley init` created it). No project config is authored here;
> that is Steps 2 and 4, and they run only against an approved plan.

Every decision the later steps need is gathered here, up front: **A** — gather
feasibility evidence; **B** — turn it into a decision sheet; **C** — grill the
user on the open rows; **D** — write the plan and get it approved. The
onboarding voice (`SKILL.md`) applies: ask each question by its plain label from
the template, with the row number and internal key only in parentheses.

## Interactive vs. unattended

- **Interactive (default).** A human is present. Run the grill in Part C and
  the approval gate in Part D. This is the only stop-and-wait gate in the whole
  skill — everything after an approved plan executes without interruption.
- **Unattended.** The session was handed an explicit, pre-approved end-to-end
  setup request and nobody will answer questions. Resolve every row by the rule
  below, set the plan status to `auto-approved`, and proceed to execution. The
  plan is the audit trail the user reads afterward: its Resolution column says
  *how* each row was settled and its Confidence column how sure you are, and
  only the rows the user must audit are starred `review`. A plan-invalidating
  contradiction during execution still halts and records the open question.

### How a row resolves

**Two separate columns, never merged:** **Resolution** is the mode the row was
settled in (below; one value) and **Confidence** is `high`/`medium`/`low`, the
strength of the inference behind the value (`—` where resolution leaves nothing
to infer: `evidence-forced`, `user-confirmed`, `pre-set`).

A single cell must never average two different modes: a row covering several
independent items (row 1's four flows) resolves per item, as sub-rows or as
`sim/lint/synth: evidence-forced · fpga: review`.

The resolution modes:

- **`evidence-forced`** — the repo determines the value uniquely and no other
  answer is defensible: 100% of the tests are cocotb ⇒ row 4 is `cocotb`; no
  native-flow EDA tool matches Booley's ⇒ row 18 is `none`. **Auto-approved with
  its evidence recorded, in both modes** — do not star it, do not ask it. In
  interactive mode, state it in the grill as a fact, not a question.
- **`pre-set`** — the value was already on disk when Step 0 started (a hand-set
  knob, an earlier setup's config). Keep it verbatim, evidence = the config
  line; not starred, not re-asked, in either mode. See the prior-footprint
  branch below.
- **`user-confirmed`** — the user answered it in the grill (interactive only).
- **`inferred`** — an ordinary reading of the repo; carry a `high`/`medium`/
  `low` confidence beside it. `low` becomes `review` in unattended mode.
- **`review`** — a genuine user judgment call, or an inference the evidence
  points at but does not force. **Row 19 (agent backend) can never be
  evidence-forced.** Interactive: ask any missing backend choice. Unattended:
  take the documented fallback, star the row `review`, and surface it in the
  final report as something the user must audit.

## Part A — Feasibility triage (evidence)

Booley can drive four flows: **`sim`**, **`lint`**, **`synth`**, and **`fpga`**
(a fifth, **`mutation`**, reuses a `sim` Target and needs no verdict of its
own). Feasibility is per-flow: a project may fit `sim` and `lint` while its
synthesis flow needs extra wiring. The authoritative EDA-tool → bucket mapping
is the supported EDA tools matrix, `/booley-docs/SUPPORTED-EDA-TOOLS.md`; the
tool names in the buckets below are illustrative. **Read the copy that matches
the Booley you are setting up**, per `SKILL.md` → "Host or container?", and name
in the plan which copy you read.

The buckets:

- **Green:** the built-in flow covers it as-is: SystemVerilog/Verilog RTL on
  Verilator or Icarus (sim and lint), Yosys + OpenROAD (ASIC synthesis), or
  host-provisioned Vivado 2025.2 on Linux x86-64 when an administrator has
  already registered and granted the installation.
- **Yellow:** feasible, but something the plan **cannot fully settle through the
  approved Sandbox Policy** is in the way: an external dependency or
  experimental gate (a missing Vivado registration/Grant, unvalidated
  floating-license behavior); an input the repo **does not ship and somebody
  must provide** (a flat-port wrapper, a pass/fail sentinel a directed TB never
  prints, an SDC or XDC only the user may supply); or a mechanical conversion
  whose input you have not read yet (a `.fl` filelist, an EDA-tool-API `.core`).
- **Red:** out of reach today: a simulator outside the built-in matrix
  (Questa/ModelSim, VCS), VHDL-only RTL, encrypted RTL with no licensed
  simulator, or a license daemon that is unreachable for good. Widening the
  matrix is a Booley extension, not a project setup task.

**Calibrate on unresolved risk, not on config volume.** The verdict warns the
reader where this setup can still go wrong, so a step you have *measured* stays
Green however much config it needs (a `pre_run_commands` vector/firmware build
with exact command lines and a timed Sandbox run, e.g. "17 s, 3.3 GB,
`tests/generate.sh`", is planned work, not risk). A flow that needs an artifact
**nobody has written yet** is Yellow: if a determinant made you write "someone
must author X" or "someone must confirm Y", the flow is Yellow; if every open
item is a command you already know and priced, it is Green. A red flow doesn't
sink the project: plan the green or yellow flows the user wants. Only an
all-flows red means Booley isn't a fit for this IP yet.

### Start from the scan (run this first)

From the Project Root, run `booley setup scan` before any other probe, ahead
of every hand exploration of the repository. It reads the Git repository's own
files, writes nothing, and prints one JSON object of candidates, each with the
file and line it came from. Do not save it to a file (this step's only write is
the plan). When the output is long, read it one key at a time: counts and
distinct `tool` or `flavor` values first.

Start every determinant below from its candidates and cite their `path:line` as
evidence. Explore by hand only to settle what the scan leaves ambiguous (several
candidates, a candidate that may be inert) or does not cover. The scan reports
what files say and never picks: a candidate is evidence to weigh, not a
decision. If the command exits 2 (not a Git repository) or is unavailable,
record the error line in §1 and work the determinants by hand.

| Scan key | Seeds |
| --- | --- |
| `hdl_sources` | HDL language (`.vhd`/`.vhdl` counts beside `.sv`/`.v`), design scale (file count) |
| `eda_tools`, `native_synthesis` | Current EDA tools, the synthesis determinants, commercial EDA |
| `testbenches`, `sentinels` | Testbench style, sentinel candidates (row 5) |
| `toplevels` | Toplevel candidates (row 3), the start of the non-scalar-ports read |
| `cores`, `unreadable_cores`, `filelists`, `include_dirs` | Repository shape, row 2, the prior-footprint `<axis>_<subject>` Target check |
| `submodules` | Git submodules |
| `firmware` | Compiled software artifacts (row 8) |
| `python_requirements` | Sandbox image Python pins (row 7) |

`skipped` and `unreadable_cores` list files the scan could not read: read the
ones a determinant needs by hand. Still by hand, because the scan does not cover
them: symlinks (`find . -type l`), `provider:` blocks and YAML-anchor filesets
in a `.core`, the exception wording of sentinel category 3, category 4, and how
often the pass sentinel prints, the port shapes of the chosen toplevel,
submodule state (`git submodule status`), LOC, encrypted or PDK-locked IP,
license reachability, and sorting `eda_tools` hits into flow scripts, inert
content, and source-mutating helpers.

**Which `refs/` to load.** The scan's candidates decide, per the `SKILL.md`
table: `../refs/cocotb.md` when `testbenches` has a `cocotb` item;
`../refs/synth.md` when `native_synthesis` is non-empty or a
`cores[].targets[]` item's `tool` is `yosys`, `openroad`, or `vivado`;
`../refs/commercial-eda.md` when `eda_tools` names `vivado`, `synth_design`,
or `synth_ip`, or a `cores[].targets[]` item's `tool` is `vivado`;
`../refs/firmware-builds.md` when `firmware` is non-empty. A flow that Part A's
hand reading finds (a CI job the scan does not open) and the user's answers
(row 4 `cocotb`, an `fpga` opt-in) still add a ref.

### Prior Booley footprint (check this next)

Before the determinants, find out whether someone has already pointed
Booley at this repo — a second setup that assumes a blank slate silently
overwrites the first one's decisions.

**Know `booley init`'s own baseline first**, or every fresh repo reads as a
prior port. A plain `init` (it already ran: it deployed this skill) leaves
comment-only `booley.toml` and `tests.toml` placeholders with zero keys, a
`metrics.toml` holding only the default `[defaults.sim]` bound,
`.booley/.gitignore`, a `FUSESOC_IGNORE` marker, `config/hooks/`, the issued
Sandbox specification, no inner git repo (so `.booley/` shows as untracked until
Step 4 commits it), and one generated block in `.git/info/exclude` under
`# Booley (generated; local, uncommitted)`.

Tell-tales of a **prior setup** are therefore only things init never writes: any
actual key in `booley.toml`/`tests.toml` (a `[sandbox].image`, `[flows]`, or
`[agent]` block), a `.booley/common/docker/` dir, a `.booley/config/AGENTS.md`
(and its second exclude block, `# Booley guidance links` → `/AGENTS.md`,
`/CLAUDE.md`), an existing `SETUP-PLAN.md`, `<axis>_<subject>` targets in a
`.core` (the scan's `cores[].targets[].name`), or a **tracked**
`SETUP-REPORT.md` at the Project Root. Then branch:

**Apply every branch that matches** (a repo can be a hand-set knob *and* a
tracked artifact); only the first short-circuits the rest.

- **`SETUP-PLAN.md` exists** — this is not a fresh Step 0. Hand back to
  `SKILL.md`'s phase detection (`complete` ⇒ offer a single-step re-run;
  `executing` ⇒ resume). Stop here; the other branches don't apply.
- **Config but no plan** (a pre-plan-first or hand-made setup) — do not
  overwrite it. Load every hand-set knob into the decision sheet as the
  *decided* value with evidence "hand-set in `<file>:<line>`, pre-existing", and
  grill only what is missing or contradicted (`[sandbox].image`, row 7, is a
  decision a human already made). A hand-set knob resolves `pre-set`: value
  exactly as on disk, not starred and not re-asked (even rows 17 and 19, which
  are never evidence-forced: the value is the user's own earlier answer);
  interactive, a confirmation line. Only a direct contradiction (the hand-set
  image does not exist, the hand-set Target is gone) reopens it, and that is the
  deviation rule, not a silent reset.
- **Tracked Booley artifacts** (a committed `SETUP-REPORT.md`, a port's `.core`
  edits) — record them as pre-existing tracked files and **leave them alone**:
  the footprint guardrail in `SKILL.md` forbids *adding* Booley-generated files
  to the tracked tree, not deleting what an earlier run or the maintainer
  dogfood workflow committed. A tracked `SETUP-REPORT.md` is not proof the port
  is finished: on a dogfood repo it is usually the **current** port's report
  (check its mtime and `git log -1 --format=%cr -- SETUP-REPORT.md`). Read it as
  evidence, never write to it from Step 0, and never treat it as "setup already
  happened": only `SETUP-PLAN.md` decides the phase. An **untracked**
  `.booley/common/SETUP-REPORT.md` is the previous run's own report, which
  Step 6 overwrites.
- **Placeholders only** — the normal path; carry on.

**Probing rules.** Everything in this step is host-side and read-only. The
inventory starts from the scan; the hand probes that remain are for what it
leaves open: `rg --files` inventories, reading docs/CI/Makefiles/filelists,
`find . -type l`, license-daemon reachability. You may NOT yet run EDA
tools in the sandbox, resolve targets through real `fusesoc`, or write any file
outside `.booley/common/SETUP-PLAN.md`. Where only an in-sandbox probe would
settle a question, record the decision at its honest confidence and add the
probe to the plan's **execution-time checks** list: Steps 2 and 4 run it, and
the deviation rule catches a contradiction.

### The determinants

Work through every determinant below. Each is both a feasibility input and a
seed for a decision-sheet row in Part B; record the evidence (file paths,
script lines) as you go.

- **HDL language.** Start from `hdl_sources`. SystemVerilog and Verilog work
  with the built-in engines (`sv2v` ships in the sandbox to convert SV→Verilog
  where an EDA tool needs it). *SV/Verilog only* is green. *VHDL-only, or
  genuinely **mixed**-language* (SV and VHDL parts that must elaborate together)
  is red: no built-in engine reads VHDL. A *twin-language* repo (an SV tree
  **and** an independent VHDL tree of the *same* unit, often with a GHDL flow of
  its own) is **not** mixed and **not** red: plan the SV twin and record an
  explicit **scope-exclusion row** in Part B ("`vhdl/` is out of scope: no
  Target references it, no VHDL engine is in the matrix, and nothing is lost
  because the twin implements the same design"). Verify the twin claim first
  (same module names, same test vectors); a VHDL tree that is a *different* unit
  the repo needs is red. Generator-based designs (Chisel, SpinalHDL,
  Amaranth/Migen, HLS) are feasible only if the emitted Verilog is captured as
  the design source, with the generator run by the post-setup hook (per
  checkout) or `pre_run_commands` (per test).
- **Current EDA tools.** Start from `eda_tools` and `native_synthesis`.
  Whatever the repo uses today (visible in its Makefiles,
  `*.f` file lists, `scripts/`/`flow/` directories, TCL, and CI configs) maps
  onto the supported EDA tools matrix (`/booley-docs/SUPPORTED-EDA-TOOLS.md`); a
  tool outside it (Xcelium, VCS, Questa/ModelSim, Design Compiler/Genus,
  SpyGlass) is red for that flow.
  **Not every script in the repo is a flow.** Sort what you find into three
  piles. *Flow scripts* build, elaborate, simulate, lint, or synthesize, and map
  onto the matrix. *Inert content* (plotting and analysis scripts, examples,
  scratch) has no bearing on any flow: name it in one line of the plan as
  "present, not wired" and never let it seed a Target, fileset, or verdict.
  *Source-mutating helpers* (a "check"/"format" step such as
  `verible-verilog-format --inplace` or `clang-format -i`) look like a lint gate
  and are not: **never wire a mutating command into any flow, hook, or
  `pre_run_commands`**. Record the formatter as evidence for row 11's
  non-mutating style-lint Target.
- **Synthesis determinants (Tech Cell Replacement, Synth Waivers).** When the
  repository has a candidate synthesis flow or the user wants `synth` or `fpga`,
  work the determinants in `../refs/synth.md` → Step 0 before rating those
  flows; a later opt-in reruns them. Its physical-library Red rule still shapes
  the verdict.
- **Testbench style.** Start from `testbenches` and `sentinels`; the scan lists
  string literals naming pass, fail, or timeout, so the exception wording of
  category 3, category 4, and the repeat count still come from the TB source.
  Booley scores a simulation by matching a stdout sentinel. A self-checking
  SV/Verilog testbench that prints a clear pass/fail line is green: its wording
  becomes config in Step 2. UVM is fine as long as it prints a pass/fail line. A
  **cocotb** (Python) testbench is also green: read `../refs/cocotb.md` → Step 0
  (verdicts come from `results.xml`, not sentinels). A *Makefile-orchestrated*
  sim usually reduces to a `.core` (the RTL/TB filelists) plus
  `pre_run_commands` (the per-test firmware/vector build the Makefile did before
  the sim). A directed testbench with no self-check has nothing to score until a
  sentinel is added. **Sentinel archaeology applies to SV/UVM testbenches only**
  (a Cocotb Target scores from `results.xml`; see `../refs/cocotb.md`). For an
  SV TB, work the source **now**: every wrinkle below reads as INCONCLUSIVE, or
  worse as a false PASS, at the first real run. Booley scans **stdout**, so a TB
  that writes its verdict only to a log file via `$fwrite` (Ibex does) needs a
  project-owned adapter, wrapper, or monitor that relays the verdict; treat
  vendored and upstream sources as preserved inputs, and edit one only with the
  user's explicit approval. Don't assume a tidy `PASSED` exists (biRISC-V
  signals success with a final `10. Comparision` line). Enumerate **four**
  categories from the TB source, never by grepping for "pass":
  1. **pass** wording;
  2. **fail** wording (assertion/mismatch/error);
  3. **exception / timeout** wording (watchdog fired, `$fatal`, max-cycles);
  4. **input / setup error** wording: the TB *cannot start* (a missing vector or
     firmware file, `$fopen` returned 0, a bad plusarg, an empty test list),
     usually followed by `$finish`. This is the dangerous one: such a run prints
     no fail wording, so unless the message is in `fail_sentinels` it scores
     **PASS**, especially after a pile of per-case successes. Grep the TB for
     `$fopen`, `$readmemh`, `$value$plusargs` and lift the exact wording of
     every early-exit path. **Then check how often the pass sentinel prints.** A
     per-case `TEST SUCCEEDED` firing ~96× in one run rests the verdict on the
     tie-break: **a fail sentinel wins ties** (`/booley-docs/FLOW-SIM.md` →
     "Pass/fail sentinels"). That makes a fail-dominant set safe with a
     repeating pass string, and a *missing* category-4 sentinel fatal. Record in
     row 5 that the set is fail-dominant by design, so nobody later "cleans up"
     the fail list.
- **Non-scalar toplevel ports.** For `lint` and `synth`, read the port list of
  the module you intend as the Target's `toplevel`; the two shapes have
  **different** answers.
  - **SystemVerilog interface ports** (`my_axis_if.snk s_axis`): the module
    cannot serve as a standalone lint/synthesis top (the flow stops on the
    design's own check, such as `Interface DATA_W parameter mismatch`, because
    unbound interfaces take default parameters). Add a thin **flat-port
    wrapper** that creates the interfaces with real parameters, instantiates the
    design, and exposes plain ports, and point the lint and synthesis Targets at
    it. `sim` is unaffected: a cocotb testbench brings its own wrapper.
  - **Packed-struct / user-typedef ports** (`input fp_operation_type op`):
    **no wrapper needed**, since a packed struct is a named bit vector the
    frontends flatten. Plan the Target on the real toplevel and add an
    **execution-time check** that the synthesis frontend (sv2v by default;
    `flow_options.frontend: slang` as the fallback) reads and lowers it. Record
    the row at `medium` confidence with the check attached; only a failed check
    brings a wrapper or the slang frontend into play, under the deviation rule.
- **Compiled software artifacts.** Start from `firmware`. Does the testbench
  need pre-built software to run — a firmware `.hex`/`.bin`, a `$readmemh`
  memory image, other toolchain-generated inputs? This is the single biggest
  hurdle when porting a **CPU core**: the TB boots a program the repo expects
  you to compile. Look for the tell-tales: a `$readmemh`/`$readmemb` in the TB,
  a `firmware/`, `sw/`, `fw/`, or `tests/` dir with `.c`/`.S`/`.asm` sources, a
  `Makefile` target that emits `.hex`/`.mem`/`.bin`, or a cross-compiler prefix
  (`riscv*-`, `arm-none-eabi-`, …) in the build scripts. If found, this is a
  **required toolchain**, not a data file: read `../refs/firmware-builds.md` →
  Step 0 before planning it (build on demand, never vendor a prebuilt blob).
- **Repository shape.** Start from `cores`, then `find . -type l` (the scan
  reads no symlink). Three topology traps are worth ten minutes before any
  config is planned. *Self-referential symlinks* make the tree infinitely
  recursive for walkers that follow them: run `find . -type l` early.
  *FuseSoC multi-core repos*: count the `.core` files and duplicate target names
  (Ibex: 208 cores declaring `lint` 54 times); you will qualify explicit Flow
  targets as `vlnv#target` and mark Doctor selections in the intended
  declarations, and colliding vendored cores are usually required dependencies
  that `FUSESOC_IGNORE` cannot hide. *Upstream targets aren't automatically
  trustworthy*: CAPI2's YAML-anchor idiom (`<<: *default_target` with a
  `filesets:` override) **replaces** the fileset list, and a published `.core`'s
  `provider:` block makes fusesoc re-download the core on **every** local run (a
  `403` through the egress proxy that names neither the block nor the fix; plan
  to delete it, see Step 2's upstream-`.core` traps). Real `fusesoc` validation
  needs the sandbox, so record an execution-time check, or plan to author
  `booley_*` targets with explicit filesets. **Write the check in raw-fusesoc
  syntax**, which is not Booley's:

  ```
  fusesoc --cores-root <dir holding the .core> run --setup \
          --work-root "$(mktemp -d)" --target <target> <vlnv>
  ```

  `<vlnv>#<target>` is a **Booley-surface spelling only**; raw fusesoc rejects
  it with `Illegal character in core name`. `--cores-root` is a *global* flag
  and must come **before** `run`. This raw check is for an in-tree `.core`
  (`<dir>` is the Project Root).
- **Git submodules.** Start from `submodules`; when it lists any, run
  `git submodule status`. If it lists any, add a
  decision row: every selected submodule must be **present, clean, non-shallow,
  and contain its pinned commit objects** before any worktree work (host-side
  `git submodule update --init --recursive`), `[submodules].paths` is needed
  only when some outer gitlinks should stay out of linked worktrees, and the
  execution-time check is that a new worktree comes up with the submodule
  populated. Mechanics: `/booley-docs/CONFIG.md` → "Git submodules".
- **Design scale.** Past ~250 files or ~150K LOC (`booley doctor` NOTEs it),
  plan an early ingest smoke (an `iverilog` compile of the full filelist) to
  prove the RTL is readable before config is authored around it, a small
  sub-block as the synthesis smoke target (a full-chip flatten can OOM a 30 GB
  host), and an explicitly named fast test pinned as the sim smoke so
  `doctor --deep` does not wander into a multi-hour suite.
- **Encrypted, vendored, or PDK-locked IP.** Encrypted RTL the Verilator/Icarus
  paths cannot read makes simulation red (Booley has no public
  licensed-simulator integration). Vendored cores you'd rather Booley not
  discover can be quarantined with a `FUSESOC_IGNORE` marker; those aren't
  blockers. Synthesis against a real foundry PDK (rather than the built-in
  reference physical-library flow) is outside the built-in flow (red for that
  flow).
- **Commercial EDA.** When the repository's flows use a commercial EDA tool
  (today Vivado) or the user asks for `fpga`, read `../refs/commercial-eda.md` →
  Step 0 (license reachability, row 14) before writing the `fpga` verdict.

### Output: the verdict table

Part A ends in a per-flow verdict table (the shape is §1 of
`../SETUP_PLAN_TEMPLATE.md`: flow, verdict, provisioning, one-line why).

Confirm with the user which of the feasible flows they actually **want** —
that, not mere feasibility, decides what gets configured. Green and yellow
flows are configured in Step 2; red and unwanted flows use
`[flows.<name>].enabled = false`.

**Unattended fallback for want-ness (row 1).** Want-ness has no codebase signal,
so configure every Green flow plus any Yellow one whose remaining wiring the
plan can fully specify from evidence (the exact command, the exact file to
author). Leave out Yellow flows that hinge on something only the user can supply
(a license host, a host EDA-tool install, an SDC or XDC the repo does not ship)
and all Red flows. Star row 1 `review` per flow-set ("configured sim/lint/synth;
fpga left out (Vivado present but untargeted)") and surface it in the final
report: configuring an unwanted flow is cheap to drop, silently skipping a
wanted one is the failure this fallback avoids.

**No native synthesis flow (row 1).** A native synthesis flow is an ASIC or FPGA
synthesis script, Makefile or CI target, or TCL flow that the repository's build
references. When the repository has none that works, the default for `synth` and
`fpga` is disabled (`enabled = false`), even when Part A rates them Green. This
overrides the unattended fallback above. Interactive: recommend disabled, give
that reason, and let the user opt in. Unattended: disable both, star row 1
`review` for them, and list them in the final summary. With both disabled, rows
10, 10a, and 23 and row 13's synthesis calibration are left out of the plan, and
Step 4 skips memory calibration. An explicit opt-in, either an interactive
answer or a hand-set `[flows.synth]` or `[flows.fpga]` table that does not
disable the Flow, configures synthesis as usual.

## Part B — Decision sheet

**Triggered rows.** Rows 8, 10, 10a, 14, and 23 (with the Tech Cell Replacement
subsection) are triggered rows: write one only when its trigger holds, and
otherwise leave it out of the plan. Every later Step reads an absent triggered
row as not applicable. The triggers:

- *Synthesis* (rows 10, 10a, 23, the subsection, and row 13's synthesis
  calibration): row 1 enables `synth` or `fpga`.
- *Commercial EDA* (row 14): the scan's `eda_tools` names `vivado`,
  `synth_design`, or `synth_ip`; a `cores[].targets[]` item's `tool` is
  `vivado`; Part A finds another commercial-EDA flow by hand; or row 1 enables
  `fpga` (a user request or a hand-set `[flows.fpga]` table).
- *Built inputs* (row 8): the scan's `firmware` is non-empty, or Part A finds a
  test input built from source or staged data (vectors, a Pre-Sim Commands
  build).

Turn the evidence into decisions. Every row carries: **decision · proposed
value · resolution mode · confidence (high/medium/low) · evidence (file paths /
script lines) · open question (if any)** — resolution and confidence are
separate columns (see "How a row resolves"). The standard checklist:

1. **Flows to configure** — from Part A plus the user's intent; per flow:
   enabled or not (`enabled = false` is the explicit opt-out), plus the Target
   it drives. Every enabled Flow executes inside the Sandbox. Record
   any approved commercial provisioning separately in row 14.
2. **`.core` ownership/placement strategy & Target set** — a native `.core` is
   reused (modernize the selected Target in place, no parallel Booley core,
   other EDA-tool-API Targets untouched unless the plan puts them in scope);
   with none, author a tracked project core at the Project Root or beside its
   RTL (`2-project-config.md`, 2a). Booley uses the core in place: no
   source-resolution symlinks. Native-core modernization findings outside the
   Doctor-selected Target surface are notes, not setup work. When several native
   cores could own the new Target, mark this row for user review instead of
   guessing.

   **Enumerate the full
   Target list here**, not just a name per intent: each Target with its intent,
   toplevel, and test list. The counting rule depends on the TB flavor (row 4);
   `/booley-docs/FLOW-SIM.md` (Cocotb Targets) is authoritative:
   - **Classic sentinel SV/UVM TB** — one Target per *intent* (sim / lint /
     asic / fpga). A distinct config (parameter/define set) or a distinct
     toplevel gets its own Target; nothing else does.
   - **Cocotb** — one Target per test module (the count and the cut on
     config-variant matrices: `../refs/cocotb.md` → Step 0).
   - **Neither flavor gets a Target per submodule** — that is over-authoring
     for setup.

   Where the set is under-determined (which configs matter, which toplevel is
   the real one), it's a **grill question**. Record `vlnv#target` qualifiers for
   explicit callers and mark the intended per-core Doctor targets.
   **Lint each planned Target name against the axis convention before
   approval:** `<axis>_<subject>`, lowercase snake_case, with `<axis>` one of
   `sim` / `lint` / `synth` / `fpga` (the axis is not derivable from `.core`
   metadata, so the name must carry it). Reject `asic_core` (use `synth_core`)
   and `synthesis`/`impl`; a vendored upstream `.core` keeps its upstream Target
   names and is exempt.
3. **Toplevel(s)** — per intent; **flat-port wrapper needed?** (from the
   non-scalar-ports determinant: interface ports ⇒ yes, packed-struct ports ⇒
   no + an elaboration check).
4. **Testbench flavor** — `sv`, `cocotb`, or `mixed` with a default (a project
   convention fixed at setup — **always a grill question**, never
   inferred silently).
5. **Sentinels** — the exact pass, fail, timeout/exception, **and input/setup-
   error** wording lifted from the TB source (all four categories from the
   testbench-style determinant), or the decision to insert Booley's markers.
   Record that the set is fail-dominant (the testbench-style determinant says
   why). **N/A for Cocotb Targets**: write `none — cocotb`.
6. **Test list** — which tests go in `tests.toml`, the runtime selector shape,
   and the pinned fast smoke test for large designs. **Pin the smoke test
   provisionally when you cannot time it.** The probing rules forbid running a
   sim in Step 0, and *fewest tests ≠ fastest* (a small div/sqrt set measured
   360.6 s against 12.4 s for a big single-cycle one). Write the value as
   `<target> (provisional — re-pin from measured timings)` at `medium`
   confidence, name **all** candidates, and add the execution-time check "time
   each candidate Target in Step 2 and re-pin the smoke to the measured
   fastest". Re-pinning is a *minor* deviation (one §3 line), never a
   stop-and-ask. **Does any test need a non-RTL build step before it can run**
   (per-case firmware compile, vector staging)? If yes, read
   `../refs/firmware-builds.md` → Step 0 (the Pre-Sim Commands shape); ask when
   the build recipe is unresolved.
6a. **Metrics — Enable metrics now or later?** A **defaults block** row, default
   `later` (adoption is optional; never nag). `now` adds exactly one
   `[<target>.sim]` table for every Target row 6 gives at least one Test, and no
   other table. It resolves `evidence-forced: later` when no Target has Tests or
   when `metrics.toml` has no `[defaults.sim]` bound (an empty table would be a
   load error), and `pre-set` when the file already holds a `[<target>.<flow>]`
   table: a Project-authored `metrics.toml` wins, since init never overwrites
   it, so Part A reads it. Unattended: `later`, `inferred`/high, no star.
   Explain Target Metrics on first use.
7. **Sandbox image** — base `booley-sandbox`, prebuilt `booley-sandbox-riscv`,
   or a project Dockerfile; driven by the toolchain determinant (firmware
   cross-compilers, `srec_cat`, Python dependency pins). Python dependencies
   alone use `[sandbox].pip_requirements` (`/booley-docs/SANDBOX.md` → "Python
   dependencies"); choose a hand-authored Dockerfile only when the project needs
   non-Python packages or EDA tools, or custom build steps `pip_requirements`
   cannot express. A cocotb 1.x testbench needs its own pins:
   `../refs/cocotb.md`.
8. **Data files & built artifacts** — vendor genuinely static inputs
   (`file_type: user` + `copyto`, force-add if upstream gitignores them); build
   anything a compiler emits on demand via a `post-setup` hook.
9. **Vendored cores** — which directories get a `FUSESOC_IGNORE` quarantine
   marker, and which colliding cores are required dependencies that can't be
   hidden.
10. **Constraints** — an SDC per synth Target, an XDC for FPGA; never authored,
    generated, or guessed by a Developer Agent. With `synth` and `fpga` disabled
    (row 1, "No native synthesis flow") leave this row out; otherwise
    resolve it per `../refs/synth.md` → Step 0.
10a. **Memory implementation** — classify every memory candidate of each enabled
    ASIC synthesis Target per `../refs/synth.md` → Step 0;
    leave the row out with synthesis disabled.
11. **Lint Targets** — recommend two by default: a Verilator lint Target with
    `verilator_options: [-Wall]` and a Verible style lint Target
    (`flow_options: {tool: verible}`). The user can decline either; record each
    as `yes` or `declined`. A **strong in-repo signal** (a
    `.rules.verible_lint`/`verible.filelist`, a CI job running
    `verible-verilog-lint`, or a format script driving
    `verible-verilog-format`) means the project already lints with Verible:
    record that Target `yes` and reuse the repo's rules file as a
    `file_type: veribleLintRules` fileset entry. When the Targets lint upstream
    RTL the Project does not own, tell the user that `-Wall` and Verible's
    default rules may report findings there, that Verilator findings can be
    waived in a `.vlt` file with `lint_off -file "<upstream path glob>"`, and
    that the Verible fileset can be scoped to the Project's own RTL. Never drop
    `-Wall` silently. Unattended: both `yes` (`inferred`/high, not starred).
12. **Elaboration Check** — record whether the project needs the stronger
    `sim --mode elab-only-standalone` module sweep; ordinary Simulation already
    records its authenticated build-stage outcome.
13. **Timeouts, synthesis calibration & memory** — `[flows.<flow>].timeout_ms`
    where evidence (CI runtimes, log stamps) suggests the defaults will not fit.
    With synthesis enabled, record the calibration and the Doctor matrix per
    `../refs/synth.md` → Step 0; with it disabled, record none.
14. **Commercial EDA authority** — for host-provisioned Vivado, record what
    `../refs/commercial-eda.md` → Step 0 lists. Never plan a host command path.
15. **AGENTS.md** — wanted? If a canonical `AGENTS.md` already exists, its
    fate (merge / overwrite / leave); any project gotchas the user wants
    recorded (Step 2 only writes gotchas that came from an instruction file or
    from the user — collect them here, not mid-execution).
17. **Specialists** — a **defaults block** row: default = none disabled. Every
    installed Specialist is discovered automatically; Step 2 writes
    `[specialists.<name>].enabled = false` only for an intentional opt-out.
    Show the optional Specialists (reviewer, coverage analyst) with that default
    (mutation testing is the `mutation` Flow, not a Specialist). Unattended:
    `inferred`/high, **no star**; an existing opt-out stays `pre-set`.
18. **Parity check (optional)** — a **defaults block** row: compare Booley's
    results with the repo's native build after the Step 4 gate, per phase and
    only where both use the **same EDA tool** (native VCS vs Booley Verilator is
    `none`, evidence-forced). Default `none` where no runnable native flow
    exists; propose `sim` (the script as evidence) when an identical native sim
    script exists. Optional and never blocking (`steps/5-parity.md`).
    Unattended: that default, `inferred` with confidence, **no star**.
19. **Agent backend (billing)** — preserve any `auth` policy recorded in
    `[agent]`; `booley init` records one only for `--auth api-key`. Record the
    row as `pre-set` with that table as evidence; the setup plan does not
    re-litigate it. Booley offers both Agent CLIs and picks the first usable
    one, so the plan chooses no CLI. When `auth` is missing, ask only for it
    and record it explicitly: the codebase cannot reveal which account the
    user intends to bill.
23. **Tech Cell Replacement** — with synthesis enabled, one Project-wide mapping
    and the plan subsection described in `../refs/synth.md` → Step 0; with
    synthesis disabled, leave out the row and the subsection.

Then add the **repo-specific rows**, numbering on from 24 — everything Part A
surfaced that the standard list doesn't name: generator steps, **git
submodules** (a row whenever either participating repository's
`git submodule status` is non-empty: the host-side
initialized/clean/full-history precondition, and `[submodules].paths` if only
some outer gitlinks should reach linked worktrees), **scope exclusions** (a VHDL
twin, a subsystem nobody
targets — say what is excluded and why, never leave it implied), multi-clock
timing intent, environment modules, a TB stdout tee, unusual directory layouts.
The checklist is the floor, not the ceiling.

Close with the **execution-time checks** list: every planned verification that
needs the sandbox (fusesoc target resolution, `-march` compile check, ingest
smoke, image EDA-tool probes, submodule population in a linked worktree). Steps
2–4 run these; include the synthesis checks `../refs/synth.md` lists. A failed
check that contradicts a decision triggers the deviation rule.

## Part C — The grill (interactive mode only)

This is the skill's most user-facing moment: the **onboarding voice**
(`SKILL.md`) is in full force. Every question carries its recommended answer and
a plain-English reason it matters.

Refine the decision sheet with concrete options and their tradeoffs:

- **Map the open rows as a dependency tree** and ask the whole **frontier**
  (every unresolved decision whose prerequisites are settled) in one round, then
  wait. High-impact choices (flow routing, TB flavor, image/toolchain, the
  **agent backend**, row 19) sit near the roots because reversing one late
  invalidates much of the sheet. Defer a question that depends on another still
  open in the round. After each response, record settled decisions, leave
  unanswered ones open rather than silently inferring them, and recompute the
  frontier. Every question carries a recommended answer, its evidence, and the
  plain-English trade-off.
- **The mandatory rows are non-negotiable.** Always asked: row 4 (unless
  evidence-forced) and row 19 only when init left a field unset. Evidence-forced
  or pre-set rows get one confirmation line; defensible-default rows enter the
  defaults block; low-confidence or no-defensible-default rows become questions.
- **The defaults block.** Present every expert row that is not evidence-forced
  or pre-set and has a defensible default as **one confirm block**: plain label,
  proposed default, one-line why. End with **"Accept these defaults, or name
  the ones to change."** A row leaves the block and becomes a question when its
  confidence is `low`, no default is defensible (undetected sentinels,
  ambiguous memory evidence, missing constraints, several native cores that
  could own a Target, more than ~12 Targets), or its value depends on an
  unanswered frontier question; rows depending on row 4 wait for that answer.
  Rows the user names become `user-confirmed`; accepted defaults are `inferred`
  at stated high or medium confidence. Unattended: take the defaults, without a
  star.
- **Codebase first**: never ask what the repo can answer. Ask to *confirm*
  low-confidence inferences, to *choose* where evidence genuinely
  under-determines (TB flavor, the Target set, host-EDA-tool placement), and to
  *supply* what only the user knows (license servers, which flows they care
  about). Depth is proportional: a clean single-core Verilator repo needs two or
  fewer questions plus one defaults block.

Format every question like this:

```md
❓ **Q1** - **<question title>**: <question body, including choices when useful>

➡️ <recommended answer, the supporting evidence, and why>
```

Stop only when the frontier is empty and no row remains silently assumed: every
row is `evidence-forced`, `pre-set`, `user-confirmed`, or `inferred` at stated
high or medium confidence (low-confidence rows never land in the defaults
block). When the frontier is empty, go straight to Part D; do not ask for a
separate confirmation of the shared understanding.

## Part D — Write the plan and get approval

Fill `../SETUP_PLAN_TEMPLATE.md` and write it to
`.booley/common/SETUP-PLAN.md`:

- **Header** — write `- **Report:** true | false` next to `- **Mode:**`.
- **§1 Feasibility** — the per-flow verdict table + determinant evidence.
- **§2 Decision sheet** — plain label first, with each Booley term explained
  in plain English on first use. Core rows (1-7 without 6a, and 19)
  and any triggered rows are table rows with the nine columns, split into
  **Decisions you made** (`user-confirmed`, `inferred`, and unattended `review`
  rows) and **Settled by your repo or existing config** (`evidence-forced`,
  `pre-set`). The defaults-block rows (6a, 9, 11, 12, 13, 15, 17, 18) go under
  **Defaults accepted** as one line each (row number, plain label, value,
  resolution, confidence, one-line evidence) while `inferred` without a star.
  A defaults row with any other resolution moves to the table group its
  resolution names. Put each group under its own `###` heading (the template
  already has **Defaults accepted**) with global numbering; repo-specific rows
  also need a plain label, explanation, and internal key.
  Include the execution-time checks list.
- **§3 Approval & deviations** — the approval record; the deviation log starts
  empty and is appended by execution steps.

**Interactive:** lead with a short plain-English summary of the shared
understanding, then show the complete plan and ask for exactly one action:
`approve`, `edit`, or `cancel` (default `cancel` on ambiguity). This is the
one gate. `edit` names what to change: apply it (returning to Part C for any
row it reopens), rewrite the plan, and ask the same single question again.
`cancel` leaves `status: draft` and stops. On `approve`, set
`status: approved` and continue to execution. **Unattended:** set
`status: auto-approved`, leave the `review`-flagged rows in place, and continue;
do not stall. The approval line records the contract: auto-approved, `N` rows
starred `review` for the user to audit, the rest `evidence-forced`, `pre-set`,
or `inferred`. If *every* mandatory row came back `review` (4 and any missing
row-19 choice), say so plainly in the final report: that is a plan the user has
to read, not a setup that ran itself.

Before writing an unattended plan, self-audit three mechanical invariants:

- no row says `user-confirmed` (nobody answered a question);
- every row containing independent choices has one resolution per item or is
  split into sub-rows; and
- a Python-only image decision uses `[sandbox].pip_requirements`, not a
  hand-authored Dockerfile.

Before execution begins, create the setup scratch root per `SKILL.md`, "Setup
scratch" (report mode records its Run ID and Scratch root in §3; default mode
records nothing).
