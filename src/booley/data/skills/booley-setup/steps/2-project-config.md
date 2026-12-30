# Step 2 — Project config (.core, tests.toml, booley.toml, AGENTS.md)

> Part of the `booley-setup` skill. Run in order, or invoke this step alone
> with `booley-setup 2`. Its commands run inside the Sandbox (`SKILL.md`,
> "Host or container?"). When the plan selects host-provisioned EDA, the small
> host-authority bootstrap in `../refs/commercial-eda.md` runs first, before
> that Sandbox is created.
> It **consumes the approved `SETUP-PLAN.md`** (Step 0): every decision-level
> choice — flow routing, target names, toplevels, TB flavor, sentinels, image,
> data-file strategy — is already made there. This step turns those decisions
> into config files and the Project's `AGENTS.md`
> ([2e](#2e-agentsmd-row-15)); it does not re-open them. When reality
> contradicts the plan, follow the deviation rule in `SKILL.md`.

## The three config artifacts

Booley's canonical Project config is split across **three** artifacts:
**FuseSoC owns design-description (how to build); Booley owns
verification-intent (what to verify) and Sandbox Policy.**

1. **`.core` FuseSoC Target(s)** — *design-description*: source files
   (`filesets`), top modules (`toplevel`), parameters and defines, the EDA tool
   (`flow_options.tool`), and the build targets themselves.
2. **`.booley/config/tests.toml`** — *verification-intent*: per-Target test
   lists, the `select` plusarg template, Test Variants, and the seed mechanism.
3. **`.booley/config/booley.toml`** (slimmed) — *execution policy + project
   meta*: each Booley Flow's `enabled` setting, the Sandbox Image, optional
   approved EDA provisioning, and `[project].name`.

## How this step runs

Three phases, and no approval gate (the plan approval in Step 0 was the gate):
**gather** the config-level evidence the plan left to execution (file lists,
include dirs, parameter spellings), **draft** the three artifacts from the
plan's decisions, then **validate, write, and report** with a decision log tying
each value to a plan row or to evidence.

The one stop is the deviation rule (`SKILL.md`); a config-level detail that
shifts a plan detail is logged in the plan's §3.

## The Sandbox, briefly

Every EDA tool executes inside the Sandbox (standard image `booley-sandbox`,
worktree mounted at `/work`). Its build recipes are Booley's bundled
`data/docker/Dockerfile.base`, `Dockerfile.substrate`, and `Dockerfile.wheel`:
there is **no** `.booley/` directory in a target project. Find the data dir
with:

```
python -c "import booley, pathlib; print(pathlib.Path(booley.__file__).parent / 'data')"
```

- **`post-setup` hook** — `/booley-docs/CONFIG.md` → "Worktree setup hooks"
  says where it lives and when it runs. Make it idempotent, and keep `git` out
  of it: `booley measure` also runs it in a Git-less checkout of a commit.
- **Project image** — `.booley/common/docker/Dockerfile` extends
  `booley-sandbox` for project dependencies (`/booley-docs/SANDBOX.md` →
  "Custom sandbox image"). A custom image does not make commercial EDA tools
  publicly supported; they need a built-in provisioning policy.

## Phase 1 — Gather config-level evidence

Step 0 already established the decision-level picture (flow routing, targets,
toplevels, TB flavor, sentinels, image, data files) — re-read `SETUP-PLAN.md`
before touching the repo, and start from its decision sheet rather than
re-deriving it. Prefer evidence from scripts, docs, manifests, CI, Makefiles,
filelists, and EDA wrappers over guesses:

With synthesis enabled, re-confirm the plan's synthesis inputs per
`../refs/synth.md` → Step 2 before authoring anything.

- Inventory files with `rg --files`, excluding transient or derived areas
  (`.git/`, client settings, logs and locks, build and simulator/synthesis
  outputs, caches, dependency directories, and any `.core` under a `build/`,
  `_build/`, or `.runtime/` tree: those are resolution artifacts).
- Read the docs and instructions (`README*`, `CONTRIBUTING*`, `docs/`,
  `SPEC*`), CI, Makefiles, build scripts, filelists (`*.f`, `*.flist`), and EDA
  scripts. **Existing `.core`, FuseSoC/Bender/IP-XACT manifests, and `*.f`
  filelists are first-class evidence**: they map onto `.core` filesets,
  targets, and parameters.
- **Confirm the software-build dependency the plan flagged (row 8).** If a sim
  input is compiled from repo source (firmware, a `$readmemh` ROM, generated
  RTL), it is a **required toolchain**, not a data file: read
  `../refs/firmware-builds.md` → Step 2 and record the missing compiler and
  remedy in the evidence grid.
- Inspect `.booley/config/hooks/post-setup.*` if present (project-specific
  sandbox setup); the bundled `data/docker/Dockerfile.*` recipes and
  `/booley-docs/SANDBOX.md` when considering image provisioning or the Linux
  x86-64 host-provisioned Vivado policy (floating FlexNet behavior is
  experimental until the paid-site evidence exists); representative
  RTL/testbench headers only as needed to identify source dirs, include dirs,
  top modules, packages, and testbench tops; and any existing `.core`,
  `tests.toml`, and `booley.toml`.

Keep the evidence as a Markdown table with columns `Topic`, `Evidence`,
`Chosen value`, `Source` (a `SETUP-PLAN.md` row, or this step's evidence);
carry the grid into the final report. Do not stop to have it approved — the
plan already was. Run any of the plan's execution-time checks that touch this
step's artifacts (target resolution, ingest smoke) as soon as the drafts
exist.

## Phase 2 — Draft config

If files exist, propose minimal diffs instead of wholesale rewrites.

### 2a. The `.core` (design-description)

Use the ownership decision recorded in plan row 2: modify/modernize the
appropriate native core (never a parallel adapter core), or author a tracked
project core at the Project Root or beside the RTL when none exists. In a native
core, touch only the Targets the plan selects; unrelated historical or board
Targets are not setup scope. If more than one native core is a credible owner,
stop and ask which should carry the new/modernized Target.

**Template:** `../CORE_TEMPLATE.yaml` (annotated shape; copy it into a real
`*.core` file — the template ships as `.yaml` only so `.core` discovery does
not pick it up).

Prefer one core with shared filesets and separate sim/lint/synth/fpga Targets.
Split into project-owned cores only for different ownership or generation
lifecycles, and only with at least two real adapters: extract every repeated
design file list into one dependency core (the reusable filesets and a `default`
Target that selects them), and have each adapter core declare a fileset with
`depend: [<dependency-vlnv>]` plus only its flow-specific testbench, wrapper,
constraint, or waiver files. Record each affected Target's resolved file order
before refactoring and compare it afterwards: FuseSoC emits dependency-core
files first, so do not split when the order cannot stay identical. YAML anchors
do not cross files. When refactoring an existing Project, preserve both parts of
every selectable Target's durable identity: the declaring core's VLNV and the
Target name.

Authoring rules:

- **Authoring basics** (`/booley-docs/TARGETS.md` → "Design description
  (`.core`)"). Tag every testbench fileset `tags: [tb]` (`booley doctor`
  hard-fails a sim target with an untagged TB); mark headers
  `is_include_file: true`; put defines (`paramtype: vlogdefine`) and `-G`
  parameters (`vlogparam`, with a literal `datatype`: no expression
  parameters; resolve one to a literal or a `vlogdefine` holding its text)
  in the `.core`, not on the CLI; and give vendored or
  example cores you do not want discovered a `FUSESOC_IGNORE` file.
- **Target names** are project-unique and follow `<axis>_<subject>` (`sim_`,
  `lint_`, `synth_`, `fpga_`, then a subject, coarse to fine: `sim_soc`,
  `synth_matmul_b8`); `/booley-docs/TARGETS.md` has the naming rules. Do not
  author a `default` target unless another `.core` `depend:`s on this one: it is
  FuseSoC's dependency-build fallback, never a selectable config.
- **Per-Target Flow families:** the `fpga` name axis is authoritative:
  `fpga_*` ⇒ `FPGA:{target}`. Its `flow_options.tool` selects the FPGA tool
  set: `vivado` or a missing `tool` means Vivado, and any other value is an
  `ERROR` (`flow: generic` still requires `tool`). An FPGA-axis Target builds
  only with that tool set, so it does not also carry sim/lint/synth inputs.
  Unprefixed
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
- **Reset and X checking (Verilator, HDL or Cocotb)**
  (`/booley-docs/FLOW-SIM.md` → "Reset and X checking"). Add
  `--x-assign, unique, --x-initial, unique` to `verilator_options` of every
  Verilator sim Target you write or adapt, and the `xinit` Test Variant of §2b;
  skip Icarus Targets. For an HDL testbench, check the Target's main first:
  `--main` and `--binary` qualify, and a Target's own C++ main (a `cppSource`
  file, no `--main`) qualifies only when it calls `commandArgs(argc, argv)`
  before constructing the model; otherwise add neither the options nor the
  Variant, and log a §3 deviation naming the file. A Cocotb+Verilator Target
  qualifies automatically.
- **Verilator 5 promotes warning classes to hard errors** that the RTL's own era
  never tripped (`%Error-ENUMVALUE` is the common one), on **lint** Targets as
  well as sim. Copy the class from the `%Error-<CLASS>` token into
  `--Wno-<CLASS>` in that Target's `verilator_options` (or waive it in a `.vlt`
  file declared with `file_type: vlt`), per Target, and note the waiver in
  AGENTS.md so a later reader knows it is an era gap, not a silenced real bug.
- **Lint Targets (row 11).** Author what row 11 recorded: a Verilator Target
  with `verilator_options: [-Wall]` and a Verible Target (suggested name
  `lint_<subject>_style`) with `flow: lint` + `flow_options: {tool: verible,
  booley: {doctor: [lint]}}` over the RTL fileset. Rules and waivers go in the
  Target's fileset as `file_type: veribleLintRules` / `veribleLintWaiver`; for
  upstream RTL the Project does not own, follow row 11's waiver and
  fileset-scope guidance. Never change existing Target shapes.
- **Lint warnings on the design never pause setup.** The Target works: it found
  something. Leave the RTL and the `.core` lint options as they are, log one
  line per Target and class in plan §3 (count, a few `file:line`, the report
  path), and carry on; the final summary reports them and the user decides
  there. This holds even when the plan's check expected a clean run. Only a
  `FAIL` or `ERROR` result needs work now. When the first Target marked
  `doctor: [lint]` has such warnings, set `[flows.lint].warnings_as_errors =
  false` now and log it in §3: deep Doctor needs that Target to exit 0, and the
  setting still reports every warning.
- **Synthesis inputs (SDC/XDC, memory timing surrogates, Tech Cell
  Replacement).** With synthesis enabled, follow `../refs/synth.md` → Step 2.
  Timing constraints are never authored here.
- **`fpga` Targets:** `../refs/commercial-eda.md` → Step 2.
- **Trace.** Icarus needs no wiring (cocotb on Icarus included): `booley flow
  sim --trace` adds Booley's `booley_vcd_dump` module from its own `refs/`, so
  do **not** add it to the design's fileset (a tracked `booley_vcd_dump.sv`
  would add a Booley file to the tracked sources). Verilator Targets get no dump
  module; one that owns its C++ `main()` (`cppSource`, `--exe`) needs
  `[flows.sim].trace_files` set to the file its tracer opens, relative to
  `run_cwd` (`/booley-docs/FLOW-SIM.md` → "Waveforms").

