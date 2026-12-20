# Step 6 — Findings: triage, report, and optional issue draft

Runs only in report mode (`Report: true`).

The reporting step of setup. Everything recorded in the run's scratch notes
(written after `booley cleanup prepare` creates the run root at the end of
Step 0 Part D, through Step 5) gets turned into `.booley/common/SETUP-REPORT.md`
for the user, sorted by whose problem each item is. A sanitized GitHub issue
draft is prepared via `/booley-feedback` only when the user explicitly requests
one.

**This step never blocks completion.** Step 4 is the gate; setup is already
finished by the time you get here. A user who declines everything in this step
has lost nothing.

## Before you start

Read the run's scratch notes under `.booley/build/setup/<run-id>/notes.md` (and
any step notes left in that run root). If the plan has no run ID or no scratch
notes file exists, continue cleanly and record that in `.booley/common/SETUP-REPORT.md`.

Steps that ran before report mode was on have no notes: say that in the report
and do not call it a fault. If Steps that ran in report mode recorded no
observations or wins, something went wrong: a setup run that hit **zero**
friction and recorded **zero** wins means nobody was taking notes, not that the
run was flawless. Say so plainly in the final report
rather than presenting empty notes as a clean bill of health.

## 1. Triage every observation

Assign each observation a bucket:

| Bucket | Means | Goes to |
| --- | --- | --- |
| `project` | Their repo, their config, their environment. Setup could not fix it for them. | the user's report, as an action item |
| `booley` | Booley behaved wrongly. Includes anything you had to work around. | the user's report **and** candidates for an optional `/booley-feedback` draft |
| `docs` | Booley's docs say one thing, its code does another. | same as `booley` |

**Verify before you blame Booley.** Put an item in the `booley` bucket only
after checking the claim against Booley's own source — it is installed and
readable (`python -c "import booley, pathlib; print(pathlib.Path(booley.__file__).parent)"`).
Read the code that produced the message. Most "Booley bugs" turn out to be a
misread doc (→ `docs`) or a config gap (→ `project`). Note in the report
whether source inspection confirmed the defect.

**Fill in the evidence while you still can.** `booley` items need a
reproduction, observed output, and expected behavior. If an item is thin and
you can still reproduce it, reproduce it now; otherwise keep it in the local
report as rough friction without inventing missing steps.

## 1b. Ask what they made of it — once, and take a shrug for an answer

They have just spent a session setting up a framework they had never used. Ask,
plainly, and only once:

> "Anything you'd want the maintainers to hear about Booley itself — what was
> good, what was painful, what you wish it did? Doesn't have to be a bug."

Record whatever comes back **in their words** in `SETUP-REPORT.md`. Ask for no
reproduction, do not upgrade a complaint into a bug report they did not make,
do not soften a blunt one, and do not fish for praise — "it was fine" is a
complete answer, and "nothing comes to mind" ends this section.

## 2. Write `.booley/common/SETUP-REPORT.md`

Write `.booley/common/SETUP-REPORT.md` directly — the user's local copy,
unredacted and never published. Include:

- Triaged items grouped by bucket (`project`, `booley`, `docs`) with severity
  (`blocker`, `workaround`, or `note`) and any workarounds applied.
- What setup did not cover (unconfigured Flows, deferred checks) and what went
  right (first-try wins).
- One **Delivered Flow results** section following `SKILL.md`'s contract,
  citing the retained copies snapshotted into
  `.booley/common/setup-evidence/<run-id>/`.

Keep the report inside `.booley/`. **Do not** put it in the RTL repo's tracked
tree; that is the footprint guardrail. The enclosing maintainer dogfood flow
(`booley-port-ip`) may explicitly instruct this step to write `SETUP-REPORT.md`
at the repository root instead of `.booley/common/SETUP-REPORT.md`; on a real
project, always write inside `.booley/common/`.

This step stays non-blocking. A missing or ambiguous report produces an
unverified row, never a success inferred from the requested configuration. The
walkthrough and final summary use the same evidence rows, including deviations
and failures.

When the report is complete, mark Step 6 `done` in §3.

## 3. Walk the user through their report

In the onboarding voice — they may still be new to all of this:

- **What they need to act on** (the `project` bucket), most severe first.
- **What wasn't their fault** (the `booley`/`docs` buckets), and which
  workarounds are now baked into their config — those are the ones that will
  confuse them in three months.
- **What setup did not cover**: unconfigured flows, Targets not made, checks
  deferred. Prevents false confidence later.
- **What went right.** Not padding: it is the denominator that makes the
  findings count mean anything.

## 4. Draft a GitHub issue only on explicit request

Do not offer to submit feedback automatically: Booley has no submission path.
If the user explicitly asks to share one or more `booley`/`docs` items or
impressions with Booley's maintainers, invoke `/booley-feedback` to prepare a
sanitized Markdown GitHub issue draft for their review and manual submission.

## 5. Close out

Reuse the Delivered Flow results evidence rows in the final summary. Record in
the final report: findings by severity, the top few called out, what was
triaged where, and whether the user explicitly requested a `/booley-feedback`
draft.
