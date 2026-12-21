# Step 2 — Project config (.core, tests.toml, booley.toml, AGENTS.md)

> Part of the `booley-setup` skill. Run in order, or invoke this step alone
> with `booley-setup 2`. Most of this step runs inside the Sandbox. When
> the plan selects host-provisioned EDA, the small host-authority bootstrap
> below runs first, before that Sandbox is created.
> It **consumes the approved `SETUP-PLAN.md`** (Step 0): every decision-level
> choice — flow routing, target names, toplevels, TB flavor, sentinels, image,
> data-file strategy — is already made there. This step turns those decisions
> into config files and the Project's `AGENTS.md`
> ([2e](#2e-agentsmd-row-15)); it does not re-open them. When reality
> contradicts the plan, follow the deviation rule in `SKILL.md`.

## The three config artifacts

Booley's canonical Project config is split across **three** artifacts on two
sides of one line — **FuseSoC owns design-description (how to build); Booley
owns verification-intent (what to verify) and Sandbox Policy:**

1. **`.core` FuseSoC Target(s)** — *design-description*: source files
   (`filesets`), top modules (`toplevel`), build-time parameters/defines
   (`vlogdefine`/`vlogparam`), the EDA tool (`flow_options.tool`), and the
   build targets themselves.
2. **`.booley/config/tests.toml`** — *verification-intent*: per-Target test
   lists, the run-time `select` plusarg template, Test Variants, and the seed
   mechanism.
3. **`.booley/config/booley.toml`** (slimmed) — *execution policy + project
   meta*: each Booley Flow's `enabled` setting, the Sandbox Image,
   optional approved EDA provisioning, and `[project].name`.

For a fresh IP the job, end to end: list the RTL and TB files in `.core`
filesets and tag the testbench; author the Target set the plan settled — for an
SV testbench one per intent (sim/lint/ASIC synthesis), more only where a design genuinely
needs several (a distinct config or a distinct toplevel); for cocotb **one per
test module** (`cocotb_module` is per-Target); never one per submodule; make
each run's verdict legible (sentinels, or cocotb's `results.xml`); vendor
static data files and build compiled ones on demand; quarantine unwanted
vendored cores; then validate everything in-sandbox. Each item is detailed in
Phase 2 below.

## How this step runs

Three phases, and no approval gate — the plan approval in Step 0 was the gate:

1. **Gather config-level evidence** — inspect the repo for the details the
   plan deliberately left to execution (exact file lists, include dirs,
   parameter spellings).
2. **Draft** — author the three artifacts from the plan's decisions.
3. **Validate, write, report** — validate the drafts, write them, run
   `booley doctor`, and report with a decision log tying each value to a plan
   row or to evidence.

The one stop is the deviation rule (`SKILL.md`): a finding that contradicts a
**decision-level** plan row (the routing is wrong, the planned toplevel
doesn't exist, the TB flavor was misjudged) halts for the user; a config-level
detail just resolves here, logged in the plan's §3 when it shifts a plan
detail.

## The Sandbox, briefly

Every EDA tool executes inside the Sandbox. The standard image is
`booley-sandbox`; it mounts the worktree at `/work`, and `fusesoc` is pinned in
the image. Its
authoritative build recipes are Booley's bundled `data/docker/Dockerfile.base`,
`Dockerfile.substrate`, and `Dockerfile.wheel` —
there is **no** `.booley/` directory in a target project; the files ship
inside the installed `booley` package. Find the data dir with:

```
python -c "import booley, pathlib; print(pathlib.Path(booley.__file__).parent / 'data')"
```

Two project-side extension points:

- **`post-setup` hook** — `.booley/config/hooks/post-setup.sh`, `….py`, or
  extensionless `post-setup` runs in each worktree that
  `booley worktree prepare` prepares, and in the main checkout when
  `booley session up` starts the Sandbox; make it idempotent. A failure in a
  worktree removes what the run created; in the main checkout it warns and
  the Sandbox still starts. It may install/build dependencies, copy
  files, create symlinks, or prepare generated inputs. `booley measure` also
  runs it in its Git-less checkout of a commit, so it must not call `git`.
- **Project image** — to add open-source tools and project dependencies that
  must exist in every Sandbox, build an image extending `booley-sandbox` from
  `.booley/common/docker/Dockerfile` and point `[sandbox].image` at it.
  Commercial EDA tools require a built-in Booley provisioning policy; a custom
  Project image does not make one publicly supported.

## Host-authority bootstrap

Run this subsection on the host only when approved plan row 14 selects a
host-provisioned EDA installation. The plan must already name the opaque
registration, canonical installation root, exact Project Root, and whether an
approved License Profile is available.

First put the provisioning request in `.booley/config/booley.toml`; for the
current policy:

```toml
[eda.vivado]
provisioning = "host"
```

Then run the host-owned authority commands from the Project Root. The Grant is
the single source of truth selecting the planned Installation Registration:

```console
booley eda installation register vivado_2025_2 \
  --kind vivado --source /path/to/Xilinx/2025.2
booley eda grant add /canonical/project/root \
  --kind vivado --installation vivado_2025_2
booley init --seed
booley host doctor
```

If the administrator has approved a fixed floating-license topology, register
it before the Grant and add `--license-profile <name>` to `grant add`:

```console
booley eda license register <name> \
  --server-ipv4 <literal-ipv4> --server-hostid <server-hostid> \
  --lmgrd-port <fixed-port> --vendor-port <fixed-port>
```

Do not invent those values from Project files. When the approved paid-site
inputs are unavailable, omit the License Profile and record floating licensing
as an experimental, unverified limitation. After the authority and `booley host doctor`
are clean, create the issued Sandbox and move into it as item 3 of the
[execution phase](../SKILL.md#execution-phase-after-an-approved-plan) says,
then continue the rest of this step there; in a one-step run, the skill to
invoke again is `booley-setup 2`.

## Phase 1 — Gather config-level evidence

Step 0 already established the decision-level picture (flow routing, targets,
toplevels, TB flavor, sentinels, image, data files) — re-read `SETUP-PLAN.md`
before touching the repo, and start from its decision sheet rather than
re-deriving it. Prefer evidence from scripts, docs, manifests, CI, Makefiles,
filelists, and EDA wrappers over guesses:

Before authoring anything, re-confirm the active inputs that the approved plan
selected: every enabled synthesis Target, its reachable filesets and
dependencies, defines and parameters, generated sources, and native synthesis
scripts. Re-check the Flow's actual Liberty input and, for physical mode, LEF
input, the one authoritative Tech Cell Replacement location, and the plan's
per-Target coverage matrix. A changed source, define, parameter, dependency, or
Flow input is a decision-level contradiction; stop under the deviation rule
instead of silently widening the mapping.

- Inventory files with `rg --files`, excluding clearly transient or derived
  areas: `.git/`, local client settings, board logs/locks, build outputs,
  simulator/synthesis outputs, caches, dependency directories, and any
  `.core` found under a `build/`, `_build/`, or `.runtime/` tree (those are
  resolution artifacts, not sources).
- Read available docs and instructions: `README*`, `CONTRIBUTING*`,
  `CHANGELOG*`, `docs/`, `doc/`, `SPEC*`.
- Inspect CI, Makefiles, build scripts, `scripts/`, `sim/`, `tb/`, `dv/`,
  `test/`, filelists (`*.f`, `*.flist`), existing `*.core`, FuseSoC/Bender/
  IP-XACT manifests, and EDA scripts (`*.tcl`, `*.do`, `*.sh`, `*.py`).
  **Existing `.core`, FuseSoC/Bender/IP-XACT manifests, and `*.f` filelists
  are first-class evidence** — they map directly onto `.core` filesets,
  targets, and parameters.
- **Confirm the software-build dependency the plan flagged (row 8).** If a
  sim input is *compiled from repo source* (CPU-core firmware, a `$readmemh`
  ROM, generated RTL — tell-tales: `$readmemh`/`$readmemb` in the TB; a
  `firmware/`/`sw/`/`fw/`/`tests/` dir of `.c`/`.S`/`.asm`; a `Makefile`
  emitting `.hex`/`.mem`/`.bin`; a `riscv*-`/`arm-none-eabi-` prefix), it is
  a **required toolchain**, not a data file: record the missing compiler and
  remedy in the evidence grid (bake the toolchain into a project image +
  rebuild on demand — see "Data files & built artifacts" below). **Never**
  compile it once and vendor the prebuilt blob.
- Inspect `.booley/config/hooks/post-setup.*` if present — evidence of
  project-specific sandbox setup.
- Inspect the sandbox build recipes (the bundled `data/docker/Dockerfile.*`
  files above) and `/booley-docs/SANDBOX.md` when considering image
  provisioning or the Linux x86-64 host-provisioned Vivado policy. Treat
  floating FlexNet behavior as experimental until the required paid-site
  evidence exists.
- Read representative RTL/testbench headers only as needed to identify source
  dirs, include dirs, top modules, packages, and testbench tops.
- Read any existing `.core`, `.booley/config/tests.toml`, and
  `.booley/config/booley.toml`.

Keep the evidence as a Markdown table with columns `Topic`, `Evidence`,
`Chosen value`, `Source` (a `SETUP-PLAN.md` row, or this step's evidence);
carry the grid into the final report. Do not stop to have it approved — the
plan already was. Run any of the plan's execution-time checks that touch this
step's artifacts (target resolution, ingest smoke) as soon as the drafts
exist.

## Phase 2 — Draft config

If files exist, propose minimal diffs instead of wholesale rewrites.

### 2a. The `.core` (design-description)

Use the ownership decision recorded in plan row 2:

| Native `.core` present? | Required action |
| --- | --- |
| yes | Modify/modernize the appropriate native core; never create a parallel adapter core. |
| no | Author a tracked project core at the Project Root or beside the RTL. |

In a native core, touch only the Targets the plan selects; unrelated historical
or board Targets are not setup scope. If more than one native core is a credible
owner, stop and ask which should carry the new/modernized Target.

**Template:** `../CORE_TEMPLATE.yaml` (annotated shape; copy it into a real
`*.core` file — the template ships as `.yaml` only so `.core` discovery does
not pick it up).

Prefer one core with shared filesets and separate sim/lint/synth/fpga Targets.
When separate project-owned cores are justified by different ownership or
generation lifecycles, extract every repeated design file list into one
dependency core instead of copying it. The dependency core owns the reusable
filesets and a `default` Target that selects them; each adapter core declares a
fileset with `depend: [<dependency-vlnv>]` and adds only its flow-specific
testbench, wrapper, constraint, or waiver files. Before refactoring, record each
affected Target's complete resolved file order and compare it with the result:
FuseSoC emits dependency-core files before adapter-core files, so do not split a
core when that ordering cannot remain identical. A standalone YAML fragment is
not a CAPI2 composition mechanism, and YAML anchors do not cross files.

Use this split only when there are at least two real adapters. For one core,
local shared filesets keep the interface smaller. When refactoring an existing
Project, preserve both parts of every selectable Target's durable identity: the
declaring core's VLNV and the Target name. Durable evidence binds to that pair.

Authoring rules:

- **Tag the testbench.** Every TB fileset (or TB file) carries `tags: [tb]`.
  Source Isolation partitions RTL vs TB by this tag; an untagged TB is a
  setup-time error (`booley doctor`
  hard-fails a sim target whose TB is untagged).
- **Mark headers `is_include_file: true`** so synthesis feeds them as include
  *directories*, not as compiled sources.
- **Defines and parameters live here, not on the CLI.** A define is a
  `paramtype: vlogdefine` parameter; a `-G` parameter is
  `paramtype: vlogparam` with a **literal** `datatype` (no expr-params — see
  the security rules below).
- **Target names are project-unique**, follow `<axis>_<subject>` (`sim_`,
  `lint_`, `synth_`, `fpga_`, then a distinguishing subject,
  coarse to fine — `sim_soc`, `synth_matmul_b8`), and become the `<target>` in
  `SIM:{target}` / `LINT:{target}` / `SYNTH:{target}` and the value a
  Booley Flow passes as `--target`. The axis leads because nothing in CAPI2
  distinguishes an ASIC Target from an FPGA one — both resolve as `generic`.
  Do not author a `default` target unless another `.core` `depend:`s on this
  one — it is FuseSoC's dependency-build fallback, never a selectable config
  (drop it from a depended-on core and that core silently contributes zero
  filesets).
- **Per-Target Flow families:** the `fpga` name axis is authoritative:
  `fpga_*` ⇒ `FPGA:{target}`, regardless of the resolution tool. The
  FPGA Flow rebuilds those resolved inputs for its fixed Vivado backend, so an
  FPGA-axis Target does not also carry sim/lint/synth inputs. Unprefixed
  vendored Targets retain `tool: vivado` as a compatibility fallback. Other
  families follow their declared flow/tool: Verilator or Icarus simulation ⇒
  `SIM:{target}`; Verilator or Verible lint ⇒ `LINT:{target}`; Yosys synthesis ⇒
  `SYNTH:{target}`. Split intents into separate Targets when one design needs
  several.
- **Verilator 5 sim Targets need timing options.** Any event-driven Verilog
  TB (delays, `@(...)` waits — i.e. the normal self-checking TB this skill
  produces) fails Verilator 5 elaboration with `%Error-NEEDTIMINGOPT` unless
  the sim Target passes `--timing`. Give every verilator sim Target
  `flow_options: {tool: verilator, verilator_options: [--timing, --main, --exe]}`
  (`--main`/`--exe` generate and build the C++ main wrapper — there is no
  Booley-injected default). Icarus needs none of this.
- **Reset and X checking (Verilator, HDL or Cocotb).** To every Verilator sim
  Target that you write or adapt, add `--x-assign, unique, --x-initial, unique`
  to `verilator_options`, and the `xinit` Test Variant of §2b. For an HDL
  testbench, check the Target's main first: `--main` and `--binary` qualify; a
  Target's own C++ main (a `cppSource` file, no `--main`) qualifies only when
  it calls `commandArgs(argc, argv)` before it constructs the model. If it does
  not, add neither the options nor the Variant, and log a §3 deviation naming
  the file. A Cocotb+Verilator Target qualifies automatically (cocotb's
  `verilator.cpp` calls `commandArgs` before model construction). Skip Icarus
  Targets (HDL or Cocotb).
- **Verilator 5 also promotes warning classes to hard errors** that the RTL's
  own era never tripped — `%Error-ENUMVALUE` (assigning a non-enum value to an
  enum) is the common one, and it hits **lint** Targets as well as sim. Nothing
  in the design is wrong; the class was a warning when the code was written.
  The failure tail names the class in its `%Error-<CLASS>` token: copy it into
  `--Wno-<CLASS>` in that Target's `verilator_options` (or waive it in a `.vlt`
  file declared with `file_type: vlt` in one of that Target's filesets). Fix
  per Target, and note the waiver in AGENTS.md so a later reader knows it is
  an era gap, not a silenced real bug.
- **Lint Targets (row 11).** Author the Verilator lint Target with
  `verilator_options: [-Wall]` unless row 11 declined it, and a second Verible
  Target (suggested name `lint_<subject>_style`) with `flow: lint` +
  `flow_options: {tool: verible, booley: {doctor: [lint]}}` over the RTL
  fileset unless row 11 declined it; it runs `verible-verilog-lint` in the
  sandbox and sets `LINT:lint_<subject>_style`. Optional tuning is
  design-description in the `.core`: a single `file_type: veribleLintRules`
  rules-config file and/or `file_type: veribleLintWaiver` waiver files in the
  Target's fileset (analogous to Verilator's `.vlt`). For upstream RTL the
  Project does not own, follow row 11's waiver and fileset-scope guidance.
  Never change existing Target shapes.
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
- **`fpga` Targets:** `flow: generic`, `flow_options: {tool: vivado, …}`;
  `xdc` is a typed fileset, `top` is `toplevel`, and the board `part` plus
  `out_of_context` live in Target `flow_options`. **No `hooks:`** (see the
  validator rules below).
- **Trace: Icarus needs no wiring; an owned-main Verilator Target needs
  `trace_files`.** For **Icarus** sim Targets (including cocotb on Icarus),
  `booley flow sim --trace` works without any fileset change — Booley
  adds the `booley_vcd_dump` dump module from its `refs/` when it builds
  the traced Target.
  Do **not** add it to the design's fileset: a tracked `booley_vcd_dump.sv`
  adds a Booley file to the design's tracked sources. **Verilator** sim
  Targets get no dump module; they trace through their own C++ harness. For a
  Target that owns its C++ `main()` (`cppSource`, `--exe`), find the file its
  tracer opens (`->open("…vcd|fst")`) and set `[flows.sim].trace_files` to that
  name relative to `run_cwd`, e.g. `trace_files = ["sim.vcd"]`; otherwise
  `--trace` finds no waveform.
- **Vendored/example cores** you do not want discovered get a
  `FUSESOC_IGNORE` marker file in their directory — Booley's `.core` scanner
  skips any directory carrying one (mirrors FuseSoC's own scanner).

#### Editing a native `.core` in place

Required instead of authoring a parallel one when the repo already
ships the appropriate CAPI2 core. Modernize only selected Targets; leave
unrelated EDA-tool-API Targets intact. This has its own traps, and most only explode under *real* fusesoc while
Booley's cheap `.core` reader stays green. Re-validate after **every** `.core`
edit with the focused sandbox resolver command
`fusesoc --cores-root <dir> run --setup --work-root "$(mktemp -d)" --target
<target> <vlnv>` — raw fusesoc takes `--cores-root` *before* `run` and rejects
Booley's `<vlnv>#<target>` spelling. Reserve the full deep Doctor matrix for
Step 4's final gate:

- EDA-tool-API Targets (`default_tool:` + `tools:` blocks) should be
  converted to the flow API (`flow:` + `flow_options:`). Booley falls back to
  the declared EDA-tool family, but that cannot express whether a multi-purpose
  EDA tool such as Verilator means sim or lint. The rewrite shape is in
  `../CORE_TEMPLATE.yaml`.
- `depend:` keys must be YAML **arrays** — an empty scalar `depend:` parses
  fine and then kills target resolution with a truncated fusesoc error.
- **Delete the `provider:` block.** A published core often carries
  `provider: {name: github, user: …, repo: …}`, which tells fusesoc the sources
  live *remotely*: every local `fusesoc run` then tries to re-download the core
  instead of using the checkout you are standing in, and the sandbox egress
  proxy answers `403`. The error names neither the block nor the fix. The repo
  under setup **is** the source — drop the block. Doctor and Project checks
  reject a configured in-tree core with this offline-incompatible declaration.
- The yosys generic flow requires `arch:` (e.g. `arch: xilinx`) even when the
  value is meaningless for an ASIC run — dropping it fails only at resolution
  time.
- **Never invent CAPI2 keys.** Annotations go in `tags:`
  (`tags: [vendored]`) — an unknown key like `vendored: true` can invalidate
  the entire file under real fusesoc with all its targets.
- The YAML-anchor idiom (`<<: *default_target` + a `filesets:` override)
  **replaces** the fileset list, it does not merge — upstream targets built
  on it may be silently broken; list filesets explicitly in targets you
  author.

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

#### .core security rules

The generated config must pass Booley's structural `.core` validator (`booley
doctor` runs it). Author within these limits:

- **No `fpga` hooks.** A Target classified by its `fpga` name axis (or an
  unprefixed vendored Target using the `tool: vivado` fallback) must not declare
  a `hooks:` block. Commercial provisioning is a fixed, reviewed Booley policy;
  Project-supplied imperative hooks are not part of that policy.
  Resolution-time `generators` are fine for `fpga` (they run inside the
  Sandbox).
- **No expr-params.** Every `parameters:` entry must use a CAPI2 literal
  `datatype` (`bool`/`file`/`int`/`real`/`str`). An HDL expression cannot be
  a faithful `-G` vlogparam and Booley ships no evaluator, so
  resolve it to a literal, or express it as a `vlogdefine` whose value is the
  expression text.

#### Data files & built artifacts

*Static* data files the TB reads (`$readmemh` images, vector files) are
fileset entries with `file_type: user` and `copyto: <name-the-TB-opens>`,
staged into the build tree at that name.

- **Toolchain-built inputs are NOT vendored data — build them, don't commit
  them.** If the TB input is the *output of a compiler/assembler* the project
  ships source for — CPU-core firmware built from C/asm, a ROM image emitted
  by a build step, generated RTL — do **not** commit the prebuilt binary
  (e.g. a `firmware.hex`): it freezes one build in, hides the real dependency
  (the cross-compiler), and dirties the repo (the footprint guardrail in
  `SKILL.md`). Instead make the artifact reproducible **inside the sandbox,
  on demand**:
  1. Give the sandbox the missing toolchain.
     - **RISC-V cores** (ibex, picorv32, biriscv, …): use the prebuilt
       **`booley-sandbox-riscv`** image — it bakes a multilib RISC-V GNU
       toolchain (`riscv32/64-unknown-elf-`), `srec_cat`, Spike, and the
       RISC-V spec set. Just set `[sandbox].image = "booley-sandbox-riscv"`:
       `booley init` recognises the name and builds/refreshes the image
       itself. If the repo also has Python deps to bake (ibex), extend it in
       `.booley/common/docker/Dockerfile` with `FROM booley-sandbox-riscv`
       (mark `# booley:keep`) and point `[sandbox].image` at that image.
     - **Other toolchains**: add them to a project image extending
       `booley-sandbox` at `.booley/common/docker/Dockerfile` and point
       `[sandbox].image` at it. Tag it with a name *other* than the
       auto-generated `<slug>-booley-sandbox` (which `booley init` regenerates
       and would overwrite).
  2. Regenerate the artifact in each checkout from a
     `.booley/config/hooks/post-setup` hook (or a `.core` build step), e.g.
     `make TOOLCHAIN_PREFIX=riscv64-unknown-elf- firmware/firmware.hex`, so
     each checkout builds it from source rather than reading a stale
     committed blob.

  Reach for vendoring only for genuinely **static** inputs the upstream repo
  already ships and has no build step for (fixed test vectors, reference
  dumps).
- **Warning — vendored data files may be gitignored.** A static data file you
  legitimately vendor into a ported repo (e.g. a `*.bin` memory image the
  upstream ships) often matches the **upstream** repo's `.gitignore`.
  `git add` then silently does nothing, the file is never tracked, and the
  resolved build has no input — the sim fails downstream with a confusing
  error. Force-add it — `git add -f <file>` — and confirm it landed with
  `git ls-files <file>` (empty output means still untracked).

#### Default-on trace/log sinks (SETUP-25)

Many testbenches enable a waveform/trace/log dump *by default* — a Verilator
`+*trace*`/`--trace` build, an unconditional `$dumpfile`/`$dumpvars`, a
per-cycle `$fwrite`/`$fdisplay` to a file, or a vendored tracer module (e.g.
Ibex's `ibex_tracer` wrote 272MB **per run**; a runaway once left 27GB and
filled the disk, killing an in-flight synth). Grep the TB for `$dumpfile`,
`$dumpvars`, `$fopen`/`$fwrite`, and `trace`, and make every such sink
**default-off, opt-in via a plusarg** (e.g. wrap it in
`if ($value$plusargs("trace=%d", en) && en) …`) so a plain pass/fail
`sim` writes nothing. Booley's `--trace` path drives its own waveform;
the TB should not dump on every run. (Booley also enforces a per-run disk
budget — `[flows.sim].max_rundir_bytes`, default 5 GiB — that kills a
runaway, but a default-off sink is the real fix.)

#### Cocotb Targets

The project's testbench flavor — `sv`, `cocotb`, or `mixed` with a default —
is a **project convention fixed at setup**, not a per-session choice
and was decided in the plan's row 4 (a mandatory grill
question in Step 0); read it from `SETUP-PLAN.md`, don't re-ask. Targets
authored here embody it, and the Developer Agent follows the existing
Target's shape.

A **Cocotb Target** is an ordinary sim Target whose flow options declare the
Python test module. The authoring shape:

```yaml
filesets:
  rtl:
    files:
      - rtl/counter.sv
    file_type: systemVerilogSource
  tb:
    files:
      - tb/test_counter.py: { file_type: user, copyto: test_counter.py }
      # multi-file TBs: copyto preserves the package layout in the build root
      - tb/helpers/util.py: { file_type: user, copyto: helpers/util.py }
    tags: [tb]                     # Source Isolation partition, same as SV

targets:
  sim_cocotb:
    filesets: [rtl, tb]
    toplevel: counter              # what the Python TB attaches to (see below)
    flow: sim
    flow_options:
      tool: icarus                 # v1: icarus or verilator
      cocotb_module: test_counter  # marks this as a Cocotb Target
      iverilog_options: [-g2012]   # SystemVerilog sources need -g2012
      # For verilator, replace iverilog_options with:
      # verilator_options: [--timing, --x-assign, unique, --x-initial, unique]
      timescale: 1ns/1ps
```

Rules that differ from SV Targets:

- **`toplevel` is whatever the Python TB attaches to.** Usually the DUT
  itself: no HDL wrapper, cocotb's `dut` handle IS the toplevel. **But not for interface-based
  designs.** If the DUT carries SystemVerilog interfaces on its ports
  (`taxi_axis_if.snk s_axis_tx`), cocotb's BFMs bind to interface *instances*
  (`AxiStreamBus.from_entity(dut.s_axis_tx)`) — and an instance has to be
  instantiated somewhere, so such projects ship a thin HDL wrapper per
  testbench that declares the interfaces and instantiates the DUT. **That
  wrapper is the `toplevel`**, and it is often named after the test module
  (`toplevel: test_taxi_eth_mac_10g` + `cocotb_module:
  test_taxi_eth_mac_10g`). This works as-is — do not go hunting for a way to
  make the DUT the toplevel; point `toplevel` at the module the TB actually
  drives. (The same design will also need a *flat-port* wrapper for
  lint/synth — a different wrapper, with plain signal ports; see the
  non-scalar-toplevel-ports determinant in `0-plan.md`. Packed-struct ports are
  *not* this case and need no wrapper.)
- **`tests.toml` lists cocotb test IDs** (a plain test's function name; a
  generated test's rendered ID, such as `run_test_tx/ifg=12`; its bare function
  name matches no test and the run comes back inconclusive), and must **not**
  declare a `select` plusarg template — selection is an env-var filter Booley
  builds; a `select` on a Cocotb Target is a setup-time error (see
  TESTS_TEMPLATE.toml's cocotb section). `skip` works unchanged.
- **No sentinels.** The verdict comes from cocotb's `results.xml`; do not add
  `pass_sentinels`/`fail_sentinels` for a Cocotb Target's sake.
- **Image-provisioned only in v1**: the image pins cocotb 2.x
  plus `numpy`, `cocotbext-axi`, `cocotbext-uart` (no network in Booley Flows —
  anything else is vendored in the project tree; note `cocotbext-spi` has no
  cocotb-2.x-compatible release yet). Commercial simulators are unsupported.
- **A project on different pins bakes its own image.** Upstream testbenches
  that use `TestFactory` or `cocotb.utils.get_time_from_sim_steps` are
  **cocotb 1.x** and will not run on the 2.x base image. Point
  `[sandbox].pip_requirements` at the project's own pin set (from its
  `tox.ini` / `requirements.txt`) and re-run `booley init` to build the
  project image. **`[sandbox].pip_requirements` is the only source of baked
  deps — nothing is auto-discovered**, so a `requirements.txt` at the Project Root is
  ignored until you list it here. Any path (any name, any depth, relative to
  the Project Root) works; `init` warns on an entry it can't find. Booley speaks
  both dialects — it probes `cocotb-config --version` and emits `TESTCASE`
  instead of `COCOTB_TEST_FILTER` on 1.x, with no config from you.
  **Bake the FULL pinned stack, not the subset the TB seems to need.**
  Testbenches routinely `import cocotb_test.simulator` and `import pytest` at
  module scope for a pytest entry point Booley never calls (Booley drives the
  simulator itself). They look like trimmable test-*runner* deps, but they
  run at **import** time, so dropping them makes cocotb fail to import the
  testbench at all — and that costs an image rebuild plus a session recreate
  to undo.
- **One module per Target.** Multiple test modules require multiple Targets.
- Point new-TB authoring at `refs/cocotb_tb_style_guide.md` (the SV
  `tb_style_guide.md` does not apply to Python testbenches).

### 2b. `tests.toml` (verification-intent)

Per-Target test lists, an optional run-time selector, Test Variants, and
seeds. A **Test Run** is one Test Variant simulated with one seed, written
`test[+variant][@seed]`; every key below decides which Test Runs a Target can
run. Full rules: `/booley-docs/TESTS.md`.

**Template:** `../TESTS_TEMPLATE.toml`.

- A Target section holds only `tests`, `test_list`, `skip`, `select`, `env`,
  `seed`, `default_seed`, and `variants`. Any other key fails to load.
- A section sets `tests` **or** `test_list`, never both.
- A Test or Test Variant name is not empty, is at most 512 UTF-8 bytes, is not
  `default`, does not start with `-`, and contains no whitespace, control
  character, `+`, `@`, `<`, `>`, quote or backslash. When the repository's own test names break this rule
  (for example `axi+burst`), register a conforming name and map it to the
  native one in the testbench or a Pre-Sim Command; record the mapping as a
  finding.
- `select` must be **exactly one well-formed option token** with no whitespace:
  either a plusarg (leading `+`) or a getopt argument (leading `-` / `--`).
  It must contain `{index}` or `{name}`, the only fields that substitute, and
  cannot start with `++` or `+-`. The default is `+test_id={index}`;
  CPU harnesses may instead use forms such as `--meminit=ram,{name}`.
- **Seeds.** Every Test Run of a seeded Target gets an explicit seed, by
  default `1` (the Default Seed). Check how each sim Target is seeded and write only what it
  needs:
  - Verilator, HDL testbench: Booley passes `+verilator+seed+<seed>`. Declare
    `seed = "+seed={seed}"` (or the testbench's own option) only when the
    testbench reads its seed from an argument of its own.
  - Icarus, HDL testbench: seeded only through a `seed` template. Without one
    the Target is unseeded and refuses every seed. Declare the template when
    the testbench reads a seed argument; otherwise leave the Target unseeded
    and say so in the plan.
  - Cocotb Target: Booley sets cocotb's seed variable (and also passes
    `+verilator+seed+<seed>` on Verilator). Do **not** declare `seed`; it is an
    error there.
  - `default_seed` (1..2147483647) changes one Target's Default Seed. Set it
    only when the repository's regression uses a fixed seed other than `1`.
- **Test Variants.** When the repository runs one test with several argument
  or environment sets (iteration counts, fault modes, a verbose flag), declare
  each set as a Variant under `[<target>.variants.<test>]` and name one as
  `default`. Do not register one Test per argument set, and do not move the
  arguments into the Target. A Variant is a list of arguments, or a table with
  `args` and `env`. A Variant argument cannot set the `select` option, the
  `seed` option, `+verilator+seed+`, `+verilator+coverage+file+`, `+trace`, or
  a plusarg the `.core` Target declares as a parameter. On a Verilator Cocotb
  Target a Variant may carry runtime plusargs (`+...`) and `env` (`-`-prefixed
  switches are refused); on other Cocotb simulators a Variant carries `env`
  only.
- **The `xinit` Variant.** For each Target that got the x-init options (§2a),
  add `xinit = ["+verilator+rand+reset+2"]` to the Variants of its reset Test
  and its smoke Test (plan row 6) where you can identify them, otherwise of its
  first registered Test. A Test without Variants also gets `default = "plain"`
  and `plain = []`; a Test that already has Variants keeps its default and
  gains `xinit`. Add no all-ones Variant. See `/booley-docs/FLOW-SIM.md` →
  "Reset and X checking".
- An `env` table (Target or Variant) cannot set `MODULE`, `TESTCASE`,
  `TOPLEVEL`, `TOPLEVEL_LANG`, `RANDOM_SEED`, `LIBPYTHON_LOC`, `PYTHONPATH`,
  `LD_LIBRARY_PATH`, or any `BOOLEY_*`, `COCOTB_*`, `PYGPI_*` or `GPI_*` name. A
  Variant's `env` also cannot set a variable the Target's `env` table sets.
- Pre-Sim Commands that stage a different input per Variant or seed read
  `BOOLEY_TEST_VARIANT`, `BOOLEY_TEST_SEED` and `BOOLEY_TEST_RUN_NAME`;
  `BOOLEY_TEST_NAME` stays the bare Test name.

### 2c. The slimmed `booley.toml` (execution policy)

**Template:** `../BOOLEY_TEMPLATE.toml`.

What goes here:

- **Synth Waivers — only evidenced entries.** Write one top-level
  `[[synth_waivers]]` entry (`module`, `kind` = `latch` or `comb_loop`,
  `reason`) for each module and kind the plan recorded from RTL evidence,
  and none when the plan records none. Never add a waiver to make a run
  pass: a failing run prints a ready-to-paste entry, but each entry is a
  claim about the design that review approves.
- **Agent backend — preserve row 19 exactly.** Carry a recorded `auth` value
  forward unchanged; when it is missing, write only the value settled during
  planning. Write no other `[agent]` key;
  keep an existing `[agent.git]` identity unchanged: it controls the default
  author and committer for Developer Agent checkouts.
- **MCP tool availability — exactly what the plan decided.** Every installed
  built-in and every valid MCP tool under `.booley/config/mcp_tools/` is
  discovered automatically. Write `[flows.<name>].enabled = false` for an
  explicit Flow opt-out; use `[specialists.<name>].enabled = false` for a
  Specialist. Protocol utilities have no Project enable switch.
  There is no source allowlist.
- **First-run Flows start disabled** (`enabled = false`) for `sim`,
  `lint`, and `synth` unless the user explicitly asks
  to wire a flow now. Every Flow command runs in the Sandbox; the EDA
  tool (verilator/iverilog/yosys/vivado) lives in the `.core` Target's
  `flow_options.tool`. Host-provisioned Vivado is requested separately with
  `[eda.vivado]` and requires an exact Project Grant.
- **Every Flow call names its Target explicitly.** There is no target fallback
  in `booley.toml`. Select Doctor's matrix in each `.core` Target with
  `flow_options.booley.doctor: [sim, lint, synth, fpga]`, listing only the
  compatible Flows that should audit that Target. An enabled Flow with no
  marked Doctor Target fails plain Doctor; either mark one or set
  `enabled = false` to opt out. Targets omitted from the list remain available
  for explicit CLI/MCP calls. FPGA is optional: if neither `[flows.fpga]` nor a
  Target marked `doctor: [fpga]` exists, plain Doctor reports that axis as not
  applicable. Plain Doctor dry-runs marked FPGA Targets and probes Vivado;
  `--deep` names their manual implementation commands but skips the long runs.
- **Doctor runs the whole synthesis matrix.** Mark every synthesis Target that
  setup must validate with `booley: {doctor: [synth]}`. Deep Doctor runs all of
  them, and `booley resources` reports their peak memory, which sizes
  `[sandbox].memory` in Step 4; there is no separately configured calibration
  Target.
- **Size the Memory Budget.** Booley admits each EDA Job against a Memory
  Budget taken from `[sandbox].memory`, the one container cgroup limit; do not
  write `[jobs].heavy_memory`, `[jobs].max_heavy`, `[jobs].max_light` or `[jobs].queue_max`: these keys are removed
  (memory admission replaced the first two and `max_light`; the Job queue has no limit) and
  `booley.toml` refuses them. Step 4 sizes `[sandbox].memory` from the real
  heaviest-target synthesis. For a Project that uses Vivado, write `[jobs.seats] vivado = <seats>`
  from the license; Doctor fails without it.
- **Author the Simulation fail-path self-test now, before Step 4.** Simulation
  needs a conventional deliberately bad fixture that the Flow grades as a
  design failure; Doctor infers the known-good case from the Flow's configured
  first Doctor Target. Lint needs no fixture. For simulation, mirror
  replacement build-tree files
  beneath `.booley/config/selftest/sim/bad-overlay/` (Project input: commit it
  with the rest of the Booley Directory); every overlay file must match an
  existing staged file in the Target's resolved FuseSoC build tree (an
  unmatched path fails staging). Use the `copyto` destination for scaffold or
  `copyto` entries (for example, `<name>.sv`), or `src/<sanitized_core>/<path>`
  for non-scaffold `.core` entries without `copyto`, where `<path>` is relative
  to the `.core` file's directory and FuseSoC normalizes `name:` to 4-part
  `vendor:library:name:version` (defaulting an omitted version to `0`) before
  stripping leading `:` and replacing remaining `:` with `_`, preserving
  interior empty components (`acme:ip:demo:1.0` → `acme_ip_demo_1.0`,
  `acme:ip:demo` → `acme_ip_demo_0`, `acme::demo:1.0` → `acme__demo_1.0`,
  `::my_ip:0` → `my_ip_0`; when unsure, derive from the `.core` file or check a
  scratch `fusesoc run --setup --build-root <scratch-dir>` tree). The overlay
  must build and then fail
  the selected smoke Test behaviorally — a compile-only failure is insufficient.
  Doctor applies the overlay only
  to its bad run, so do not leak this internal fixture through a
  `pre_run_commands` branch. Use the self-test conventions in Step 4, which
  consumes this fixture; it must not be the first step to discover it was
  omitted.
- **Sentinels** (SV Targets; the plan's row 5): make sure a run's verdict is
  legible — either the TB emits `[SIM_RESULT] PASSED`/`FAILED`, or set
  `[flows.sim].pass_sentinels`/`fail_sentinels` to the TB's own wording.
  Keep upstream/vendored testbenches unchanged when a project-owned adapter,
  wrapper, or monitor can expose their existing verdict. Modify an upstream
  source only when the approved plan explicitly chose that ownership cost.
  (Cocotb
  Targets are exempt — verdicts come from `results.xml`; sentinels are
  ignored.) **Write the set fail-dominant**: `fail_sentinels` must carry the
  TB's *input/setup-error* wording too (a missing vector or firmware file —
  `"… is not available!"`, `$fopen` failed — then `$finish`), not just its
  assertion failures. A pass sentinel that prints once per case has usually
  printed dozens of times before such a run dies, so without that entry the
  run scores **PASS**. A fail sentinel wins ties (`/booley-docs/FLOW-SIM.md` → "Pass/fail sentinels"), which is exactly
  what makes the fail-dominant set safe — prove it with the deliberate
  fail-path run below (delete an input, expect FAIL).
- **Per-test non-RTL build steps** (the plan's row 6): declare them as
  `[flows.sim].pre_run_commands` — shell lines run inside the Sandbox
  before each sim run, under the `BOOLEY_*` env contract
  (`BOOLEY_TEST_NAME`, `BOOLEY_RUN_CWD`, …). Pair with `run_cwd` when the TB
  reads fixed-name inputs (e.g. `$readmemh("inst.pat")`) from a specific dir,
  and bake the toolchain the commands need into the project image.

### 2d. metrics.toml (row 6a)

`booley init` writes `.booley/config/metrics.toml` with the default bounds and
no table. With row 6a `later` or `pre-set`, do not edit it. With `now`, after
the `.core` files and `tests.toml` are written, run `booley cheat --metrics`
and copy the `[<target>.sim]` header line, spelled exactly as listed, of every
Target that has at least one registered Test. The listing writes a selector
that reaches exactly that Target: the bare name, or the quoted `vlnv#name`
identity when a bare name (such as a `tests.toml` key shared by several cores)
is ambiguous. Never derive a header from the `tests.toml` key. Add each header
as an empty table below the defaults unless the file already declares it (a
resumed run), and no other table or key. A Target the
listing marks as unreachable gets no table and one §3 deviation line. Then run
`booley measure --validate` and expect `N tables`, each with the defaults'
bound count. If `metrics.toml` is missing, record a deviation and have the
host re-run `booley init`; do not author the defaults by hand.

### 2e. AGENTS.md (row 15)

Create a minimal Project-level `AGENTS.md` for Developer Agents doing RTL work,
from `../AGENTS_TEMPLATE.md`. The file is high leverage: do not auto-write,
pad, or invent facts. With row 15 "not wanted" and no canonical file, skip this
section.

**Location.** The canonical file is `<booley_dir>/config/AGENTS.md` (usually
`.booley/config/AGENTS.md`), versioned with the rest of the Project config; do
not hardcode `<booley_dir>`. The Project Root carries only generated
`AGENTS.md` and `CLAUDE.md` links to it. Write the canonical file here; Step
4's host visit runs `booley init`, which creates or repairs the links. When you
run this Step alone, have the user run `booley init` on the host afterward (a
hand-written Sandbox runs it in place).

**Inputs.** Read the existing canonical file and any Project Root `AGENTS.md`
(migrate its content), `README.md`, the Project's glossary map and glossaries
if it has any, `.booley/config/booley.toml`, the `.core`
files, and `tests.toml`; list top-level directory names only when docs or
config mention source or spec roots. A missing file is not an error. Do not
read RTL, testbench, or test contents by default.

**Template bullets.**

- Follow the template's two sections. Keep its worktree bullet verbatim; omit
  it only when worktree guidance is irrelevant.
- Keep the `booley_status` bullet and the two Sandbox bullets ("Inside the
  Sandbox…" and "If `booley_status` is absent…") verbatim. They tell the
  Developer Agent how to point the user to files and changes, and why the
  Booley Flows are missing on the host. Doctor warns if the "Inside the
  Sandbox" bullet goes missing.
- Keep the RISC-V reference-docs bullet verbatim only when `booley.toml`
  selects `booley-sandbox-riscv`; otherwise remove it.
- Keep the Metric-Driven Development bullet verbatim, adding it only when the
  file does not already contain `booley cheat --metrics`. This holds for every
  row 15 fate that leaves a canonical file, including leave, where the pointer
  is the one line this step adds.
- Keep the Booley docs bullet verbatim, adding it only when the file does not
  already contain `booley.dev/llms.txt`, for every row 15 fate that leaves a
  canonical file.

**Content.** Only concrete, durable facts that change RTL work, in Booley's
canonical terms. Gotchas come from an existing instruction file or the user's
row 15 answers, never inferred from the README, sources, or config. Omit repo
maps and large directory listings, `booley init` or setup instructions, raw
simulator command guesses, Developer Agent lifecycle or execution-mode
instructions, generic verification or coding advice, duplicated README
material, and Booley internals that do not guide daily RTL work. Fill what is
confident, omit the rest, and report the omissions.

**Writing.** Apply the fate row 15 decided for an existing canonical file
(merge, overwrite, or leave) and show what is kept, removed, or added; for a
new file, show all of it. The plan approval covers the write. The one
exception: an existing file with no decided fate is a plan gap, so stop and ask
before merging or overwriting (deviation rule). Report whether the file was
created, merged, overwritten, or left unchanged, and whether a Project Root
`AGENTS.md` is a tracked copy rather than a generated link.

### Presenting the draft

Per the **onboarding voice** (SKILL.md) — assume the reader is new to Booley.
Before showing the proposed config, give a concise plain-English setup summary.
Restate (don't re-derive) the three artifacts, the first-run Flow and Specialist opt-outs,
and why those capabilities start disabled, then cover the project-specific bits:

- **What the standard Sandbox Image likely provides:** common open-source RTL
  tooling — FuseSoC, Verilator, Icarus Verilog, Yosys/ABC, sv2v, bwave, Make,
  GCC/G++, Python, Node.js, and npm. Rust is not included; projects that compile
  Rust need a reviewed project image with a pinned toolchain. Project extras
  (RISC-V GCC toolchains, `srec_cat`, firmware SDKs) still need evidence or user confirmation;
  `booley doctor` can verify the actual image. Licensed EDA support exists only
  through a built-in provisioning policy (currently Vivado 2025.2), not an
  environment module or arbitrary Project extension.
- Whether `.booley/config/hooks/post-setup.*` exists or should be proposed
  later to prepare project-specific sandbox dependencies.
- Whether `[sandbox].image` is needed because the project depends on EDA tools
  that must be installed before any sandbox command starts.
- **Which decisions came from evidence:** name the files or directories that
  justify project name, filesets, include dirs, top modules, targets,
  parameters, defines, and test lists.

Prefer beginner-readable language, for example:

> I have not written anything yet. This is the proposed first Booley config.
> The `.core` file describes how the design builds (files, tops, parameters);
> `tests.toml` lists the tests to run; `booley.toml` keeps each Flow and Specialist visible
> but not yet wired to a real EDA flow. The next setup skills will wire
> simulation, lint, and synthesis.

## Phase 3 — Validate drafts

Before writing:

- Parse the `.core` as YAML and `tests.toml`/`booley.toml` as TOML.
- Confirm referenced source/include files and category dirs exist.
- Confirm every sim target has a `tags: [tb]` fileset, target names are
  project-unique, parameters use literal datatypes, and no `fpga` hooks are
  present (the security rules in 2a).
- Confirm `tests.toml` `select` templates are single well-formed option tokens.
- Confirm Doctor's `tests.toml` lines: the file is valid, and each sim Target
  is reported as seeded through the mechanism you intended, or as unseeded
  for the reason you recorded.
- Run `booley doctor` (its "FuseSoC .core checks" phase runs exactly these
  audits). For a changed Target, use the focused `fusesoc run --setup` command
  above during iteration; Step 4 owns the final deep gate.
- Where practical, run each Booley Flow in the sandbox against a resolved Target
  (`booley flow <name> --quiet …`) and prove the fail path with a deliberate
  mutation — a passing-only check is not evidence the Flow can detect a
  regression. Step 4 (Doctor) formalizes this as the convention-discovered
  per-Flow fail-path self-test.
  **These quiet runs can take minutes** — start
  them detached and poll them per SKILL.md → "Waiting on long runs". Never park
  "standing by" mid-run. This is also where the plan's smoke pin gets its real
  numbers: time every candidate Target, re-pin the smoke to the measured
  fastest, and log the re-pin in the plan's §3 (a minor deviation) — the
  host-side guess is routinely wrong, since test count does not predict runtime.
- Report validation failures as blockers or explicit low-confidence
  assumptions.

## Phase 4 — Write, validate, and report

Once the drafts validate, write the files — the plan approval in Step 0
covers the writes; there is no per-file gate. Re-read them from disk, run
validation again (`booley doctor`) when practical, then present the result as
a review artifact (not a question):

- Exact content for new files, or unified diffs for existing files, with a
  beginner-readable summary of what each file does.
- A decision log tying each non-obvious value (fileset membership, tags, EDA tool
  choice, toplevel, parameters, test lists) to its `SETUP-PLAN.md` row or to
  this step's evidence — anything tied to neither is a deviation and belongs
  in the plan's §3. List `metrics.toml` with its row 6a tie.
- A short note that leaving a Flow disabled (`enabled = false`) is expected at this stage and will be wired
  on by the per-Flow setup skills.

## Project configuration notes

Do not put `[developer]` or `[jobs].max_tickets` in the Project configuration;
Doctor treats
them as ignored settings with delete fixes.
