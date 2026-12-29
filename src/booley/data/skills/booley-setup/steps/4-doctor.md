# Step 4 — Doctor (final audit)

> Part of the `booley-setup` skill. Run in order, or invoke this step alone
> with `booley-setup 4`. This step is one plain `booley doctor` and one deep
> Doctor in the Sandbox (`booley session enter -- …`, see `SKILL.md`, "Host or
> container?"), plus one `booley host doctor` on the host. Without a sign-in,
> deep Doctor runs in two parts (items 6 and 7).

Use this as the last Booley setup skill. The goal is a fully clean Doctor:
zero failures and zero active (unwaived) warnings in the final host and deep
invocations.
An exit code of 0 is necessary but not sufficient because warnings do not change
Doctor's exit code.

Doctor reports six statuses, each marked by a glyph at the start of its row.
Only `✗` FAIL sets a non-zero exit code. `!` WARN names a real, actionable
failure mode: fix it or justify it with a project-local waiver. `~` WAIVED is a
warning matched by a reviewed waiver: visible, not active. `·` marks a NOTE (an
observation about a healthy setup) or a SKIP (a check that did not apply).
Hints sit under their row, led by `→`. The run ends with a table of the active
FAIL and WARN rows and a count per status.

For `.core` findings, keep modernization scope separate from structural
correctness. Configured/selected Targets are active setup scope;
modernization-only issues in unselected native Targets are advisory NOTES, so do
not edit or waive those Targets merely to clean setup. Parse/schema failures,
VLNV collisions, unsafe path/confinement findings, and failures in a selected
Target or its dependency closure stay active. A modernization WARN for an
unselected native Target is a Booley defect: record it, and do not paper over
it with a project waiver.

## Workflow

Before recreating the Sandbox (item 5, or during calibration), record in plan
§3 `Step 4 status: pending, resume at item <N>`: recreating it ends a session
that runs inside it. A resume starts at that item and never repeats the plain
Doctor run or a completed calibration run. `--rebuild` also stops the user's
running threads and Jobs in this Sandbox, so ask first if there are any.

1. Run `booley doctor` once, from the repository root. It is a diagnostic run
   that lists the work, not the gate.
   When delegating this command to Codex non-interactively, use
   `codex exec --approve-for-me -- <prompt>` so a safe diagnostic command does
   not stall waiting for an approval UI. Do not combine `--approve-for-me`
   with an explicit `--sandbox` flag; the Codex CLI treats those modes as
   mutually exclusive.
   Read the output **unabridged** — never pipe doctor through `tail`/`head`:
   the closing tables sit at the end, where `head` eats them, and a `·` SKIP
   next to a `✓` PASS can be the whole story (an enabled Flow whose Target can
   never resolve reads as PASS+SKIP, i.e. it will never actually run).
2. Fix every `✗` FAIL and `!` WARN, using its `→` hint when present. Confirm
   each fix with the Flow, Target, or check that reported it; do not re-run the
   whole plain Doctor. If a warning describes a deliberate project constraint
   that cannot or should not be changed, review and record a waiver as described
   below; do not merely ignore it. Two warnings are expected here and are
   settled later in this step, not fixed or waived now:
   `guidance.links-unhealthy` after Step 2 wrote `AGENTS.md` (the host visit
   creates the links) and, with synthesis enabled, `sandbox.memory-unset`
   (calibration sets it). Before the user has signed in, findings about a
   missing Agent CLI login are expected too: item 7 settles them. With synthesis
   disabled, fix `sandbox.memory-unset` now, from the Job peaks `booley
   resources` shows, as its `→` hint says.
3. With synthesis enabled, run the memory calibration in
   [`refs/synth.md`](../refs/synth.md#heaviest-synthesis-and-memory-calibration).
4. **Commit `.booley/`** — see below, after recording the item 5 resume point.
   It precedes the final evidence runs, so Doctor sees the committed state.
   Commit again if a later item changes it.
5. **The host visit**, from the Project Root on the host. Run `booley init` when
   Step 2 authored or changed `AGENTS.md` (it creates the root links) or
   `[sandbox].memory` changed (it reissues the Sandbox specification, without
   which a rebuild is refused); after a memory change, recreate the Sandbox with
   `booley session up --rebuild`. Run `booley host doctor` once: it checks what
   the container cannot see (the install, Docker, the Sandbox Image and the
   Sandbox's setup). The host-session reminder is a PASS and needs no waiver.
   Resolve host warnings about this Project. A host finding about state this
   Project does not own belongs to the user: never waive it in this Project's
   waiver file and do not run its remedy. Another Project's leftovers show as
   notes (list each with its `→` remedy for the final report); a host-wide
   warning or failure (Host Bootstrap, the host clock) and another Project's
   unusable claim or journal file keep their severity: hand each to the user
   with its remedy.
6. Run deep Doctor once in the Sandbox: `booley doctor --deep` when the user is
   signed in, else `booley doctor --deep --skip-agent-checks`. It also runs
   every plain check and is the final deep evidence over the exact configuration
   and waiver file being delivered.
   Confirm the deep smoke and self-test lines actually **executed** — a SKIP on
   the line you were counting on (e.g. selftests skipped for a missing Sandbox)
   is not a pass. `--deep` resolves every Target and runs the smokes, so
   **minutes to tens of minutes is normal and it signals nothing on
   completion**: start it detached and poll it per SKILL.md → "Waiting on long
   runs" rather than standing by. If it finds a problem, diagnose and iterate
   with the affected Flow and Target directly, settle and commit the files,
   and rerun deep Doctor; a failed attempt does not count as the one
   successful final run.
7. **After sign-in**, only when item 6 skipped the agent checks. Record `resume
   at item 7` in plan §3, then ask for the sign-in as `SKILL.md`, "Execution
   phase", item 3 says. Once the status check passes, run
   `booley doctor --agent-checks` in the Sandbox: it checks the credentials and
   each model and usually takes under a minute. Its last line must read `deep
   Doctor current`. It completes item 6's run only while Booley, the Sandbox
   Image and the configuration are unchanged, so change none of them in
   between. After any such change (for example to a `[models]` entry the
   provider refused), commit it and run the full `booley doctor --deep`
   instead.

### `--deep` lines specific to setup completeness

- **Simulation**: one full Simulation smoke is the authoritative elaboration
  plus runtime check. Doctor does not run a redundant elab-only smoke.
- **FPGA** (`fpga` enabled): `../refs/commercial-eda.md` → Step 4.
- **fail-path self-test**: Doctor infers the good case from the first marked
  Doctor Target and adds two lines per verification Flow: `good` must pass and
  `bad` must be *graded a failure*. Lint's bad case is built in. Lint's `good`
  case must exit 0: when it fails only on warnings in the design, Step 2 missed
  setting `[flows.lint].warnings_as_errors = false`; set it now. Simulation
  WARNs `fail-path unvalidated` until Step 2's [self-test
  overlay](2-project-config.md#2c-the-slimmed-booleytoml-execution-policy)
  exists; a stale overlay that fails to build WARNs, so refresh it. Do not add a
  Project self-test mapping. A `bad` that FALSE-PASSES or returns an infra error
  is a hard FAIL: fix the Flow or fixture.

## Fixing Failures

- Prefer Booley's own fix hint when present (`booley init` for stale MCP
  registration or missing scaffolding).
- Config parse/schema failures: edit `.booley/config/booley.toml`, the `.core`,
  or `.booley/config/tests.toml` minimally. Flow dry-run or deep-check failures:
  read the report directory Doctor names (run.log, reports, stdout, stderr) and
  fix the config or `.core` before changing RTL or waivers.
- MCP failures: check both the project `.mcp.json` and the user-scoped client
  config Doctor reports, and re-run `booley init` when it recommends it.
  Container or image failures: verify the container runtime, inspect
  `[sandbox].image`, rebuild a configured project image, and re-run
  `booley host doctor` (missing or stale image) or `booley doctor` in the
  Sandbox (missing tool).
- Never edit board files directly; use Booley CLIs. A dirty git working tree is
  a NOTE: settle the intended setup files before the final run, and do not
  manufacture a waiver for in-progress edits.

## Using Doctor waivers

Waivers live in `.booley/config/doctor-waivers.toml`, next to `booley.toml`.
They are project configuration, committed with the rest of `.booley/`.
Never use them for a Doctor bug, a fixable
setup defect, a transient machine problem, or simply to make the output green.
Fix those. A waiver is for a warning whose risk is understood and deliberately
accepted by this project.

Every warning ends with a dimmed, stable identity such as
`flow.fail-path-unvalidated:sim`. Copy the check ID and, when shown, the exact
subject into one `[[waiver]]` entry:

```toml
version = 1

[[waiver]]
check = "flow.fail-path-unvalidated"
subject = "sim"
reason = "The sim fail path was proven by hand; the self-test fixture lands next sprint."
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
  if the risk vanished—never append a duplicate `check`/`subject` pair. Add
  `--verbose` to the deep run to find active waiver entries that do not match
  anything, then remove them.

After adding or changing a waiver, read the finding in the next Doctor run
(`booley host doctor` or the deep gate). The expected result is the exact
finding changing from a `!` row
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
- Commit.

## Setup captures

Write only setup-authored command captures and exit-code sidecars beneath the
setup scratch root (`SKILL.md`, "Setup scratch"), and do not redirect Doctor's
own Flow output with invented environment variables: Flow output, Job state,
clean stamps, worktrees, and reusable `build/edalize` slots stay where Doctor
writes them and cleanup never removes them.

## Final Report

Setup is complete when the final `booley host doctor` and deep Doctor (item 6,
and item 7 when it applies) exit 0 **with zero active warnings** and Doctor ends
with `deep Doctor current`. Report to the user in the **onboarding voice**
(`SKILL.md`): in plain English, what passed, which risks were explicitly
accepted, and what they mean for using the project.
Once both are green:

- Give Doctor's result in one sentence, for example "Booley's health check
  passes with no warnings". Leave out its check counts: they say nothing about
  the user's project.
- List every file setup created or changed, so the user sees what it did to
  their repository. Build the list from Git, not from memory:
  - `git diff --name-status <commit>`, with the commit from the plan's **Repo**
    line. When the repository had no commit then, use `git ls-files`.
  - `git ls-files -o --exclude-standard`, for new files not yet in Git.
  - The files Git ignores, when they exist: the root `AGENTS.md` and `CLAUDE.md`
    links, `.booley/common/docker/Dockerfile`, `.booley/common/SETUP-PLAN.md`,
    `.booley/common/PARITY-REPORT.md` and `.booley/common/SETUP-REPORT.md`.

  Leave out files that neither setup nor `booley init` wrote. Give each path
  from the Project root, such as `.booley/config/booley.toml`, with a few words
  on what the file is for. Group them as **Created** and **Changed**, and mark
  each one that is not committed. For a changed file, say what changed; for a
  link, name its target.
- Report every waiver with its check ID, subject (if any), reason, and expiry or
  permanent status. There must be no Doctor warning merely "left for later."
- Report the lint warnings logged in plan §3, grouped by Target and class. Say
  in plain English which look like real bugs and which are style, recommend a
  fix for each group (change the RTL, or turn off that one class for that
  Target), and offer to apply it. When setup set
  `[flows.lint].warnings_as_errors = false`, say so and what it means: lint
  reports warnings but passes.
- List each host finding left for the user in item 5, with its `→` remedy.
- Set `status: complete` in `SETUP-PLAN.md`, and include the plan's §3
  deviation log plus (unattended mode) any `review`-flagged decision rows the
  user should audit.
