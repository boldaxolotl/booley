# PicoRV32 hunt

A bug hunt on the published PicoRV32 demo Project. Read Booley's docs and do
what a new user would: set the demo up and check its baseline, walk three
release journeys (Metric-Driven Development, multiple Agent CLIs, Simulation
Records), then use whatever you like, the way the docs say to. The aim is as
many real Booley bugs as you can find. The journeys say where to start, not
what to certify; the free hunt looks for bugs nobody planned for. The operator
runs it through
[`booley-qa-run`](../../booley-qa-run/SKILL.md), which owns the run directory,
the findings format and cleanup bookkeeping.

## Pins and prerequisites
- Booley: the candidate under test (set by the run skill; not pinned here).
- Upstream RTL (outer repo): https://github.com/YosysHQ/picorv32 @
  `ef203c2b0a3fb793280f5114941416c425c5b461`.
- Demo project: https://github.com/boldaxolotl/booley-prj-picorv32 @
  `0b716595a9e02033cc97c972f9eb6e17ade33fb9`. The demo README's Quick start
  commits its `overlay/` (`.booley/config/` and the root `.core` files) on top
  of the upstream checkout.
- Host: Docker with free storage matching `docs/user/INSTALL.md` (up to 47 GiB
  free for a cold local `booley-sandbox-riscv` build, 35 GiB once the base
  image exists, about 6 GB once built), and both Claude Code and Codex logged
  in. An operator client with the `preview_*` tools, for Developer Agents in
  T3 Code threads. Optional: Vivado on x86-64 Linux.
- Docs: drive Booley from the candidate's `README.md`, `docs/user/`, `--help`, cheat sheets and
  packaged skills. Read Booley's Python source and `docs/internals/` only to diagnose a finding.
- Budget: 8 h: 460 area minutes (50 baseline, 80 mdd, 60 agent-clis, 40
  sim-record, 210 hunt, 20 cleanup) plus 20 contingency.

## Mission-specific rules
- Work on run-owned branches, worktrees and disposable copies. Send `prompts/*.md` verbatim;
  never tell a child where a seeded fault is or how it was made.
- Follow the shared [Developer Agent child
  rules](../../shared/DEVELOPER-CHILD.md) whenever you
  ask a child for a Measured Commit.

## Areas

### 1. baseline — Quick start and baseline (~50 min)
Intent: a new user gets the unchanged demo working from its README and what
`booley init` prints.
Try:
- Follow the demo README's Quick start to clone both pins and run
  `booley init`, then the steps `init` prints, from `booley session up` on.
  Skip the README's manual `post-setup.sh` run. Before `booley doctor --deep`,
  check that the hook's outputs, `firmware/firmware.hex` and
  `dhrystone/dhry.hex`, exist in the main checkout. Repeat `booley init`:
  nothing drifts.
- `booley targets`, then every shipped Verilator sim, Verilator lint and
  physical synthesis (sv2v, Yosys, OpenROAD). Each passes with a fresh report,
  and the checkout stays clean.
- Inside the Sandbox, run `booley flow sim --verbose` (bare or with a shipped
  sim Target): it exits 2 with the argument-parser refusal
  `unrecognized arguments: --verbose` and runs no simulation;
  `booley flow sim --help` omits `--verbose`.
Look for: undocumented steps, stale images or reports, wrong EDA tool
resolution, or `--verbose` accepted silently or listed in help.

### 2. mdd — Metric-Driven Development core (~80 min)
Intent: a user declares Target Metrics on the demo and gets a Measured Commit,
following
[METRIC-DRIVEN-DEVELOPMENT.md](../../../docs/user/METRIC-DRIVEN-DEVELOPMENT.md).
Try:
- Declare: `booley cheat --metrics`, then compare its blocks with
  `fixtures/metrics.toml`. Commit the fixture as `.booley/config/metrics.toml`;
  `booley measure --validate` lists no error. On a disposable copy, an
  unquoted dotted key, a relative bound and an unknown metric each get one
  listed error, all at once, with a `write instead:` line where the doc
  promises one.
- Measure: in a new worktree cut from the commit that added `metrics.toml`,
  commit a harmless change and run `booley measure --base <that commit>`
  (naming `--base` explicitly because `origin/HEAD` on the pinned upstream
  clone predates `metrics.toml` and `tests.toml`, so a bare `booley measure`
  is amber): exit 0, green header, the commit Measured. Run it again: the
  stored run prints and no Flow starts.
- Amend: `git commit --amend` with only a new message keeps the commit
  Measured (no Flow on the next `booley measure --base <that commit>`); an
  amend that changes a file is measured again.
- Base run: `booley measure --all <base>`, then measure the change with
  `--base <base>`: the report gains the Δ column. Before the base run exists,
  the report prints the command to create it. Then run
  `booley flow synth --target <t> --baseline <base>` against that measured
  base: the stored Measurement Run is reused instead of synthesizing again.
