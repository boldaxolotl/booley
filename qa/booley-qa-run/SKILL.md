---
name: booley-qa-run
description: Only when the user explicitly asks, run a Booley QA mission — a timeboxed bug hunt on a pinned IP against a candidate Booley build — write findings, and triage them automatically.
disable-model-invocation: true
---

# Run a Booley QA mission

Use this skill only when the user explicitly invokes it. Claude Code enforces
this through `disable-model-invocation` and Codex through
`agents/openai.yaml`; other clients get it as behavioral guidance only.

Before acting, resolve the real path of this loaded `SKILL.md` (following the
installed link). Its parent is the skill directory, its grandparent is
`qa/`, and the parent of `qa/` is the source checkout. Stop with guidance to
restore or re-enable QA skills when that source is not a clean primary checkout
on `main`, when `.git` is not a directory, or when its HEAD does not match the
canonical host `booley --version` revision. Resolve every input below from that
source checkout; never search from the process working directory.

You are the **operator**. Your job is to find as many real Booley bugs, doc
errors, and friction points as the mission's timebox allows. The mission tells
you *where* to look; you decide *how* to get there when the documented path
breaks.

Inputs from the user: a mission name (`picorv32`, `taxi`, `uart`, `coverage`,
`mutation`, `scheduler`, `nextpnr`, `synth`, `gui` — a directory under
`qa/missions/`), a Booley build (an exact commit or a published version), an
artifact root, and optionally `smoke` to also run the release smoke list,
`no-triage` to leave the findings for later triage, and `jury=<model>,...` to
pass to automatic triage.

## Operating principles

- **Hunt.** Every area is an invitation to find what breaks. Try the documented
  path first, then edges: wrong inputs, repeats, interruptions, recovery.
- **Work around, then continue.** When something fails, record a finding, then
  route around it: retry, adapt the input, take another documented route, create
  the missing state by hand, or patch the mission's input inside the run dir.
  Write the workaround into the finding. Skip an area only when no workaround
  exists, and say why in `log.md`.
- **Mission bugs are findings.** A wrong pin, a stale prompt, or a pre-baked
  value that no longer matches Booley's output is a `qa-bug` finding. Fix it
  locally and keep going.
- **Timebox.** Each area has a budget. When you have spent it, log where you got
  to and move to the next area. Areas are independent unless the mission says
  otherwise.
- **Docs first.** Drive Booley through the documentation and packaged skills of
  the build under test, `--help`, and ordinary Project inspection. Read Booley
  source only to classify a finding you have already recorded.
- **Sub-agents** may take independent areas; give each the hard rules, the area
  text, and the run dir, and merge their findings into `findings.md`.

## Hard rules

- Until the run is complete (step 5 done), keep all changes local: no
  `git push`, issue or PR creation, or other external submission. Step 6's
  automatic triage then files issues under its own rules.
- Leave Booley source unchanged; workarounds live in the run dir.
- Keep credentials and tokens out of evidence, prompts, and Projects. Redact
  secrets from captured output before saving it.
- Preserve borrowed state: credentials, shared images and caches, EDA installs,
  and worktrees or containers you did not create. The canonical host Booley
  install may change only through step 2's Human Maintainer-approved
  `origin/main` path; that replacement stays installed after the run and is not
  a `resources.md` row.
- Baseline IP and Project pins stay fixed; change designs only through the
  mission's prompts and the children they go to; keep hidden faults and
  evaluator inputs with the operator.
- Before creating anything outside the run dir (container, image, worktree,
  branch, registration, grant, remote, mount, background process, file or
  directory), append it to `resources.md`. Cleanup releases exactly those rows.
  `booley init` on a staged Project is one such step: it registers the Project
  and creates its issued Session image tag and agent-state volume. Give it one
  row, released by `booley session down` and then
  `booley projects forget --purge <project>` before the Project directory is
  deleted.
- Write scratch files, backups and probe scripts under `<run-dir>/scratch/<area>/`,
  never `/tmp`. Anything that must live elsewhere gets its row first.

## Run directory

Create `<artifact-root>/<mission>-<client>-<UTC yyyymmddThhmmssZ>-<booley-commit[:8]>/`:

