# Step 4 — Doctor (final audit)

> Part of the `booley-setup` skill. Run in order, or invoke this step alone
> with `booley-setup 4`. This step is a plain `booley doctor` in a container
> terminal, plus one `booley host doctor` on the host.

Use this as the last Booley setup skill. The goal is a fully clean Doctor:
zero failures and zero active (unwaived) warnings in every required invocation.
An exit code of 0 is necessary but not sufficient because warnings do not change
Doctor's exit code.

Doctor reports six statuses, each marked by one glyph at the start of its row.
Only `✗` FAIL sets a non-zero exit code. `!` WARN names a real, actionable
failure mode: fix it or justify it with a project-local waiver before setup is
complete. `~` WAIVED is that same warning matched by a reviewed waiver; it stays
visible but is not active. `·` marks both a NOTE, an observation about a healthy
setup with nothing to fix (design scale, for instance), and a SKIP, a check
that did not apply here. Hints sit under their row, led by `→`. The run ends
with a table of the active FAIL and WARN rows, then a count for each status.

For `.core` findings, keep modernization scope separate from structural
correctness. Configured/selected Targets are active setup scope.
Modernization-only issues in unselected native Targets are advisory NOTES: do
not edit or waive those Targets merely to clean setup. Parse/schema failures,
VLNV collisions, unsafe path/confinement findings, and failures in a selected
Target or its dependency closure stay active. If Doctor emits a modernization
WARN for an unselected native Target, record it as a Booley defect; do not paper
over that severity bug with a project waiver.

## Workflow

1. Run `booley doctor` from the repository root.
   When delegating this command to Codex non-interactively, use
   `codex exec --approve-for-me -- <prompt>` so a safe diagnostic command does
   not stall waiting for an approval UI. Do not combine `--approve-for-me`
   with an explicit `--sandbox` flag; the Codex CLI treats those modes as
   mutually exclusive.
2. Read the output **unabridged** — never pipe doctor through `tail`/`head`:
   the closing tables sit at the end, where `head` eats them, and a `·` SKIP
   next to a `✓` PASS can be the whole story (an enabled Flow whose Target can
   never resolve reads as PASS+SKIP, i.e. it will never actually run).
3. Fix every `✗` FAIL and `!` WARN, using its `→` hint when present,
   and re-run `booley doctor` until it exits 0 **and reports 0 warnings**. If a
   warning describes a deliberate project constraint that cannot or should not
   be changed, review and record a waiver as described below; do not merely
   ignore it.
4. During iteration, exercise an affected Flow and Target directly when a live
   check is needed; reserve the full deep matrix for the final gate.
5. **Commit `.booley/`** — see below.
   It precedes the final evidence runs, so Doctor sees the committed state.
6. Run `booley host doctor` once on the **host**, from the Project Root. It
   checks what the container cannot see: the install, Docker, the Sandbox Image
   and the Sandbox's setup. The host-session reminder is a PASS: Project Setup
   planning expects a Claude Code or Codex session on the host, while Booley
   Flows and MCP tools live only in the Sandbox. It needs no waiver. Resolve
   host warnings about this Project. A host finding about
   state this Project does not own belongs to the user: never waive it in this
   Project's waiver file and do not run its remedy. Another Project's leftovers
   show as notes: they do not block setup, so list each with its `→` remedy for
   the final report. A host-wide warning or failure (Host Bootstrap, the host
   clock) and another Project's unusable claim or journal file keep their
   severity: hand each to the user with its remedy.
7. Run plain `booley doctor` **once more** in the container after the commit
   and host findings are settled. Waiver changes must land before this
   point.
8. Run `booley doctor --deep` once in the container. This is the final deep
   evidence over the exact configuration and waiver file being delivered.
   Confirm the deep smoke and self-test lines actually **executed** — a SKIP on
   the line you were counting on (e.g. selftests skipped for a missing Sandbox)
   is not a pass. `--deep` resolves every Target and runs the smokes, so
   **minutes to tens of minutes is normal and it signals nothing on
   completion**: start it detached and poll it per SKILL.md → "Waiting on long
   runs" rather than standing by. If it finds a problem, diagnose and iterate
   with the affected Flow and Target directly, settle the files, repeat the
   applicable plain checks, and rerun deep Doctor only as the final evidence;
   a failed attempt does not count as the one successful final run.