- Developer Agent: start a child per the child rules and send
  `prompts/continuity.md` (Dhrystone): its `"dhry.cycle_count_max"` bound,
  the approval it asks for, and the Measured Commit it reports.
- Custom simulation metrics: in a disposable worktree cut from the
  `sim_dhry_checked` commit (leave `fixtures/metrics.toml` untouched), declare
  two `[sim_metrics.<name>]` entries in `.booley/config/metrics.toml` following
  [FLOW-SIM.md](../../../docs/user/FLOW-SIM.md#custom-metrics) — one using the
  default `[SIM_METRIC]` form and one using a custom `sentinel`, covering
  `better` (`"higher"` and `"lower"`) and an optional `unit` — add bounds (and
  optional `track`) for them in `[sim_dhry_checked.sim]`, and emit both on the
  passing path of `dhrystone/testbench.v` beside `[SIM_CYCLES]`. Run
  `booley measure --validate` (exit 0), then verify on a disposable edit that
  referencing a custom metric in `[defaults.sim]` or a `[<target>.coverage]`
  table is rejected (exit 2, naming each table and key). Commit the valid
  change, run `booley flow sim --target sim_dhry_checked` and confirm both
  values render beside `cycles=N` on the verdict card and Simulation Flow
  report. Run `booley measure --target sim_dhry_checked`: met bounds exit 0 and
  show the values with their declared `unit` alongside `cycle_count` in the
  Measurement Report; tightening a bound on a disposable commit yields an
  `unmet` row in Failing and Metrics (exit 1); emitting 0 values for one metric
  and >1 for the other on a disposable commit yields an `error` verdict for
  each with its reason (`its log has no record of it` / `its log has more than
  one record of it`, exit 2). Remove the disposable worktree and branch
  afterward.
Look for: a stale stored run served for a changed tree, a verdict or exit
status that disagrees with the report, a missing or duplicate custom metric
not graded `error`, and doc steps that don't work as written.

### 3. agent-clis — Multiple Agent CLIs (~60 min)
Intent: one Project uses both Claude Code and Codex, as
[CONFIG.md](../../../docs/user/CONFIG.md) `[agent]` and `[models]` and
[SANDBOX.md](../../../docs/user/SANDBOX.md#agent-cli-logins-in-the-sandbox)
describe.
Try:
- Every issued Sandbox offers both `claude` and `codex` with Booley's MCP
  tools. Under `subscription`, sign each CLI in inside the Sandbox and run
  `booley auth --status` there; on the host, it defers `subscription` sign-in
  checks to the Sandbox.
- Per-CLI billing via `[agent.auth]` (such as `claude = "subscription"` and
  `codex = "api_key"`, with a Codex key via `OPENAI_API_KEY` or
  `booley auth --cli codex`, then `booley session refresh`; clear any
  disposable stored key afterward): each CLI bills only its configured policy.
  Leaving `auth` unset defaults to `"subscription"` in an issued Sandbox and
  passes Doctor; `"auto"` (string or `[agent.auth]` entry) is refused, and
  Doctor fails naming the value `booley init` would record.
- Specialist CLI selection: with no `[models]` entry, a Specialist runs on the
  first usable CLI, Claude Code before Codex (falling back to Codex when only
  Codex is usable). A `[models]` string pins that Specialist to its model
  prefix's CLI with no fallback, and a model that account cannot run fails
  naming the `[models]` entry.
- Doctor usability grading inside the Sandbox: `booley doctor` fails when no
  offered CLI is usable or when a `[models]` entry's CLI is unusable (naming
  the entry), and warns for any other unusable CLI.
- Retired `[agent]` keys (`clis`, `default`, `provider`) on a disposable copy:
  settings that would change Specialist CLI selection off Claude (such as
  `default = "codex"`, `provider = "codex"`, or `clis = ["codex"]`) fail
  loading with a `[models]` migration hint; settings that keep Claude first
  (such as `clis = ["claude", "codex"]` or `default = "claude"`) load and make
  Doctor warn naming the keys to delete.
Look for: the wrong CLI or login used, billing on a credential `[agent.auth]`
did not pick, a Specialist silently falling back past a `[models]` pin, and a
handle that drifts.

### 4. sim-record — Simulation Records (~40 min)
Intent: the Simulation Record names and contracts hold on a small Icarus
Target.
Try:
- Follow `fixtures/simulation-record/RUNBOOK.md`: exact selection, checkpoint
  authority in `targets/<t>/simulation.json`, interruption and
  `--resume-from <...>/targets/<t>/simulation.json`, and measurement scope.
  Output, JSON fields and schema names use Record names throughout.
- Old records: test an authentic Booley 0.4.0 Simulation Campaign run — either
  generate one with the published 0.4.0 wheel in a separate disposable Project,
  or copy `tests/flows/fixtures/booley_0_4_0/complete/sim/1` from the source
  checkout. Never substitute a hand-written `simulation.json` document; save
  the tested `simulation.json` under `evidence/sim-record/`. The candidate
  reports that run directory as written by an older Booley, never as corrupt,
  and names the directory to delete, for `--resume-from` on that run's Target
  `simulation.json`.
Look for: leftover Campaign names, a resume that redoes finished work, and a
refusal that doesn't say what to delete.

### 5. hunt — Free bug hunt on the demo (~210 min)
Intent: find as many real Booley bugs as possible, guided only by the user docs.
Go anywhere. Spend time where things feel fragile, and go past the happy path:
bad input, interruption, repeats, wrong order, stale state. Check results, not
just exit codes. One area covers the whole hunt, so log each thread in
`log.md` as you finish it (what you tried, what happened) and keep its
evidence under `evidence/hunt/<thread>/`; a resumed run picks up from that
log.

Ground only this demo has, so it's worth hunting here:
- The RISC-V toolchain image: GCC, srec_cat, dtc, Spike and the specs under
  `/opt/riscv-docs`.
- A real CPU to measure: the Dhrystone Target from area 2, and further work
  on it as Measured Commits.

Optional bait with known answers. Use any of it, or none:
- `fixtures/wishbone-fault.md`: a seeded Wishbone bug for a child to find and
  fix (send `prompts/repair-interactive.md`; `prompts/interactive.md` is the
  read-only opener).
- `fixtures/dhrystone-guard.md`: a corrupted Dhrystone operand that must trap.
- `fixtures/virtual-signals.md`: B-Wave virtual-signal values you can check by
  hand.
- `fixtures/lint/`: Verilator and Verible waiver fixtures.
- `fixtures/riscv/`: a bare-metal Spike probe.

Look for: wrong results reported as success, stale evidence or reports, docs
that don't match behavior, and recovery steps that don't recover.

### 6. cleanup — Product cleanup (~20 min)
Use Booley's own cleanup first (worktree removal,
`booley session down`). Then release every `resources.md` row and nothing else. Leave borrowed
Grants, installations, images and Sessions untouched. Record the final pin state.