| File | Contents |
|---|---|
| `log.md` | Identity header, then a running log: area status, time spent, workarounds, cleanup result, smoke table |
| `findings.md` | One entry per finding (format below) |
| `resources.md` | Append-only table: resource, identity, how to release, released (yes/no/failed) |
| `evidence/` | Raw command output and artifacts, secrets redacted, one subdir per area |

The `log.md` identity header: Booley version and commit, wheel SHA-256, `qa/`
commit, client name and version, host OS, mission, timebox, start time.

Finding entry:

```markdown
## F-<n>: <one-line title>
- Area: <area slug>   Kind: bug | doc | friction | qa-bug | wish   Severity: high | medium | low
- Repro: <exact commands / steps>
- Expected: <what docs or common sense say>   Actual: <what happened>
- Output: <short excerpt that demonstrates the actual behavior>
- Workaround: <what you did to continue, or "none">
- Evidence: `evidence/<area>/<file>`
```

Write each finding the moment you observe it, before any workaround or retry.

## Procedure

1. **Disk.** Follow `qa/DISK.md` from the derived source root. Low space after it is a warning in
   `log.md`, and the run continues.
2. **Confirm the canonical host install.** Run `git fetch origin main`, resolve
   `git rev-parse origin/main`, and compare that commit with the source commit
   reported by the canonical host `booley --version`. If they match, record the
   identity header and continue. If they differ, ask the Human Maintainer to
   choose one of these paths:
   - test the installed build and record its identity in the header; or
   - install `origin/main` as the canonical host install and run
     `booley bootstrap --update` (plain Bootstrap refuses a changed install).
   Record the choice in `log.md` before continuing. When running `booley init`
   or `booley session refresh` on an unpublished candidate wheel while
   `[sandbox].pip_requirements` is set, pass
   `BOOLEY_SOURCE_CHECKOUT=<clean checkout at candidate commit>` so Booley can
   build the candidate wheel layer locally.
3. **Smoke** (when requested). Walk `qa/SMOKE.md` from the derived source root and put its table in
   `log.md`.
4. **Mission.** Read `qa/missions/<mission>/MISSION.md` and apply
   `qa/shared/DEVELOPER-CHILD.md` for its areas that hand design work to a
   child. Work the areas in priority order
   under the principles above. Keep `log.md` current after each area:
   `done`, `partial`, or `skipped`, with the reason.
5. **Cleanup.** Run the mission's cleanup area (Booley's own cleanup is under
   test), then release every remaining `resources.md` row and mark it. Keep the
   run dir. A release you cannot complete is marked `failed` with a note, and
   is reported to the user. Before deleting a Project directory, copy the Main
   Booley Directory's `common/measurements/` into `evidence/cleanup/`; triage
   needs it to diagnose measurement findings. Last, list `/tmp/qa-*` and other
   run-named paths outside the run dir; report any leftover without a row as a
   `qa-bug`.
6. **Triage.** Make sure `findings.md` and `log.md` are complete. Unless the
   user passed `no-triage`, read `booley-qa-triage/SKILL.md` under the derived
   `qa/` directory and run its automatic mode on this run directory,
   passing any `jury=` argument. Seat the jury from this top-level thread,
   not a sub-agent (AUTO.md, "Seat the jury"). A triage stop (no T3 Code, a
   juror unavailable) leaves the run complete: record it in `log.md` and
   carry its reason and rerun command into the report.
7. **Report.** Tell the user: finding count by kind and severity, areas
   skipped, cleanup failures, smoke verdict, and the triage report (or that
   `/booley-qa-triage` turns the findings into issues, when triage was skipped
   or stopped).

The run is complete when every area is `done`, `partial`, or `skipped` with a
reason and every `resources.md` row is released or marked `failed`. The skill
is done when triage has finished, stopped, or been skipped, and the report is
delivered.

## Resuming

After context compaction or a hand-over, reread this file, the mission,
`log.md`, and `resources.md`, then continue from the first area that is not
`done`. An operator that cannot continue the mission runs steps 5 to 7. When
cleanup is done and `<run-dir>/triage.md` exists, resume automatic triage
instead; it keeps the clusters already decided.
