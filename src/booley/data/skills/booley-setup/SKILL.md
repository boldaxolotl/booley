---
name: booley-setup
description: Perform design-aware Project Setup after Host Bootstrap and Project Initialization — plan first (feasibility + decision grill → SETUP-PLAN.md, Step 0), then execute gate-free (config and AGENTS.md in Step 2, doctor audit in Step 4). Phase-detects from the plan file; also runs a single step on request, or `new` for a from-scratch (`init --scaffold`) project with a lightweight grill. Post-gate Step 5 optionally cross-checks Booley's results against the repo's native build system; `--report` adds Step 6, which reports findings.
---

# Booley setup (plan → execute, Steps 0–6, + optional parity)

This skill owns Booley setup from **Step 0 (plan)** through the **Step 4
gate**, plus an **optional post-gate Step 5 (parity)** that cross-checks
Booley's results against the repo's native build system, and **Step 6
(findings)** in [report mode](refs/reporting.md). Step numbers skip 3. The parts
outside it are installation and Host Bootstrap in the install guide at
https://booley.dev/docs/install/ (host doc, not shipped), followed by Project
Initialization with `booley init` in SETUP.md (host doc, not shipped); they
deploy this skill and prepare the Project before this design-aware work begins.

The model is **plan-first**: Step 0 gathers feasibility evidence and every
decision the later steps need, refines them in a grilling session, and writes
them to `.booley/common/SETUP-PLAN.md` for approval. Execution then runs
**gate-free**: no step stops to ask about anything the plan already decided.
Unattended, the plan file replaces the approval conversation (see
`steps/0-plan.md`).

**Audience — humans and Claude Code or Codex sessions.** A human can work
through the `steps/` files by hand, or invoke the skill **from the host** and
let the session plan, stop for plan approval, and execute the rest, pausing only
near the end when the user still has to sign in.

## The steps

| # | Step | Where | Always? | File |
| --- | --- | --- | --- | --- |
| 0 | **Plan** — feasibility + decision grill → `SETUP-PLAN.md`. | host | yes (lightweight in `new` mode) | `steps/0-plan.md` |
| 1 | **Environment** — planned image + `booley init` re-run. | host | only if the plan changes the sandbox image | (execution phase, below) |
| 2 | **Project config** — `.core`, `tests.toml`, `booley.toml`, `AGENTS.md`. | host session; commands in the Sandbox | yes | `steps/2-project-config.md` |
| 4 | **Doctor** — final audit; resolve every failure and warning, then the deep gate. | host session; Doctor in the Sandbox and once on the host | yes | `steps/4-doctor.md` |
| 5 | **Parity** — diff Booley vs the repo's native flow, where EDA tools match. | host session; commands in the Sandbox | no (only if plan row 18 ≠ `none`) | `steps/5-parity.md` |
| 6 | **Findings** — triage notes, write `SETUP-REPORT.md`, optional `/booley-feedback` draft. | host session | only with `--report` | `steps/6-findings.md` |

Step 4 is the gate: setup is not complete until the final deep Doctor and
`booley host doctor` both exit 0 **and report zero active (unwaived) warnings**,
and Doctor ends with `deep Doctor current`. Deep Doctor is one `booley doctor
--deep` when the user is already signed in; otherwise it is `booley doctor
--deep --skip-agent-checks` and, after sign-in, `booley doctor --agent-checks`.
A deliberate project constraint may use a reviewed
`.booley/config/doctor-waivers.toml` entry following Step 4's rules; an ignored
warning may not. **Steps 5–6 are post-gate** and do not block the gate
(`steps/5-parity.md`, `steps/6-findings.md`).

## Conditional references

Five guides under this skill's `refs/` hold the specialised guidance. The
default path never loads them: read one only when its trigger holds, at the
Step the table names. This `refs/` is not Booley's packaged `refs/`, where the
testbench style guides live.