## Known traps
- The first `booley init` on the unchanged demo prints "the booley-setup skill does not apply".
  That's expected: the demo ships configured. Once you commit to `.booley`, a repeat run reports
  the Project as already configured instead.
- `booley session up` runs `post-setup.sh` in the main checkout, which builds
  `firmware/firmware.hex` and `dhrystone/dhry.hex` for the sim Targets. Don't
  run it by hand, though the demo README says to: an output missing after
  `session up` is a finding.
- The demo's Verilator Targets use a custom C++ `main` without `custom_main_hooks`, so they write
  no coverage data. Disable `[specialists.coverage_analyst]` rather than report that.
- The demo ships `doctor-waivers.toml`. Waived Doctor rows are expected.
- Every issued Sandbox offers both Claude Code and Codex; choose Claude or
  Codex per T3 Code thread. Until #7238 updates the pinned demo's agent
  configuration, a config-load or Doctor refusal on the unchanged demo is
  known, not a finding; migrate a disposable copy to proceed.
- Integrate every worktree branch before cutting the next worktree.
- Flow `--baseline` reuses a stored Measurement Run only once #3845 has
  landed. If it is still open on the candidate, a re-synthesized baseline is
  known, not a finding.
- `booley measure` reads `.booley/config/metrics.toml` from the committed HEAD:
  commit it first.
- The demo's README still describes a removed feature in its main event and
  ships its records; known, not a finding.
- A regrant alone leaves the Session spec stale. Reissue it before any Doctor, FPGA or mount
  check.
- A failing `booley session enter -- <argv>` exit code is not a Flow verdict: 126 or 127 means
  the first word is not runnable in the Sandbox (for example, `flow lint` without `booley`), and
  125 means Booley's command supervisor failed.
- B-Wave replays must use the child's defaults. Explicit sampling flags aren't equivalent.
- The Project configures `ALL TESTS PASSED.` as its pass sentinel. Configured sentinels replace
  the built-in `[SIM_RESULT]` markers, so a clean `$finish` alone grades INCONCLUSIVE.
- Icarus has no `$system`, and SystemVerilog fixtures need `-g2012`. The
  fixture's `slow` test
  spins about 20 s; if it finishes too fast to interrupt, pass `+slow_steps=<n>`.
- A host `claude` or `codex` run (for example a usage-limit probe) writes
  per-cwd agent state outside the run dir (Claude Code: `~/.claude*/projects/<cwd-slug>/`,
  `~/.cache/claude-cli-nodejs/<cwd-slug>/`, `~/.cache/claude-tmp/claude-<uid>/<cwd-slug>/`).
  Add a `resources.md` row before the run and remove those paths at cleanup.
- Bare-metal Spike needs `tohost`/`fromhost` symbols to exit. A Linux `ecall` exit works only
  under `pk`.