### `--deep` lines specific to setup completeness

- **Simulation**: one full Simulation smoke is the authoritative elaboration
  plus runtime check. Doctor does not run a redundant elab-only smoke.
- **FPGA**: plain Doctor runs the marked FPGA Targets through the real setup and
  source-inspection path and probes Vivado. Deep Doctor runs a full
  implementation on each marked Target, which can take a long time; tell the
  user before launching it, and fix a failure like any other deep failure.
- **fail-path self-test**: each verification Flow WARNs
  `fail-path unvalidated` until its conventional project-owned bad fixture
  exists. Doctor infers the good case from the first marked Doctor Target and
  adds two lines — `good` must pass, `bad` must be *graded a failure*. For lint,
  author a `lint_selftest_bad` Target in its own `.core`, mark it
  `flow_options.booley.doctor_selftest: true`, and use an undeclared **RHS**
  reference (an undeclared LHS is only an implicit-net warning). The marker
  keeps the bad Target out of public listings and ordinary Flow selection while
  Doctor retains access. For simulation, mirror deliberately faulty staged RTL,
  firmware, or vectors under `.booley/config/selftest/sim/bad-overlay/` using
  each file's staged path in the Target's FuseSoC build tree (the `copyto`
  destination for scaffold/`copyto` entries, or `src/<sanitized_core>/<path>`
  for non-scaffold `.core` entries without `copyto`, inspecting the resolved
  build root named in any staging error when unsure); Doctor runs the same
  smoke Test normally and with that overlay. An unmatched overlay path fails
  staging with a diagnostic naming the unmatched path rather than running
  pristine RTL. The overlay must
  compile and then fail behaviorally; a timeout or crash is insufficient. A
  stale overlay that fails to build WARNs: refresh it to match the current
  design. Do not add a Project self-test mapping. A `bad` that FALSE-PASSES or
  returns an infra error is a hard FAIL: fix the Flow or fixture.

### Heaviest synthesis and memory calibration

When synthesis is enabled, the deep synthesis lines are not lightweight smokes:
Doctor runs every Target whose `flow_options.booley.doctor` contains `synth`.
Mark the complete supported synthesis matrix; do not finish setup while an
intended matrix member is unmarked.

The run must reach a terminal, completed PPA report. After it passes, read the
largest synthesis peak memory from `booley resources`, add 15% rounded-up
headroom, and set `[sandbox].memory` to cover it plus the agents. Re-run plain
Doctor, which warns while `[sandbox].memory` is unset, then recreate the
Sandbox if the container limit changed and repeat the heaviest synthesis.

- `termination = "oom"`: increase the container limit
  when the host has capacity, recreate the Sandbox, and rerun. If the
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

## Fixing Failures

- Prefer Booley's own fix hint when present, for example `booley init` for
  stale MCP registration or missing project scaffolding.
- For config parse/schema failures, edit `.booley/config/booley.toml`, the
  `.core` design-description, or `.booley/config/tests.toml` minimally and
  re-run doctor.
- For Flow dry-run or deep-check failures, inspect the report directory named
  by doctor, especially run.log, reports, stdout, and stderr. Fix the config
  or `.core` before changing RTL or waivers.
- For MCP failures, check both project `.mcp.json` and user-scoped client
  config as reported by doctor. Re-run `booley init` when doctor recommends it.
- For container/image failures, verify the container runtime is running,
  inspect the active `[sandbox].image`, rebuild the project image if
  configured, and re-run `booley host doctor` on the host for a missing or
  stale image, or `booley doctor` in the Sandbox for a missing tool.
- Never edit board files directly while fixing setup; use Booley CLIs for
  board operations.
- A dirty git working tree is a NOTE. Settle the intended setup files before the
  final run, but do not manufacture a waiver for ordinary in-progress edits.

## Using Doctor waivers

Waivers live in `.booley/config/doctor-waivers.toml`, next to `booley.toml`.
They are project configuration, committed with the rest of `.booley/`.
Never use them for a Doctor bug, a fixable
setup defect, a transient machine problem, or simply to make the output green.
Fix those. A waiver is for a warning whose risk is understood and deliberately
accepted by this project.

Every warning ends with a dimmed, stable identity such as
`flow.fail-path-unvalidated:lint`. Copy the check ID and, when shown, the exact
subject into one `[[waiver]]` entry:

