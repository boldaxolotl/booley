<!-- Template for .booley/common/SETUP-PLAN.md — written by the booley-setup
     skill's Step 0 (plan phase). Copy, fill, and delete these comments;
     uncomment a triggered block only when its trigger holds.
     Statuses: draft → approved | auto-approved → executing → complete. -->

# Booley Setup Plan — <project name>

- **Status:** draft
- **Date:** <DD MMM YYYY>
- **Mode:** interactive | unattended
- **Report:** true | false
- **Repo:** <path or URL, commit at plan time>

## 1. Feasibility

| Flow | Verdict | Provisioning | Why |
| --- | --- | --- | --- |
| sim | Green/Yellow/Red | image \| host-provisioned \| — | <one line> |
| lint | | | |
| synth | | | |
| fpga | | | |

<!-- Determinant evidence: one short bullet per determinant that mattered
     (HDL language incl. any VHDL twin, EDA tools in repo, TB style/sentinel
     wording, toplevel port shape — interface vs packed-struct, compiled
     artifacts/toolchains, repo shape, scale, encrypted/PDK, licenses,
     and Tech Cell Replacement's Flow-supplied physical-library family,
     Liberty/LEF inputs, reachable inventory, and Target coverage).
     Cite file paths. Skip determinants with nothing to say. -->

- **<determinant>:** <finding> (<evidence path>)

## 2. Decision sheet

| # | Decision | What it decides | Internal key | Value | Resolution | Confidence | Evidence / why | Open question |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | Which flows should Booley run for you (simulation, lint, synthesis, FPGA build)? | Select the Booley Flows and a build Target for each flow so only intended work runs. | Flows: enabled + Target per flow |  |  |  |  |  |
| 2 | Where do Booley's build descriptions (`.core` files) live, and what are the build configurations called? | Choose who owns each build description and its Target names. | `.core` ownership/placement strategy & target names |  |  |  |  |  |
| 3 | Which module is the top of the design? Does it need a flat-port wrapper? | Select the entry module for each flow and adapt interface ports when the simulator needs flat signals. | Toplevel(s); flat-port wrapper? |  |  |  |  |  |
| 4 | Are your testbenches SystemVerilog, cocotb (Python), or both? | Choose how tests run and how their results are read; this controls the build and test layout. | Testbench flavor (sv/cocotb/mixed) |  |  |  |  |  |
| 5 | Which log lines mean pass, fail, timeout, or bad input? | Recognize test outcomes without false passes; failure wins ties, and cocotb uses its result file. | Pass/fail/timeout/input-error sentinels (fail wins ties) |  |  |  |  |  |
| 6 | Which tests exist, and which quick one proves the setup works? | Register the test list and a provisional smoke test, then measure the fastest useful check. | Test list + smoke test (provisional until timed) |  |  |  |  |  |
| 7 | Which container image holds your EDA tools? | Select the Sandbox image containing the EDA tools and dependencies needed to build and run the design. | Sandbox image |  |  |  |  |  |
| 19 | Which account pays for the AI agents? | Preserve a recorded billing policy; ask only when it is missing. | Agent backend: preserve a recorded `[agent] auth`; ask only for a missing value |  |  |  |  |  |

### Defaults accepted

- **6a · Enable metrics now or later?** (Target Metrics: `now` or `later`
  (recommended)): <value> · <resolution> · <confidence> · <evidence>
- **9 · Which third-party code should Booley leave untouched?** (Vendored-core
  quarantine): <value> · <resolution> · <confidence> · <evidence>
- **11 · Which lint checks should run?** (Lint Targets: Verilator `-Wall` +
  Verible style (default both; record each declined Target)): <value> ·
  <resolution> · <confidence> · <evidence>
- **12 · Should a quick build-without-running check (Elaboration Check) run?**
  (Elaboration Check / standalone need): <value> · <resolution> · <confidence> ·
  <evidence>
- **13 · How long can a flow run, and how much memory does the heaviest
  synthesis need?** (Timeouts, heaviest synth calibration Target, & sandbox
  memory): <value> · <resolution> · <confidence> · <evidence>
