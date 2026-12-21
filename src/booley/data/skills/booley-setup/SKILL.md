---
name: booley-setup
description: Perform design-aware Project Setup after Host Bootstrap and Project Initialization — plan first (feasibility + decision grill → SETUP-PLAN.md, Step 0), then execute gate-free (config and AGENTS.md in Step 2, doctor audit in Step 4). Phase-detects from the plan file; also runs a single step on request, or `new` for a from-scratch (`init --scaffold`) project with a lightweight grill. Post-gate Step 5 optionally cross-checks Booley's results against the repo's native build system; `--report` adds Step 6, which reports findings.
---

# Booley setup (plan → execute, Steps 0–6, + optional parity)

This skill owns Booley setup from **Step 0 (plan)** through the **Step 4
gate**, plus an **optional post-gate Step 5 (parity)** for projects that want
their Booley results cross-checked against the repo's native build system, and
**Step 6 (findings)** in [report mode](#report-mode). Step numbers skip 3.
The parts outside it are installation and Host Bootstrap in
the install guide at https://booley.dev/docs/install/ (host doc, not shipped),
followed by Project Initialization with `booley init` in SETUP.md (host doc,
not shipped). Host
Bootstrap deploys this skill; Project Initialization prepares the Project
before this design-aware work begins.

The model is **plan-first**: Step 0 gathers feasibility evidence and every
decision the later steps need, refines them in a grilling session, and writes
them to `.booley/common/SETUP-PLAN.md` for approval. Execution then runs
**gate-free** — no step stops to ask about anything the plan already decided.
In unattended mode the plan file replaces the approval conversation entirely
(see `steps/0-plan.md`).

**Audience — humans and Claude Code or Codex sessions.** A human can read the `steps/` files and
work through them by hand. Or invoke the skill **from the host** and let the
session drive: it plans, stops once for plan approval, and executes the rest
without interruption.

## The steps

| # | Step | Where | Always? | File |
| --- | --- | --- | --- | --- |
| 0 | **Plan** — feasibility + decision grill → `SETUP-PLAN.md`. | host | yes (lightweight in `new` mode) | `steps/0-plan.md` |
| 1 | **Environment** — planned image + `booley init` re-run. | host | only if the plan changes the sandbox image | (execution phase, below) |
| 2 | **Project config** — `.core`, `tests.toml`, `booley.toml`, `AGENTS.md`. | container; validate via `booley doctor` | yes | `steps/2-project-config.md` |
| 4 | **Doctor** — final audit; resolve every failure and warning, then the deep gate. | container terminal (+ one host visit) | yes | `steps/4-doctor.md` |
| 5 | **Parity** — diff Booley vs the repo's native flow, where EDA tools match. | container | no (only if plan row 18 ≠ `none`) | `steps/5-parity.md` |
| 6 | **Findings** — triage notes, write `SETUP-REPORT.md`, optional `/booley-feedback` draft. | container | only with `--report` | `steps/6-findings.md` |

Step 4 is the gate: setup is not complete until the final
`booley doctor --deep` and `booley host doctor` both exit 0 **and report zero
active (unwaived) warnings**. A deliberate project constraint may use a
reviewed `.booley/config/doctor-waivers.toml` entry following Step 4's rules;
an ignored warning may not. **Steps 5–6 are post-gate** — Step 5 validates the
finished setup against the native build system, and Step 6 reports on the run.
These steps do not block the gate (see `steps/5-parity.md`,
`steps/6-findings.md`).

## The plan file

`SETUP-PLAN.md` (template: `SETUP_PLAN_TEMPLATE.md`, written to
`.booley/common/`) is the skill's single state file; every section below
refers to its parts:

- **`status:`** — `draft` → `approved` | `auto-approved` → `executing` →
  `complete`. Drives phase detection.
- **`Report:`** — `true` in [report mode](#report-mode), else `false`; a
  plan without the field reads as `false`.
- **§1 Feasibility** — the per-flow verdict table plus determinant evidence.
- **§2 Decision sheet** — numbered decision rows
  (row 7 is the sandbox image), each with a plain-English label,
  explanation, internal key, value,
  **resolution mode**, confidence, and evidence (resolution and
  confidence are separate columns — see `steps/0-plan.md`, "How a row
  resolves") — followed by the **execution-time checks** list: planned
  verifications that need the sandbox, run by Steps 2 and 4 as they are
  reached.
- **§3 Approval & deviations** — the approval record, the deviation log that
  execution appends to, and a status list (`pending | done | skipped`) for the
  execution Steps.

## Invocation and phase detection

Read `$ARGUMENTS`, then `.booley/common/SETUP-PLAN.md` (if present) to find
where setup stands. `$ARGUMENTS` may carry `--report`, alone or with `new`;
strip it first, then read what is left. `--report` sets `Report: true` (Step 0
writes it, or update the existing plan); without `--report` the recorded value
stays, so the in-container resume stays in report mode.

- **Empty `$ARGUMENTS`** → phase-detect from the plan's `status`:
  - **No plan file, or `draft`** → run **Step 0 (plan)** — `steps/0-plan.md`.
    Runs on the host; if you find yourself in-container, planning still works,
    but host authority, installation registration, and Project Grant evidence
    must be confirmed by the user instead.
  - **`approved` or `auto-approved`** → set `status: executing` and run the
    **execution phase** (below).
  - **`executing`** → resume execution at the first Step whose §3 status is
    `pending`; with none pending, finish the remaining execution items. A plan
    from an older version also lists numbers 3 and 7: a pending 3 means Step
    2's [`AGENTS.md` section](steps/2-project-config.md#2e-agentsmd-row-15),
    and 7 is ignored.
  - **`complete`** → nothing to do; tell the user and offer the step selector
    for re-runs. With `--report` on a `Report: false` plan, run Step 6 and
    then cleanup.
- **`new`** (or `greenfield`) → **greenfield mode** for a from-scratch
  project — read `steps/new-greenfield.md` and follow it. It starts on the
  **host** after plain `booley init`: the skill asks the design choices and
  runs `booley init --scaffold` itself, then hands into the container for the
  shared steps.
- **A step selector** (`0`, `1`, `2`, `4`, `5`, `6`, or a name like `plan`,
  `project-config`, `doctor`, `parity`, `findings`) → run **only that step**,
  then stop. Selecting Step 6 turns report mode on. Use this to re-run or
  resume one step. If `SETUP-PLAN.md` exists, the step consumes it as usual;
  if not, ask the user for just the decisions that step needs —
  do not force a full plan for a one-step re-run.

## Host or container?

Steps 0–1 run on the **host** — the plan is written before anything runs in
the Sandbox. Greenfield mode's grill and `booley init --scaffold` are host
steps too. Steps 2 and 4 run **inside the Sandbox** (Step 4 also has one host
visit), normally in a T3 Code thread
on the main checkout (item 3 of the
[execution phase](#execution-phase-after-an-approved-plan) gets there). There,
each step edits files in the
worktree and runs the `booley` CLI in a container terminal; the sandbox
toolchain ships in the container, so EDA-tool probes and smoke checks run directly
(`verilator --version`, or `booley flow <name> --quiet …` — runs any Booley Flow, passing
the rest of the line to it verbatim). `booley dashboard` and
`booley doctor` are container commands here. Use `--quiet` for captured Flow
reproduction output: direct shell calls otherwise add live stderr progress and
an observation transcript. Human live-output options are documented in
`/booley-docs/FLOW_REFERENCE.md` → “Live progress and logs”.

The Sandbox ships offline copies of the user docs cited here at `/booley-docs/`;
that path does not exist on the host, where you read the same pages matching the
installed version: the GitHub release tag `v<booley --version>`, folder `docs/user/`.
The docs site (https://booley.dev/docs/, one page per doc name) shows the latest
release, so use it only when its version equals the installed one.

The CLIs fail fast on the wrong side, each naming the fix: `booley init`
refuses inside a Booley-issued Sandbox (a hand-written Sandbox runs Project
Initialization only); the workflow CLI (`booley dashboard`, `bwave`) refuses
on the host. To check explicitly: `/.dockerenv` exists only in the container.
`SETUP-PLAN.md` carries the full context across the boundary — a fresh
in-container session just re-invokes this skill and phase detection resumes
execution.

## Running a step

1. Read the step file under `steps/` (numbered `0-…` … `6-…`). (Step 1 has no
   `steps/` file — it is described in the execution phase below.)
2. **Delegate the step's work to a sub-agent** (Task MCP tool) whenever the step
   is more than a couple of commands — config authoring and the doctor
   fix-loop are both good candidates. Give the sub-agent the step file to
   follow **plus the approved `SETUP-PLAN.md`** — it holds every decision the
   step consumes. The rules a sub-agent must inherit are the **deviation
   rule**, the **onboarding voice**, and **"Waiting on long runs"** (all below);
   a stop-and-ask always surfaces through the Developer Agent, never inside the
   sub-agent. Say the waiting rule out loud in the sub-agent's brief — a
   delegated Step 2 or 4 is exactly where a sub-agent parks on "standing by" and
   waits for a notification that never comes.
3. Run the plan's §2 execution-time checks as the step reaches the artifacts
   they verify.
4. Record the Step's §3 status when it finishes: `done`, or `skipped` when the
   plan does not need it.
5. In [report mode](#report-mode), **record observations as they happen**.

## Setup scratch

Every setup-authored capture, exit-code sidecar, probe, conversion, and
Developer Agent note goes beneath one **setup scratch root**,
`.booley/build/setup/<id>/`. The `booley cleanup` CLI owns it and its path
safety: never create it by hand, and never write `rm`, `git clean`, or another
deletion command.

- **Default mode:** the ID is `current`. Step 0 Part D runs
  `booley cleanup prepare --run-id current` and records nothing in the plan. If
  `prepare` refuses there because an unfinished earlier run left that root, run
  `booley cleanup apply --run-id current` first.
- **Report mode:** Step 0 Part D runs `booley cleanup prepare`, which picks a
  random ID; record the **Run ID** and **Scratch root** in §3.
- **Turning report mode on** after a default-mode plan was written: keep the
  `current` root (prepare it if it is gone) and record `Run ID: current`, its
  Scratch root, and pending Step 6 status in §3. Notes start there; Step 6
  says that the earlier Steps have no notes.

A resume reuses the root. A Step that finds none prepares it the same way.

## Report mode

`Report: true` runs every default Step and adds only these:

- observation notes in the scratch root (below);
- the evidence snapshot under [Delivered Flow results](#delivered-flow-results);
- Step 6, which writes `SETUP-REPORT.md`;
- the run-ID record for `booley cleanup` in §3: Run ID, Scratch root, and Final
  disposition.

### Recording observations

Once the scratch root exists (end of Step 0 Part D), every step records
friction, workarounds, and first-try wins in
`.booley/build/setup/<run-id>/notes.md` (with the step name, command, observed
output, and expected result). Hold Step 0 observations until then.

Two rules, and the second is the one that gets skipped:

- **Record at the moment of friction, not at the end.** A report written from
  memory after the gate is a plausible-sounding invention. Anything worth
  reporting was visible the instant it happened, with the command still in
  scrollback — that is when the repro and observed output are free. Ten minutes
  later they are guesses.
- **Every sub-agent appends its own observations to the same scratch notes.** A
  delegated Step 2 or 4 is where most friction lives, and a sub-agent's context
  dies when it returns — so its brief must say: *append anything that surprised
  you to the run's scratch notes before you report back.* The file preserves
  detail across sub-agents without duplicating entries.

Bucketing (whose problem is it) and any decision to draft a GitHub issue for
Booley's maintainers both belong to Step 6. While a step is running, just record
what happened.

## Waiting on long runs

Setup's real runs are minutes to hours — a sim suite, `booley doctor --deep`, an
ASIC synth. Flows and Specialists started through MCP tools are Jobs: with several
running, call `booley_poll` with no `run_id` to receive whichever of your Jobs
finishes first, and never wait with `sleep` loops or log tails. A sub-agent
shares its parent's client, so it waits for its own Jobs by `run_id`. The cadence
below is for CLI processes (`booley flow`, `booley doctor --deep`), which have no
`run_id` and **emit no completion notification**. Nothing will nudge you when one
ends. Parking on "standing by" is never a correct state: if you are waiting, you
are polling.

- **Start it detached.** Run the command in the background with stdout and
  stderr redirected beneath the [setup scratch root](#setup-scratch). A
  foreground call that outlives your own MCP tool timeout loses the output and
  reads as a hang.
- **Know the bound before you start.** Most Flow work uses
  `[flows.<flow>].timeout_ms`, but Simulation can additionally consume one
  `[flows.sim].build_timeout_ms` budget and an independent 600-second Pre-Sim
  Commands budget per work unit, plus finalization. Credible compiler progress
  calls for raising `build_timeout_ms`; credible simulator or standalone-sweep
  progress calls for raising `timeout_ms`. Past the accounted outer bound, the
  run is wedged and the answer is to investigate, not merely wait longer.
- **Poll on a fixed cadence**: every ~30 s for the first few minutes, then every
  1–2 min. Each poll checks three things — the process is alive (`pgrep -f
  verilator_run`, `pgrep -f yosys`, …), the redirected stdout grew, and for sims
  the work dir's `run.log`, which carries a live tail stamped
  `Ns elapsed, N output line(s), last output Ns ago`. **`last output` is the
  hang-versus-slow signal**: a sim silent for minutes is stuck; a slow one keeps
  talking.
- A `run.log` still headed `(run in progress …)` is a progress tail, **not a
  verdict** — never score a run from it.
- **After any timeout or kill, hunt orphans**: `pgrep -f
  'verilator_run|yosys|V<toplevel>'`. A killed run can leave its supervisor and
  sim child burning a full core; kill them before starting the next run.
- Put the measured wall-clock times in the step's report — the timeout rows of
  the next plan are written from those numbers.

## The deviation rule

Execution consumes the plan; it never re-asks a decided row and never silently
overrules one. When reality contradicts the plan (a probe fails, an EDA tool is
missing from the image, a target doesn't resolve):

- **Plan-invalidating** (the decision or anything built on it must change):
  **stop and ask the user** — always, even mid-step. Unattended: halt, record
  the open question in the plan's §3, surface it in the final report; do not
  improvise a new plan.
- **Minor** (the decision stands, a detail shifts): apply the obvious fix and
  append one line to the §3 deviation log.

## The onboarding voice

Every step that surfaces something to the user — the plan and its grill
(Step 0), the config draft (Step 2), the doctor findings (Step 4) — is
**first-run onboarding: assume the reader is new to Booley.** Lead with a
concise plain-English explanation before the artifact, explain each Booley term
in plain English the first time it appears and link its packaged doc
(`/booley-docs/<PAGE>.md`), and name the evidence
behind every decision. This is a communication rule, not a decision rule: it
changes how legibly a step explains itself, never *what* it does. Step 0's
grill leans hardest on it — a user who does not yet speak Booley still has to
make every call, so each question carries its recommended answer and the
plain-English reason it matters.

## Execution phase (after an approved plan)

1. **Step 1 — environment · host.** Only if the plan's row 7 calls for it:
   write `.booley/common/docker/Dockerfile` and/or set `[sandbox].image` in
   the placeholder `booley.toml`, then re-run `booley init` (idempotent) so it
   builds/pulls the planned image and re-seeds the issued Sandbox
   specification. Skip
   entirely when the plan keeps the base image.
2. **Commercial EDA authority · host.** Only if row 14 selects
   host-provisioned EDA: perform Step 2's
   [host-authority bootstrap](steps/2-project-config.md#host-authority-bootstrap)
   before creating the licensed/mounted Sandbox. This writes the planned
   `[eda.<kind>]` request, registers the installation, adds the exact Project
   Grant, reseeds the issued specification, and runs `booley host doctor`. Skip
   when every selected EDA tool is image-provisioned.
3. **Enter the Sandbox** (skip this when already inside it). Tell the user to
   run `booley session up --rebuild` on the host, open the pairing link it
   prints in a browser, start a T3 Code thread on the main checkout, and invoke
   this skill again there. Unattended, with nobody to do that: run
   `booley session up --rebuild` yourself and run each later in-Sandbox command
   with `booley session enter -- <command>`.
4. **Steps 2 and 4 in order**, per the plan: finish config and `AGENTS.md`,
   then the doctor gate.
5. After the Step 4 gate is green, set `status: complete` and give the final
   summary in chat: what was configured, the Doctor counts, every waiver, the
   §3 deviation log, the `review`-flagged decisions the user should audit
   (including synthesis left disabled), and host findings. State only Flow
   results that a run showed, never success inferred from config. In report
   mode, Flow claims follow the Delivered Flow results contract below and
   appear after Step 6 renders the report.
6. **Step 5 — parity · optional.** Only if the plan's row 18 selects an oracle
   (≠ `none`): run `steps/5-parity.md` after the gate to diff Booley against the
   repo's native flow where the EDA tools match. It produces
   `.booley/common/PARITY-REPORT.md` and a note in the final summary; it never
   blocks completion and does not change `status`. Parity is the richest source
   of real Booley findings in the whole run — a number that differs from the
   native flow's is about as unambiguous as evidence gets — so report every
   discrepancy (in report mode also in the scratch notes), not just the ones
   you can explain.
7. **Step 6 — findings.** Report mode only: `steps/6-findings.md` triages the
   run's scratch notes, writes `.booley/common/SETUP-REPORT.md`, and invokes
   `/booley-feedback` only when the user explicitly asks to draft a GitHub
   issue. Post-gate and non-blocking.
8. **Cleanup.** Always last: `booley cleanup apply --run-id <id>`, where `<id>`
   is the §3 Run ID when recorded, else `current`. It removes only that marked
   scratch root; evidence under `.booley/common/` stays. Exit codes: 0 removed
   or already gone, 1 kept (fix the named permission or lock and retry), 2
   refused with nothing deleted. A kept or refused result is reported and never
   fails setup. In report mode, record the outcome under **Final disposition**.

## Delivered Flow results

Report mode only. This contract applies to port and greenfield setup, in
SETUP-REPORT and the final
summary. Keep requested choices separate from delivered evidence. Cite every Flow
result claim to its completed numbered `<Flow>/<N>/report.json` with literal field
paths and values: `target`, `eda_tool`, `exit_code`, `passed`, and the applicable
mode.

- Synthesis mode is `detail[Target].synth_mode` (there is no universal top-level
  mode); quote `detail[Target].area_source` for area/PPA claims.
- Simulation's `mode` is its execution mode, not synthesis mode. For lint,
  synthesis mode is `not applicable`.
- If the wrapper lacks a tool or another fact, cite the path and field of a linked
  same-invocation artifact.

Match each report to the actual selected public Target and good-path invocation
(including `run_id` when present). Doctor aggregates, flat/latest copies, earlier
reports and known-bad self-test reports cannot establish that invocation's mode or
success. Retain contributing failed/incomplete runs separately, with their actual
verdict and deviation evidence.

Use one row per Flow: requested Target/tool/mode/part/profile/check; delivered
literal facts; report identity and field citations; verdict and differences. Flag
every requested-versus-delivered mismatch and every failed, skipped or not-run
check. Missing or ambiguous evidence is `not reported` and unverified; never fill
a delivered field from the request or config. A missing report limits the claim
without blocking post-gate reporting.

Before scratch cleanup, snapshot the cited reports and required linked artifacts
into `common/setup-evidence/<run-id>/` in the resolved Booley Directory
(`.booley/` by default), where `<run-id>` is the Run ID in the plan's §3,
recording original path, source digest and cited field paths.
The Booley Directory's ignore rules exclude `common/setup-evidence/`, so Git
ignores the copies. Cite the retained copies in the report and summary, keeping
original paths as provenance. That directory lies outside the run's scratch
root, so cleanup does not remove it.

Step 6 writes one Delivered Flow results section inside `.booley/common/SETUP-REPORT.md`
(or the root `SETUP-REPORT.md` when an enclosing port workflow selects it); the
final summary quotes the same evidence rows.

## Setup guardrails

Two rules that outrank any step's local convenience. A step may look like it
wants you to break these; it doesn't.

- **Stay out of the repo (minimal footprint).** All of Booley's operational
  state lives under `.booley/` — `config/` (settings and hooks), the project
  `common/docker/` image, logs, and `common/SETUP-PLAN.md`. Do **not** add or
  commit Booley-generated files elsewhere in the target repo's tracked tree: no
  `README.booley.md` / integration notes, no logs, no generated artifacts
  explaining the onboarding. **This includes Step 6's own output** — the
  setup report `SETUP-REPORT.md` lives in `.booley/common/`; a report about the
  setup is still a Booley-generated file. The only Booley-touched files that
  legitimately join the tracked tree are genuine **design/verification inputs
  the project owns**. That includes a `.core`
  design-description: reuse/modernize the appropriate native core when one
  exists, and create a tracked core only when none exists. Booley
  uses the core in place; do not create source symlinks. (The
  `booley_vcd_dump.sv` trace
  module is **not** one of them: Booley adds it from its
  `refs/` when it builds a traced Icarus Target.) Notes for the next Developer
  Agent or the user go in `.booley/common/handoffs/`, not the repo. `.booley/`
  **itself** is a tracked directory of the Project repository: Step 4 commits
  it (mechanics in `steps/4-doctor.md`). Nothing else Booley-generated joins
  the tracked tree.
  **One sanctioned exception:** the maintainer dogfood workflow
  (`booley-port-ip`) may explicitly instruct Step 6 to write the report to the
  *root* of its throwaway public-IP clone (`SETUP-REPORT.md`) and commit it —
  the port *is* the deliverable there. When the enclosing workflow gives that
  instruction, write the root report **instead of** an inner copy. A normal
  setup leaves the report in `.booley/common/`. If you *find* a **tracked**
  `SETUP-REPORT.md`, it is the fingerprint of a port — an earlier one, or **the
  one running right now** (on a dogfood repo it is usually created hours ago, with
  sections still waiting on the step you are about to run). Either way: record
  it, read it as evidence, leave it in place unless the enclosing port workflow
  explicitly owns and rerenders it, and follow the prior-footprint branch in
  `steps/0-plan.md`. An **untracked**
  `.booley/common/SETUP-REPORT.md` is a different thing entirely — the previous
  setup run's own report, which Step 6 will simply overwrite.
- **Ship the toolchain, not the artifact.** When a design needs a software
  build step to produce a simulation input (CPU-core firmware, a compiled
  ROM/memory image, generated RTL), bake the required toolchain into the
  project sandbox image and build the artifact **on demand inside the
  sandbox** — never compile it once on the host and vendor the prebuilt binary
  into the repo. A frozen `firmware.hex` hides the real dependency and rots on
  the first source change. Step 0's worked example and Step 2's data-files
  guidance give the mechanics (project `Dockerfile` + `post-setup` hook for
  per-checkout steps; `[flows.sim].pre_run_commands` for per-test
  builds).

## Configuration reference

The steps author the config files; they do **not** re-explain every field.
When a step needs the meaning of a `booley.toml` section, a `.core`
fileset/target, `tests.toml`, sentinels, or an advanced setup, it links to
the Booley user docs: `/booley-docs/CONFIG.md` for Project-wide `booley.toml`
settings, `/booley-docs/TARGETS.md` for `.core` files, `/booley-docs/TESTS.md`
for `tests.toml`, the per-Flow pages (`/booley-docs/FLOW-SIM.md` for sentinels),
and `/booley-docs/SANDBOX.md` for the Sandbox image. Bundled templates live at
this skill's root: `SETUP_PLAN_TEMPLATE.md`, `BOOLEY_TEMPLATE.toml`,
`TESTS_TEMPLATE.toml`, `CORE_TEMPLATE.yaml`, `AGENTS_TEMPLATE.md`.