| Ref | Load when | Steps |
| --- | --- | --- |
| `refs/cocotb.md` | Step 0 finds a Python test module that imports `cocotb`, or row 4 is `cocotb` or `mixed` | 0, 2 |
| `refs/synth.md` | Step 0: a `.core` Target's `tool` is `yosys`, `openroad`, or `vivado`, Part A finds a candidate synthesis flow by hand (a native ASIC or FPGA synthesis script, Makefile or CI target, or TCL flow), or the user asks for `synth` or `fpga`; read its Step 0 section **before** writing those verdicts, and again on a later opt-in. Steps 2 and 4: row 1 enables `synth` or `fpga` | 0, 2, 4 |
| `refs/commercial-eda.md` | Step 0: a build script, Makefile, CI job or TCL file names `vivado`, `synth_design`, or `synth_ip`, a `.core` Target's `tool` is `vivado`, the repository's flows otherwise use a commercial EDA tool, or the user asks for `fpga`; read before the `fpga` verdict. Later Steps: row 14 selects host-provisioned EDA | 0, 2, 4 |
| `refs/firmware-builds.md` | A simulation input is built from source (CPU firmware, a `$readmemh` image, generated RTL), or a Test needs a non-RTL build step before it runs | 0, 2 |
| `refs/reporting.md` | `Report: true` in `SETUP-PLAN.md` (`--report`, or Step 6 selected) | all |

## The plan file

`SETUP-PLAN.md` (template: `SETUP_PLAN_TEMPLATE.md`, written to
`.booley/common/`) is the skill's single state file:

- **`status:`** — `draft` → `approved` | `auto-approved` → `executing` →
  `complete`. Drives phase detection.
- **`Report:`** — `true` in [report mode](refs/reporting.md), else `false`; a
  plan without the field reads as `false`.
- **§1 Feasibility** — the per-flow verdict table plus determinant evidence.
- **§2 Decision sheet** — numbered decision rows (row 7 is the sandbox image;
  resolution and confidence are separate columns, `steps/0-plan.md` "How a row
  resolves"), the defaults as one line each, triggered rows only when triggered
  (an absent row is not applicable), and the **execution-time checks** that
  Steps 2 and 4 run as they are reached.
- **§3 Approval & deviations** — the approval record, the deviation log that
  execution appends to, and a status list (`pending | done | skipped`) for the
  execution Steps.

## Invocation and phase detection

Read `$ARGUMENTS`, then `.booley/common/SETUP-PLAN.md` (if present) to find
where setup stands. `$ARGUMENTS` may carry `--report`, alone or with `new`;
strip it first, then read what is left. `--report` sets `Report: true` (Step 0
writes it, or update the existing plan); without `--report` the recorded value
stays, so a later resume stays in report mode.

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
  runs `booley init --scaffold` itself, then continues with the shared steps.
- **A step selector** (`0`, `1`, `2`, `4`, `5`, `6`, or a name like `plan`,
  `project-config`, `doctor`, `parity`, `findings`) → run **only that step**,
  then stop (selecting Step 6 turns report mode on). If `SETUP-PLAN.md` exists,
  the step consumes it as usual; if not, ask only for the decisions that step
  needs, without forcing a full plan for a one-step re-run.

## Host or container?

One session on the **host** runs the whole skill. It reads and edits files in
the main checkout, which the Sandbox mounts, and runs `booley init`,
`booley session` and `booley host doctor` directly. From Step 2 on, every other
command runs **inside the Sandbox**, from the Project Root:

```bash
booley session enter -- <command>
```

That covers `booley doctor`, `booley resources`, every
`booley flow <name> --quiet …` (which runs any Booley Flow and passes the rest
of the line to it verbatim), EDA-tool probes (`verilator --version`), and
anything the Project itself supplies. Where a step names one of these commands
bare, add the prefix. A pipe, redirect or `&&` after it runs on the host; to
keep one inside, use `booley session enter -- bash -c '<command line>'`.
`booley cleanup` and `booley targets` run on either side. If the host agent's
own sandbox blocks Docker, request approval for the command; never work around
it by running the command on the host.

Use `--quiet` for captured Flow reproduction output: direct shell calls
otherwise add live stderr progress and an observation transcript (human
live-output options: `/booley-docs/FLOW_REFERENCE.md` → “Live progress and
logs”).

A session that is already **inside the Sandbox** (`/.dockerenv` exists only
there) can resume Steps 2, 4, 5 and 6: it runs the Sandbox commands without the
prefix and asks the user to run each host command and paste its output.

The Sandbox ships offline copies of the user docs cited here at `/booley-docs/`;
that path does not exist on the host. Once the Sandbox runs, read them with
`booley session enter -- cat /booley-docs/<PAGE>.md`. Before that, read the copy
that matches the installed Booley (`booley --version`), in order of preference:
the installed package's own docs, a Booley checkout **at the matching commit**
(a local checkout may be an unmerged dev tree ahead of the install), then the
GitHub release tag `v<booley --version>`, folder `docs/user/`; if they disagree,
the installed version wins. The docs site (https://booley.dev/docs/, one page
per doc name) shows the latest release, so use it only when its version equals
the installed one.

The CLIs fail fast on the wrong side, each naming the fix: `booley init`
refuses inside a Booley-issued Sandbox (a hand-written Sandbox runs Project
Initialization only); `booley dashboard` refuses on the host, and `bwave`
exists only in the Sandbox. `SETUP-PLAN.md` carries the full context: any fresh
session that invokes this skill resumes execution through phase detection.

## Running a step

1. Read the step file under `steps/` (numbered `0-…` … `6-…`). (Step 1 has no
   `steps/` file — it is described in the execution phase below.)
2. **Delegate the step's work to a sub-agent** (Task MCP tool) whenever it is
   more than a couple of commands (config authoring and the doctor fix-loop are
   good candidates). Give it the step file **plus the approved
   `SETUP-PLAN.md`**. It inherits the **deviation rule**, the **onboarding
   voice**, and **"Waiting on long runs"** (all below); a stop-and-ask surfaces
   through the Developer Agent, never inside the sub-agent. Say the waiting rule
   out loud in its brief: a delegated Step 2 or 4 is exactly where a sub-agent
   parks on "standing by" and waits for a notification that never comes.
3. Run the plan's §2 execution-time checks as the step reaches the artifacts
   they verify.
4. Record the Step's §3 status when it finishes: `done`, or `skipped` when the
   plan does not need it.
5. In [report mode](refs/reporting.md), **record observations as they happen**.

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
- **Report mode:** a random ID, recorded in §3 (`refs/reporting.md`).

A resume reuses the root. A Step that finds none prepares it the same way.

## Waiting on long runs

Setup's real runs are minutes to hours (a sim suite, `booley doctor --deep`, an
ASIC synth). Flows and Specialists started through MCP tools are Jobs: with
several running, call `booley_poll` with no `run_id` to receive whichever
finishes first, and never wait with `sleep` loops or log tails; a sub-agent
shares its parent's client and waits for its own Jobs by `run_id`. The cadence
below is for CLI processes (`booley flow`, `booley doctor --deep`), which have
no `run_id` and **emit no completion notification**: nothing will nudge you when
one ends, and parking on "standing by" is never a correct state. If you are
waiting, you are polling.