- **15 · Do you want an `AGENTS.md` guide for Developer Agents working on this
  repo?** (AGENTS.md (wanted? merge fate; gotchas)): <value> · <resolution> ·
  <confidence> · <evidence>
- **17 · Turn off any Specialist (AI reviewer, coverage analyst) from the
  start?** (Specialists explicitly disabled from the start (reviewer, …)):
  <value> · <resolution> · <confidence> · <evidence>
- **18 · Cross-check Booley's results against your existing scripts (parity
  check)?** (Parity check (optional): native EDA-tool match per phase → tier,
  else `none`): <value> · <resolution> · <confidence> · <evidence>

<!-- Triggered by: synthesis (row 1 enables `synth` or `fpga`). Add these
     rows to the decision table (rows 1-7 and 19); row 13's synthesis
     calibration stays in its "Defaults accepted" line.

| 10 | Where do your timing constraints (SDC/XDC) come from? | Reuse an upstream or user-supplied constraint file; a missing file blocks the affected build. | Constraints (SDC/XDC): upstream path or user-supplied file; never authored by a Developer Agent (a missing file blocks the Target) |  |  |  |  |  |
| 10a | How should memories be handled in synthesis? | Classify every reachable memory and its implementation, replacement seam, timing behavior, and evidence before synthesis. | Memory implementation: every synthesis-reachable candidate, evidence, disposition, replacement seam, timing shape, and confidence |  |  |  |  |  |
| 23 | Swap generic cells for your foundry library's cells (Tech Cell Replacement)? | Record one shared mapping and evidence for all synthesis builds. | Tech Cell Replacement: one Project-wide mapping shared by enabled synthesis Targets |  |  |  |  |  |

     Then add the Tech Cell Replacement subsection below. A cell-name list
     alone is not a decision or validation record. Fill it per `refs/synth.md`;
     keep one authoritative mapping here, and let Targets reference its
     sources and record only their covered subset.

### Tech Cell Replacement

#### Flow/library and authoritative location

- **Synthesis Flow:** <selected Flow and evidence of its physical-library family>
- **Liberty input:** <path and verification evidence>
- **LEF input (physical mode):** <path and verification evidence, or N/A>
- **Authoritative Project-owned replacement location:** <one tracked Project
  path>

#### Project inventory

| Finding | Category | Defining file | Hierarchy/dependency core | Governing define/parameter | Applicable Targets | Active or repository-only | Remainder / notes |
| --- | --- | --- | --- | --- | --- | --- | --- |
| <finding> | documented technology-integration seam \| direct library-cell instantiation \| behavioral primitive intended for inference or replacement \| existing synthesis-time binding or post-inference mapping \| other library-dependent cell use requiring review | | | | | | |

#### Per-Target coverage matrix

| Synthesis Target | Hierarchy/dependency-core provenance | Mapping entries used | Reached sources/includes/generated inputs | Unhandled discovered findings | Coverage evidence |
| --- | --- | --- | --- | --- | --- |
| <Target> | <top and embedded cores> | <entry IDs> | <paths> | <none or entry IDs> | <check/result> |

#### Replacement table and semantic decisions

| Entry | RTL intent | Library cell | Mechanism | Authoritative source location | Frontend definition | Semantic evidence | Required validation layers |
| --- | --- | --- | --- | --- | --- | --- | --- |
| <ID> | <intent> | <cell> | preserve direct instantiation \| technology-integration seam \| adapter module \| library-cell model/declaration \| existing post-inference mapping under migration | <path> | <exactly one compatible source> | <docs/RTL/model/Liberty/LEF or focused probe> | semantic; frontend; mapped-netlist; physical-link; CDC/synchronizer (when applicable) |

#### Approved Project-owned inputs

- <adapter module, hook, cell model/declaration, fileset, or other approved input>

#### Incomplete/Yellow Targets and open questions

- <Target, missing mechanism or unresolved decision, and why it is Yellow>