#### Editing a native `.core` in place

Required instead of authoring a parallel one when the repo already ships the
appropriate CAPI2 core. Modernize only selected Targets; leave unrelated
EDA-tool-API Targets intact. This has its own traps, and most only explode under
*real* fusesoc while Booley's cheap `.core` reader stays green. Re-validate
after **every** `.core` edit with the raw fusesoc check from the
repository-shape determinant in `0-plan.md` (the focused sandbox resolver
command). Reserve the full deep Doctor matrix for Step 4's final gate:

- Convert EDA-tool-API Targets (`default_tool:` + `tools:`) to the flow API
  (`flow:` + `flow_options:`): Booley falls back to the declared EDA-tool family
  but cannot tell whether a multi-purpose tool such as Verilator means sim or
  lint. The shape is in `../CORE_TEMPLATE.yaml`.
- `depend:` keys must be YAML **arrays**: an empty scalar `depend:` parses fine,
  then kills target resolution with a truncated fusesoc error.
- **Delete the `provider:` block** a published core carries
  (`provider: {name: github, …}`): fusesoc re-downloads the core on every local
  run and the sandbox egress proxy answers `403`, with an error naming neither
  the block nor the fix. The repo under setup **is** the source. Doctor rejects
  a configured in-tree core that keeps it.