- **Start it detached.** Run the command in the background with stdout and
  stderr redirected beneath the [setup scratch root](#setup-scratch). A
  foreground call that outlives your own MCP tool timeout loses the output and
  reads as a hang. Keep the `booley session enter` process alive until the run
  ends: when it stops, everything it started in the Sandbox stops too.
- **Know the bound before you start.** Most Flow work uses
  `[flows.<flow>].timeout_ms`; Simulation can also consume one
  `[flows.sim].build_timeout_ms` budget and an independent 600-second Pre-Sim
  Commands budget per work unit. Credible compiler progress calls for raising
  `build_timeout_ms`, credible simulator or sweep progress for `timeout_ms`;
  past the accounted outer bound the run is wedged: investigate, do not wait
  longer.
- **Poll on a fixed cadence**: every ~30 s for the first few minutes, then every
  1–2 min. Each poll checks three things — the process is alive in the Sandbox
  (`pgrep -f verilator_run`, `pgrep -f yosys`, …), the redirected stdout grew,
  and for sims the work dir's `run.log`, which carries a live tail stamped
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
  append one line to the §3 deviation log. Lint warnings on the design are
  always minor, with nothing to fix now (Step 2, "Lint warnings").

## The onboarding voice

Every step that surfaces something to the user (the plan and its grill in Step
0, the config draft in Step 2, the doctor findings in Step 4) is **first-run
onboarding: assume the reader is new to Booley.** Lead with a concise
plain-English explanation before the artifact, explain each Booley term the
first time it appears and link its packaged doc (`/booley-docs/<PAGE>.md`), and
name the evidence behind every decision. This is a communication rule, not a
decision rule: it changes how legibly a step explains itself, never *what* it
does. Step 0's grill leans hardest on it.

**Give every recommendation its reason as cause and effect.** The reader knows
RTL but has not seen your analysis, so write out each link, in this order:

1. **Finding:** what the repo or the user's answers show (for a new project,
   what the option does), and what that means.
