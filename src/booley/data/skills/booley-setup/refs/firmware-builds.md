# Firmware and other source-built inputs (booley-setup reference)

Load this when a simulation input is built from source (CPU firmware, a
`$readmemh` image, generated RTL), or a Test needs a non-RTL build step before
it runs. It extends `steps/0-plan.md` (compiled software artifacts, row 6) and
`steps/2-project-config.md` (data files, Pre-Sim Commands).

## Ship the toolchain, not the artifact

A frozen `firmware.hex` hides the real dependency and rots on the first source
change. Bake the toolchain into the project sandbox image and build the artifact
on demand inside the sandbox: a project `Dockerfile` plus a `post-setup` hook
for per-checkout steps, `[flows.sim].pre_run_commands` for per-test builds. The
worked example below and Step 2's data-files guidance give the mechanics.

## Step 0: compiled software artifacts

**Compiled software artifacts.** When the detection tell-tales in
`steps/0-plan.md` hit, this is a **required toolchain**, not a data file — plan
to bake it into the sandbox image and build the artifact on demand (see the
worked example below), never to vendor a prebuilt blob. And don't stop at "a
RISC-V toolchain exists in the image" — plan an execution-time check of the
project's exact compile flags against the sandbox compiler, because vendor
`-march` strings are a classic trap: the sandbox GCC rejects a vendor ISA string
such as `rv64imafdcxtheadc` (OpenC910), which only the vendor's own toolchain,
built into a project image, accepts.

**Row 6: Pre-Sim Commands shape.** **Does any test need a non-RTL build step
before it can run** (per-case firmware compile, vector staging)? — use repo
evidence or the defaults block; ask when the build recipe is unresolved. If yes,
the command lines become `[flows.sim].pre_run_commands` and the toolchain they
need goes into the sandbox image (row 7). Two shape constraints to plan against,
both from `/booley-docs/FLOW-SIM.md`: `pre_run_commands` and `run_cwd` live
under `[flows.sim]` and are therefore **global to the Flow — one value shared by
every sim Target**, not per-Target knobs. Per-Target behavior has to come from
*inside* the commands, branching on the exported `$BOOLEY_TARGET` (also
`$BOOLEY_TEST_NAME`, `$BOOLEY_TEST_NAMES`, `$BOOLEY_RUN_CWD`). And `run_cwd` is
one directory for all sim Targets, relative to the Project Root — if two Targets
need different input dirs, the commands stage into the one `run_cwd`, they do
not each get their own. (The commands themselves run from the **Project Root**,
not from `run_cwd`, and nothing auto-creates directories — a staging script
`mkdir -p`s its own target dir or `cd "$BOOLEY_RUN_CWD"` first.)

## Appendix — worked example: a RISC-V CPU core's boot software

CPU cores are the hardest case, so here is the full pattern (from the lowRISC
Ibex port). The testbench boots a compiled program, so the sandbox image needs
the cross-toolchain and a hook that builds the firmware: *ship the toolchain,
not the frozen artifact*. In plan terms: checklist row 7 picks the image,
row 8 picks build-on-demand, and the execution-time checks list carries the
compile-flag probe.

1. **Toolchain layer.** For RISC-V cores (ibex, picorv32, biriscv, …) there is
   a ready-made **`booley-sandbox-riscv`** image (base sandbox plus a multilib
   RISC-V GNU toolchain, `srec_cat`, Spike, and the offline spec set). Point
   the project at it with the normal image selector:

   ```toml
   # .booley/config/booley.toml
   [sandbox]
   image = "booley-sandbox-riscv"
   ```

   For the image contents, how to pull or build it, and how to layer extra EDA
   tools on top with `# booley:keep` (needed when a repo like ibex also bakes
   Python deps), see `/booley-docs/SANDBOX.md` → "Custom sandbox image" (its
   "With the RISC-V image" callout).

2. **Post-setup hook**: build the firmware on demand instead of committing a
   `.hex`. The hook runs inside the Sandbox in each prepared worktree and in
   the main checkout when `booley session up` starts the Sandbox; point it at
   the repo's software build (Ibex's is a Make target):

   ```bash
   # .booley/config/hooks/post-setup.sh — the riscv toolchain is on PATH
   make -C <path/to/sw-build-dir> ARCH=rv32imc_zicsr   # e.g. Ibex's coremark make target
   ```

   The explicit `_zicsr` is not cosmetic — the sandbox GCC won't assemble an
   older project's default `-march=rv32imc` without it: GCC moved the CSR
   instructions out of the base ISA.

   Keep the hook thin — have it call a **tracked** script in the repo
   (`booley/build_firmware.sh`) rather than holding the build recipe itself,
   so the recipe lives with the sources it builds. The hook is Project
   configuration: commit `.booley/config/hooks/` with the rest of the Booley
   Directory. A hook file Git does not track yet still reaches a new worktree
   through its Snapshot, where Git shows it as untracked.

   Then reference the built ELF/`.vmem` from the Target (a `.core` `files:`
   entry) or the sim's runtime selector. Doctor (Step 4) warns if a referenced
   firmware file is present on disk but untracked, or if a committed artifact
   looks built from in-repo source; both nudge you toward this build-on-demand
   pattern.

## Step 2: toolchain-built inputs and Pre-Sim Commands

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

- **Confirm the software-build dependency the plan flagged (row 8).** If a
  sim input is *compiled from repo source* (CPU-core firmware, a `$readmemh`
  ROM, generated RTL — tell-tales: `$readmemh`/`$readmemb` in the TB; a
  `firmware/`/`sw/`/`fw/`/`tests/` dir of `.c`/`.S`/`.asm`; a `Makefile`
  emitting `.hex`/`.mem`/`.bin`; a `riscv*-`/`arm-none-eabi-` prefix), it is
  a **required toolchain**, not a data file: record the missing compiler and
  remedy in the evidence grid (bake the toolchain into a project image +
  rebuild on demand — see "Data files & built artifacts" in
  `../steps/2-project-config.md`). **Never**
  compile it once and vendor the prebuilt blob.

**Per-Variant staging.**
Pre-Sim Commands that stage a different input per Variant or seed read
  `BOOLEY_TEST_VARIANT`, `BOOLEY_TEST_SEED` and `BOOLEY_TEST_RUN_NAME`;
  `BOOLEY_TEST_NAME` stays the bare Test name.

**Pre-Sim Commands.**
- **Per-test non-RTL build steps** (the plan's row 6): declare them as
  `[flows.sim].pre_run_commands` — shell lines run inside the Sandbox
  before each sim run, under the `BOOLEY_*` env contract
  (`BOOLEY_TEST_NAME`, `BOOLEY_RUN_CWD`, …). Pair with `run_cwd` when the TB
  reads fixed-name inputs (e.g. `$readmemh("inst.pat")`) from a specific dir,
  and bake the toolchain the commands need into the project image.