```toml
version = 1

[[waiver]]
check = "flow.fail-path-unvalidated"
subject = "lint"
reason = "The lint fail path was proven by hand; the self-test fixture lands next sprint."
expires = 2026-11-01
```

- `reason` is mandatory and must explain why accepting the risk is correct,
  not restate the warning.
- Set exactly one of `expires = YYYY-MM-DD` or `permanent = true`. Prefer an
  expiry for environmental and upstream constraints. Reserve permanent waivers
  for stable project policy.
- Include `subject` whenever Doctor prints one. Omitting it waives every subject
  produced by that check and therefore needs evidence that the same reason
  applies to all of them.
- Waivers match exact structured identities, never message text. They cannot
  suppress failures or notes. A malformed waiver file is itself a Doctor FAIL.
- A match prints a `~` row with a `→ reason:` hint and is counted separately. An expired
  entry is ignored and noted; the warning becomes active again. Re-review and
  edit or replace that exact entry if the risk is still accepted, or delete it
  if the risk vanished—never append a duplicate `check`/`subject` pair. Run
  `booley doctor --verbose` to find active waiver entries that do not match
  anything, then remove them.

After adding or changing a waiver, run the warning's original command again and
read the output. The expected result is the exact finding changing from a `!` row
to a `~` row, never disappearing. Log it in the setup plan's deviation record
only when it changes an approved decision; always include every final waiver in
the user report.

## Commit `.booley/`

Setup is not finished until `.booley/` is committed in the Project repository:
the config and hooks under it are real work, and nothing else
versions them. Do this once, at the end, when the config has stopped moving.

- `SETUP-PLAN.md`, the setup audit trail, stays in the main checkout's
  `.booley/common/` and is not committed: `common/.gitignore` ignores it, and
  if an earlier commit tracked it, run
  `git rm --cached .booley/common/SETUP-PLAN.md`. Say so in the report, so
  nobody looks for it in the tracked tree.
- **A leftover `.booley/.git` is the user's to resolve; never delete
  it.** Inspect it with
  `git -C .booley rev-list --all --count`, `git -C .booley remote -v`, and
  `git -C .booley status --short`. Existing commits, remotes, or staged history
  need the user to archive or clone it and remove it by hand: stop and hand
  that to the user, and continue only once they have. With no history, move its
  `.git` metadata to a uniquely named backup under
  `$(git rev-parse --git-common-dir)` (verify the destination is absent first),
  report that recovery path, and keep the backup.
- **A leftover `/.booley` exclusion goes.** Delete that line from
  `$(git rev-parse --git-common-dir)/info/exclude` and keep init's other
  generated entries there: they name local generated files. The exclusion never
  moves into `.gitignore`; the point is to track the directory.
- Run `git add .booley`, then `git ls-files --stage .booley` and require
  regular-file entries: mode `160000` is an embedded-repository gitlink. Check
  with `git ls-files .booley | head` that `build/` and `common/` stayed out:
  each ignores itself through its own `.gitignore` of `*`. If transient state
  slipped in, unstage it and fix the ignore file that missed it, because a
  committed `build/` or `common/` churns every run.
- Commit, then rerun Doctor.

## Setup captures

The Doctor command owns its Flow output locations, so do not redirect them with
invented environment variables. Write only setup-authored command captures and
exit-code sidecars beneath the run's scratch root; nothing is registered. Flow
output, Job state, clean stamps, worktrees, and reusable
`build/edalize` slots stay where Doctor writes them and are never removed by
Step 7.

## Final Report

Setup is not complete while any doctor invocation exits nonzero **or reports an
active warning**. Report to the
user in the **onboarding voice** (SKILL.md): a newcomer does not know what a
`!` warning, a waiver, or a `--deep` selftest is, so say in plain English what
passed, which risks were explicitly accepted, and what they mean for using the
project.
Once all three final invocations are green:

- Report the final pass/fail/warn/waived/note/skip counts separately for the
  final container plain, container deep, and host plain commands, plus the files
  changed.
- Report every waiver with its check ID, subject (if any), reason, and expiry or
  permanent status. There must be no warning merely "left for later."
- List each host finding left for the user in step 6, with its `→` remedy.
- Set `status: complete` in `SETUP-PLAN.md`, and include the plan's §3
  deviation log plus (unattended mode) any `review`-flagged decision rows the
  user should audit.