- The yosys generic flow requires `arch:` (e.g. `arch: xilinx`) even when the
  value is meaningless for an ASIC run; dropping it fails only at resolution
  time.
- **Never invent CAPI2 keys.** Annotate with `tags:` (`tags: [vendored]`); an
  unknown key like `vendored: true` can invalidate the whole file under real
  fusesoc.
- The YAML-anchor idiom (`<<: *default_target` + a `filesets:` override)
  **replaces** the fileset list instead of merging it: list filesets explicitly
  in targets you author.

#### .core security rules

The generated config must pass Booley's structural `.core` validator (`booley
doctor` runs it). Author within these limits:

- **No `fpga` hooks.** A Target on the `fpga` axis must not declare `hooks:`
  (`../refs/commercial-eda.md` → Step 2).

#### Data files & built artifacts

*Static* data files the TB reads (`$readmemh` images, vector files) are
fileset entries with `file_type: user` and `copyto: <name-the-TB-opens>`,
staged into the build tree at that name.

- **Toolchain-built inputs are not vendored data.** If the TB input is the
  output of a compiler the project ships source for, do not commit the prebuilt
  binary: follow `../refs/firmware-builds.md` → Step 2.
- **Warning — vendored data files may be gitignored.** A static data file you
  legitimately vendor into a ported repo (e.g. a `*.bin` memory image the
  upstream ships) often matches the **upstream** repo's `.gitignore`.
  `git add` then silently does nothing, the file is never tracked, and the
  resolved build has no input — the sim fails downstream with a confusing
  error. Force-add it — `git add -f <file>` — and confirm it landed with
  `git ls-files <file>` (empty output means still untracked).

#### Default-on trace/log sinks (SETUP-25)

Many testbenches dump a waveform or log *by default* (an unconditional
`$dumpfile`/`$dumpvars`, a per-cycle `$fwrite`, a vendored tracer: Ibex's
`ibex_tracer` wrote 272MB **per run**, and a runaway once filled the disk). Grep
the TB for `$dumpfile`, `$dumpvars`, `$fopen`/`$fwrite`, and `trace`, and make
every such sink **default-off, opt-in via a plusarg**
(`if ($value$plusargs("trace=%d", en) && en) …`) so a plain pass/fail `sim`
writes nothing; Booley's `--trace` drives its own waveform. The per-run disk
budget (`[flows.sim].max_rundir_bytes`, default 5 GiB) only kills a runaway: a
default-off sink is the real fix.

#### Cocotb Targets

When plan row 4 is `cocotb` or `mixed`, author each Cocotb Target per
`../refs/cocotb.md` → Step 2 (the TB flavor is plan row 4: do not re-ask).

### 2b. `tests.toml` (verification-intent)

Per-Target test lists, an optional run-time selector, Test Variants, and
seeds. A **Test Run** is one Test Variant simulated with one seed, written
`test[+variant][@seed]`; every key below decides which Test Runs a Target can
run. Full rules: `/booley-docs/TESTS.md`.

**Template:** `../TESTS_TEMPLATE.toml`.

Setup adds only these:

- **Nonconforming test names.** When the repository's own test names break the
  naming rules (for example `axi+burst`), register a conforming name, map it to
  the native one in the testbench or a Pre-Sim Command, and record the mapping
  as a finding.
- **Seeds.** Write only what each sim Target needs: a `seed` template for a
  Verilator or Icarus HDL testbench only when it reads a seed argument of its
  own (an Icarus Target without one stays unseeded: say so in the plan);
  `default_seed` only when the repository's regression uses a fixed seed other
  than `1`; no `seed` on a Cocotb Target.
- **Variants.** Declare each argument or environment set of one test as a
  Variant under `[<target>.variants.<test>]` with one `default`: never one Test
  per set, and never the arguments in the Target.
- **The `xinit` Variant.** For each Target that got the x-init options (§2a),
  add `xinit = ["+verilator+rand+reset+2"]` to the Variants of its reset Test
  and its smoke Test (plan row 6) where you can identify them, otherwise of its
  first registered Test. A Test without Variants also gets `default = "plain"`
  and `plain = []`; a Test that already has Variants keeps its default and
  gains `xinit`. Add no all-ones Variant. See `/booley-docs/FLOW-SIM.md` →
  "Reset and X checking".

### 2c. The slimmed `booley.toml` (execution policy)

**Template:** `../BOOLEY_TEMPLATE.toml`.

What goes here:

- **Agent backend — preserve row 19 exactly.** Carry a recorded `auth` value
  forward unchanged; when it is missing, write only the value settled during
  planning, and no other `[agent]` key. Keep an existing `[agent.git]` identity
  unchanged.
- **Flow and Specialist availability — exactly what the plan decided.**
  `[flows.<name>].enabled = false` for an explicit Flow opt-out,
  `[specialists.<name>].enabled = false` for a Specialist; everything installed
  is otherwise discovered (`/booley-docs/CONFIG.md` → "Flow and Specialist
  availability").
- **First-run Flows start disabled** (`enabled = false`) for `sim`,
  `lint`, and `synth` unless the user explicitly asks
  to wire a flow now. Every Flow command runs in the Sandbox; the EDA
  tool (verilator/iverilog/yosys/vivado) lives in the `.core` Target's
  `flow_options.tool`. Host-provisioned Vivado is requested separately with
  `[eda.vivado]` and requires an exact Project Grant.
- **Every Flow call names its Target explicitly.** Select Doctor's matrix in
  each `.core` Target with `flow_options.booley.doctor: [sim, lint, synth,
  fpga]`. An enabled Flow with no marked Doctor Target fails plain Doctor: mark
  one or set `enabled = false`. Targets omitted from the list stay available for
  explicit calls. FPGA is optional: with neither `[flows.fpga]` nor a marked
  Target, plain Doctor reports that axis as not applicable.
- **Memory Budget.** `[sandbox].memory` is the one limit Booley admits EDA Jobs
  against, and Step 4 sizes it (calibration: `../refs/synth.md` → Step 4). Never
  write the removed `[jobs]` keys `heavy_memory`, `max_heavy`, `max_light` or
  `queue_max`: `booley.toml` refuses them.
- **Author the Simulation fail-path self-test now, before Step 4**, so Step 4
  does not discover it was omitted. Simulation needs a deliberately bad fixture
  that the Flow grades as a design failure (Doctor infers the known-good case
  from the Flow's first Doctor Target; Lint needs none). Mirror replacement
  build-tree files beneath `.booley/config/selftest/sim/bad-overlay/` (Project
  input: commit it with the Booley Directory). Every overlay file must match an
  existing staged file in the Target's resolved FuseSoC build tree (an unmatched
  path fails staging): use the `copyto` destination for scaffold or `copyto`
  entries (for example, `<name>.sv`), or `src/<sanitized_core>/<path>` for
  `.core` entries without `copyto`, where `<path>` is relative to the `.core`
  file's directory and `<sanitized_core>` is the 4-part
  `vendor:library:name:version` (an omitted version is `0`) with the leading `:`
  stripped and the remaining `:` replaced by `_`, interior empty components kept
  (`acme:ip:demo:1.0` → `acme_ip_demo_1.0`, `acme:ip:demo` → `acme_ip_demo_0`,
  `acme::demo:1.0` → `acme__demo_1.0`, `::my_ip:0` → `my_ip_0`); when unsure,
  check a scratch `fusesoc run --setup --build-root <scratch-dir>` tree. The
  overlay must build and then fail the selected smoke Test behaviorally (a
  compile-only failure, timeout, or crash is insufficient). Doctor applies it
  only to its bad run, so do not leak it through a `pre_run_commands` branch.
  Step 4 consumes this fixture.
- **Sentinels** (SV Targets; plan row 5): make a run's verdict legible, either
  the TB emits `[SIM_RESULT] PASSED`/`FAILED` or `[flows.sim].pass_sentinels` /
  `fail_sentinels` carry the TB's own wording, fail-dominant as row 5 recorded
  (with the input/setup-error wording). Keep upstream or vendored testbenches
  unchanged when a project-owned adapter, wrapper, or monitor can expose their
  verdict. Prove the set with the deliberate fail-path run below (delete an
  input, expect FAIL). Cocotb Targets are exempt.
- **Per-test non-RTL build steps** (plan row 6):
  `[flows.sim].pre_run_commands`, per `../refs/firmware-builds.md` → Step 2.

### 2d. metrics.toml (row 6a)

`booley init` writes `.booley/config/metrics.toml` with the default bounds and
no table. With row 6a `later` or `pre-set`, do not edit it. With `now`, after
the `.core` files and `tests.toml` are written, run `booley cheat --metrics` and
copy the `[<target>.sim]` header, spelled exactly as listed (never derived from
the `tests.toml` key), of every Target with at least one registered Test; add
each as an empty table below the defaults unless the file already declares it,
and no other table or key. A Target the listing marks as unreachable gets no
table and one §3 deviation line. Then run `booley measure --validate` and expect
`N tables`, each with the defaults' bound count. If `metrics.toml` is missing,
record a deviation and have the host re-run `booley init`; do not author the
defaults by hand.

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
run this Step alone, run `booley init` on the host afterward (a
hand-written Sandbox runs it in place).

**Inputs.** Read the existing canonical file and any Project Root `AGENTS.md`
(migrate its content), `README.md`, the Project's glossary map and glossaries,
`.booley/config/booley.toml`, the `.core` files, and `tests.toml`; list
top-level directory names only when docs or config mention source or spec
roots. Do not read RTL, testbench, or test contents by default.

**Template bullets.** Follow the template's two sections. Keep its worktree
bullet verbatim (omit it only when worktree guidance is irrelevant), the
`booley_status` bullet, and the two Sandbox bullets ("Inside the Sandbox…" and
"If `booley_status` is absent…"); Doctor warns if the "Inside the Sandbox"
bullet goes missing. Keep the RISC-V reference-docs bullet only when
`booley.toml` selects `booley-sandbox-riscv`. Add the Metric-Driven Development
bullet verbatim unless the file already contains `booley cheat --metrics`, and
the Booley docs bullet verbatim unless it already contains
`booley.dev/llms.txt`, for every row 15 fate that leaves a canonical file.

**Content.** Only concrete, durable facts that change RTL work, in Booley's
canonical terms. Gotchas come from an existing instruction file or the user's
row 15 answers, never from the README, sources, or config. Omit repo maps,
`booley init` or setup instructions, raw simulator command guesses, Developer
Agent lifecycle instructions, generic advice, duplicated README material, and
Booley internals. Fill what is confident, omit the rest, and report the
omissions.

**Writing.** Apply the fate row 15 decided for an existing canonical file
(merge, overwrite, or leave) and show what is kept, removed, or added; for a new
file, show all of it. The plan approval covers the write; an existing file with
no decided fate is a plan gap, so stop and ask (deviation rule). Report whether
the file was created, merged, overwritten, or left unchanged, and whether a
Project Root `AGENTS.md` is a tracked copy rather than a generated link.

### Presenting the draft

Per the **onboarding voice** (`SKILL.md`), before showing the proposed config
give a concise plain-English setup summary: restate (don't re-derive) the three
artifacts and why the first-run Flow and Specialist opt-outs start disabled,
then cover the project-specific bits. The standard Sandbox Image likely
provides FuseSoC, Verilator, Icarus Verilog, Yosys/ABC, sv2v, bwave, Make,
GCC/G++, Python, Node.js, and npm (EDA versions:
`/booley-docs/SUPPORTED-EDA-TOOLS.md`); project extras (RISC-V GCC
toolchains, `srec_cat`, firmware SDKs, a Rust toolchain) still need evidence or
user confirmation, `booley doctor` can verify the actual image, and licensed
EDA exists only through a built-in provisioning policy, not an environment
module. Say whether
`.booley/config/hooks/post-setup.*` exists or should be proposed later, whether
`[sandbox].image` is needed because the project depends on EDA tools that must
be installed before any sandbox command starts, and **which decisions came from
evidence** (the files or directories that justify project name, filesets,
include dirs, top modules, targets, parameters, defines, and test lists).

## Phase 3 — Validate drafts

Before writing, parse the `.core` as YAML and `tests.toml`/`booley.toml` as TOML
and confirm the referenced source and include files exist, then:

- Run `booley doctor`: its "FuseSoC .core checks" phase audits the testbench
  tags, unique target names, literal parameter datatypes, `fpga` hooks,
  `select` templates, and the `tests.toml` lines (each sim Target seeded through
  the mechanism you intended, or unseeded for the reason you recorded). While
  iterating on a changed Target, use the raw fusesoc check from `0-plan.md`'s
  repository-shape determinant; Step 4 owns the final deep gate.
- Where practical, run each Booley Flow in the sandbox against a resolved Target
  (`booley flow <name> --quiet …`) and prove the fail path with a deliberate
  mutation: a passing-only check is not evidence the Flow can detect a
  regression. Step 4 formalizes this as the per-Flow fail-path self-test.
  **These quiet runs can take minutes**: start them detached and poll them per
  SKILL.md → "Waiting on long runs". This is also where plan row 6's smoke pin
  is re-pinned from measured timings (a minor deviation, logged in §3).
- Report validation failures as blockers or explicit low-confidence
  assumptions.

## Phase 4 — Write, validate, and report

Once the drafts validate, write the files (the plan approval in Step 0 covers
the writes; there is no per-file gate), re-read them from disk, run
`booley doctor` again when practical, then present a review artifact (not a
question): the exact content of new files (unified diffs for existing ones) with
a beginner-readable summary of each; a decision log tying each non-obvious value
to its `SETUP-PLAN.md` row or this step's evidence (anything tied to neither is
a deviation, logged in §3), with `metrics.toml` tied to row 6a; and a note that
a Flow left disabled (`enabled = false`) is expected at this stage.

Do not put `[developer]` or `[jobs].max_tickets` in the Project configuration:
Doctor treats them as ignored settings with delete fixes.