#### Execution-time checks

- [ ] Semantic behavior: <polarity, enable/scan, reset, transparency/stage,
      output sense, and power-pin checks for each applicable entry>
- [ ] Frontend: <elaborate every enabled synthesis Target and prove one
      compatible definition with no competing module definition>
- [ ] Mapped netlist: <expected physical cell types/counts, disappearance or
      accounting of replaced forms, compared with the coverage matrix>
- [ ] Physical link: <for physical Targets, OpenROAD resolves every master
      from the Flow-supplied LEF/Liberty inputs>
- [ ] CDC/synchronizer (when applicable): <stage count, reset, preservation or
      `dont_touch`, timing exceptions, and characterized metastability support>
-->

<!-- Triggered by: commercial EDA (a build script, Makefile, CI job or TCL
     file names `vivado`, `synth_design` or `synth_ip`, a `.core` Target's
     `tool` is `vivado`, Part A finds another commercial-EDA flow by hand, or
     row 1 enables `fpga`).
     Add this row to the decision table.

| 14 | Which licensed commercial EDA tools may Booley use, and with whose license approval? | Record the approved installation, License Profile, and Project Grant so licensed EDA use has explicit authority. | Commercial EDA provisioning and grant |  |  |  |  |  |
-->

<!-- Triggered by: built inputs (a test input is built from source, staged
     data, or firmware the testbench loads). Add this row to the decision
     table.

| 8 | Which data files or prebuilt artifacts do tests need? | Make vectors and firmware available reproducibly so missing inputs cannot masquerade as a design failure. | Data files / built artifacts |  |  |  |  |  |
-->

<!-- Repo-specific rows: continue numbering from 24 (git submodules, generator
     steps, env-var-parameterized TBs, scope exclusions such as a VHDL twin, …).
     The standard list is the floor, not the ceiling. Each added row also needs
     a plain label, an explanation, and an internal key.
     Resolution and Confidence columns, the three-group split of §2, and
     per-item resolution: `steps/0-plan.md`, "How a row resolves" and Part D.
     Rows 17/19 are never evidence-forced. Rows 6a, 9, 11, 12, 13, 15, 17 and
     18 are defaults-block rows listed under "Defaults accepted", not grill
     rows. -->

### Execution-time checks

<!-- Verifications that need the Sandbox and therefore run during Steps 2 and 4.
     A failed check that contradicts a decision triggers the stop-and-ask
     deviation rule. -->

- [ ] <check — e.g. `fusesoc --cores-root <dir> run --setup --work-root "$(mktemp -d)" --target <target> <vlnv>`
      (raw fusesoc, for in-tree cores only: `--cores-root` before `run`,
      no `<vlnv>#<target>` form)>
- [ ] <check — e.g. time each smoke candidate and re-pin row 6 to the measured fastest>
- [ ] <check — e.g. a synthesis check from `refs/synth.md`, or the project's
  exact `-march` flags from `refs/firmware-builds.md`>

## 3. Approval & deviations

- **Approval:** <pending | approved by user DD MMM YYYY | auto-approved (unattended)>

### Deviation log

<!-- Appended by execution steps. Minor deviations: one line each. A
     plan-invalidating contradiction stops execution instead — it lands here
     only together with the user's new decision. -->

| Step | What contradicted the plan | How it was settled |
| --- | --- | --- |
| | | |

### Execution status

<!-- One status per execution Step, `pending | done | skipped`. A Step records
     `done` when it finishes; Step 1 records `skipped` when the plan keeps the
     base image, and Step 5 when row 18 is `none`. A resume starts at the first
     `pending` Step; a pending Step 4 may add `resume at item <N>`.
     Report mode (`Report: true`) adds these lines:
     `- **Step 6 status:** pending`, `- **Run ID:** <id>`,
     `- **Scratch root:** <path>`, `- **Final disposition:** <unset>`. -->

- **Step 1 status:** pending
- **Step 2 status:** pending
- **Step 4 status:** pending
- **Step 5 status:** pending