2. **Effect:** what the user would get if they chose the other option.
3. **Way back:** what choosing the other option later would take, when it is
   more than a setting.

Every number says what it measures. Cite the evidence after the reason; a file
name or a number is not a reason by itself. For example:

- Unclear: "Simulation and lint. `area.pl` turns the FIFOs into logic, hence
  700,000 NANDs. Synthesis later means moving the FIFOs into modules."
- Clear: "Simulation and lint. Your two large FIFOs are plain arrays inside
  `ctrl.v`. ASIC synthesis would build them from flip-flops and gates, not
  SRAM, so the area and timing would describe the FIFOs instead of your
  controller. Your own area script shows this: most of the 700,000 NANDs it
  reports for the controller are FIFO. You can add synthesis later, but each
  FIFO must first become its own module, so that Booley can replace it with a
  small stand-in."

## Execution phase (after an approved plan)

1. **Step 1 — environment · host.** Only if the plan's row 7 calls for it: write
   `.booley/common/docker/Dockerfile` and/or set `[sandbox].image` in the
   placeholder `booley.toml`, then re-run `booley init` (idempotent) so it
   builds/pulls the planned image and re-seeds the issued Sandbox specification.
   Skip entirely when the plan keeps the base image.
2. **Commercial EDA authority · host.** Only if row 14 selects host-provisioned
   EDA: follow [host-authority
   bootstrap](refs/commercial-eda.md#host-authority-bootstrap) before creating
   the licensed Sandbox. Skip when every selected EDA tool is image-provisioned.
3. **Start the Sandbox · host** (skip this when already inside it).
   1. Run `booley session up --rebuild` yourself. Leave out `--rebuild` when
      resuming with the Sandbox already recreated for this plan.
   2. Run `booley session enter -- booley auth --status`. When it reports a
      usable credential for the Agent CLI the user works with and for every CLI
      a `[models]` entry names, go on to Step 2.
   3. Otherwise do everything that needs no login first: Step 2, and Step 4
      through item 6. Sign-in is the last thing you ask for. Only the user can
      do it, the Sandbox does not use the host's login, and Step 4 cannot pass
      without a usable Agent CLI.

      Under `auth = "api_key"` there is no sign-in and no link: ask the user to
      run `booley session up --rebuild` in a shell that exports the missing key,
      and **end your turn and wait**.

      For a sign-in, the user is probably away by now, and a Booley UI link
      works once and expires after 5 minutes. So ask in two messages, and **end
      your turn and wait** after each:
      - **Ready?** Say what passed, what is left (the sign-in, a short agent
        check, and Step 5 or 6 when it applies), and that the sign-in link will
        expire after 5 minutes. Also ask any question whose answer setup needs
        to finish, so that they come back once. Optional changes, such as fixes
        for lint warnings, wait for the final summary: a configuration change
        here would mean another full deep Doctor run. End with "Are you ready to
        open the link and sign in?"
      - **The link.** Once they say yes, run `booley session pair` and send the
        new link at once; act on their other answers after that. Tell them to
        open it, click the thread details icon at the top right, then the arrow
        next to **Booley Dashboard**, pick **Sign in to Claude** or **Sign in to
        Codex** (each one they use), click the sign-in link in the terminal,
        follow its steps, and reply here with which ones when done. The link
        holds a one-time token: give it only in this message, never in a file.
        If it expired, send a new one.

      When you run inside the Sandbox, there is no link to send, because `booley
      session` works only on the host: ask once, with the same steps in the
      Booley UI the user already has open.

      When they reply, repeat the status check, then finish with Step 4 item 7.
   4. Unattended, with nobody to sign in: stop after Step 4 item 6, leave Step
      4 `pending`, and report that setup needs a sign-in and item 7.
4. **Steps 2 and 4 in order**, per the plan: finish config and `AGENTS.md`,
   then the doctor gate.
5. After the Step 4 gate is green, set `status: complete`. Give the final
   summary in chat, after items 6 and 7 when they apply so that it covers their
   reports (Step 4, "Final Report"): what was configured, the files created and
   changed, every waiver, the §3 deviation log, the lint warnings on the design,
   the `review`-flagged decisions the user should audit (including synthesis
   left disabled), and host findings. State only Flow results that a run showed,
   never success inferred from config. In report mode, Flow claims follow
   `refs/reporting.md` → Delivered Flow results.
6. **Step 5 — parity · optional.** Only if the plan's row 18 selects an oracle
   (≠ `none`): run `steps/5-parity.md` after the gate. It produces
   `.booley/common/PARITY-REPORT.md` and a note in the final summary, never
   blocks completion, and does not change `status`. Report every discrepancy (in
   report mode also in the scratch notes), not just the ones you can explain: a
   number that differs from the native flow's is about as unambiguous as
   evidence gets.
7. **Step 6 — findings.** Report mode only: `steps/6-findings.md` (contract in
   `refs/reporting.md`) triages the run's scratch notes and writes
   `.booley/common/SETUP-REPORT.md`; it invokes `/booley-feedback` only when the
   user explicitly asks to draft a GitHub issue. Post-gate and non-blocking.
8. **Cleanup.** Always last: `booley cleanup apply --run-id <id>`, where `<id>`
   is the §3 Run ID when recorded, else `current`. It removes only that marked
   scratch root; evidence under `.booley/common/` stays. Exit codes: 0 removed
   or already gone, 1 kept (fix the named permission or lock and retry), 2
   refused with nothing deleted. A kept or refused result is reported and never
   fails setup. In report mode, record the outcome under **Final disposition**.

## Setup guardrails

Three rules that outrank any step's local convenience. A step may look like it
wants you to break these; it doesn't.

- **Project code runs only in the Sandbox.** The host session may read and edit
  the Project's files. Never run its builds, tests, scripts, Makefiles,
  generators or package installs on the host, not even for a quick probe: the
  Sandbox is what keeps them away from the user's machine.
- **Stay out of the repo (minimal footprint).** All of Booley's operational
  state lives under `.booley/` — `config/` (settings and hooks), the project
  `common/docker/` image, logs, and `common/SETUP-PLAN.md`. Do **not** add or
  commit Booley-generated files elsewhere in the target repo's tracked tree: no
  `README.booley.md`, no logs, no generated artifacts explaining the onboarding.
  **This includes Step 6's own output**: `SETUP-REPORT.md` lives in
  `.booley/common/`. The only Booley-touched files that join the tracked tree
  are design/verification inputs the project owns, such as a `.core`: reuse the
  native core when one exists, create a tracked core only when none does, and
  create no source symlinks. Notes for the next Developer Agent go in
  `.booley/common/handoffs/`. `.booley/` **itself** is tracked: Step 4 commits
  it (`steps/4-doctor.md`). The port workflow's root `SETUP-REPORT.md` exception
  is in `refs/reporting.md`; a *tracked* `SETUP-REPORT.md` you find is handled
  by `steps/0-plan.md`, "Prior Booley footprint".
- **Ship the toolchain, not the artifact.** When a design needs a software build
  to produce a simulation input (firmware, a compiled ROM or memory image,
  generated RTL), bake the toolchain into the project sandbox image and build
  the artifact **on demand inside the sandbox**; never compile it on the host
  and vendor the prebuilt binary. Mechanics: `refs/firmware-builds.md`.

## Configuration reference

The steps author the config files; they do **not** re-explain every field. When
a step needs the meaning of a setting, it links the Booley user docs:
`/booley-docs/CONFIG.md` for `booley.toml`, `/booley-docs/TARGETS.md` for
`.core` files, `/booley-docs/TESTS.md` for `tests.toml`, the per-Flow pages
(`/booley-docs/FLOW-SIM.md` for sentinels), and `/booley-docs/SANDBOX.md` for
the Sandbox image. Bundled templates live at this skill's root:
`SETUP_PLAN_TEMPLATE.md`, `BOOLEY_TEMPLATE.toml`, `TESTS_TEMPLATE.toml`,
`CORE_TEMPLATE.yaml`, `AGENTS_TEMPLATE.md`.
