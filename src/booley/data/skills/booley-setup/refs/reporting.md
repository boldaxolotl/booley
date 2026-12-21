# Report mode (booley-setup reference)

Load this when `Report: true` in `SETUP-PLAN.md` (`--report`, or Step 6
selected). It extends `SKILL.md` (setup scratch, execution items 5 and 7,
guardrails) and `steps/6-findings.md`.

## Setup scratch in report mode

- **Report mode:** Step 0 Part D runs `booley cleanup prepare`, which picks a
  random ID; record the **Run ID** and **Scratch root** in §3.
- **Turning report mode on** after a default-mode plan was written: keep the
  `current` root (prepare it if it is gone) and record `Run ID: current`, its
  Scratch root, and pending Step 6 status in §3. Notes start there; Step 6
  says that the earlier Steps have no notes.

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

## Delivered Flow results

Report mode only. This contract applies to port and greenfield setup, in
SETUP-REPORT and the final summary. Keep requested choices separate from
delivered evidence. Cite every Flow result claim to its completed numbered
`<Flow>/<N>/report.json` with literal field paths and values: `target`,
`eda_tool`, `exit_code`, `passed`, and the applicable mode.

- Synthesis mode is `detail[Target].synth_mode` (there is no universal top-level
  mode); quote `detail[Target].area_source` for area/PPA claims.
- Simulation's `mode` is its execution mode, not synthesis mode. For lint,
  synthesis mode is `not applicable`.
- If the wrapper lacks a tool or another fact, cite the path and field of a
  linked same-invocation artifact.

Match each report to the actual selected public Target and good-path invocation
(including `run_id` when present). Doctor aggregates, flat/latest copies,
earlier reports and known-bad self-test reports cannot establish that
invocation's mode or success. Retain contributing failed/incomplete runs
separately, with their actual verdict and deviation evidence.

Use one row per Flow: requested Target/tool/mode/part/profile/check; delivered
literal facts; report identity and field citations; verdict and differences.
Flag every requested-versus-delivered mismatch and every failed, skipped or
not-run check. Missing or ambiguous evidence is `not reported` and unverified;
never fill a delivered field from the request or config. A missing report limits
the claim without blocking post-gate reporting.

Before scratch cleanup, snapshot the cited reports and required linked artifacts
into `common/setup-evidence/<run-id>/` in the resolved Booley Directory
(`.booley/` by default), where `<run-id>` is the Run ID in the plan's §3,
recording original path, source digest and cited field paths.
The Booley Directory's ignore rules exclude `common/setup-evidence/`, so Git
ignores the copies. Cite the retained copies in the report and summary, keeping
original paths as provenance. That directory lies outside the run's scratch
root, so cleanup does not remove it.

Step 6 writes one Delivered Flow results section inside
`.booley/common/SETUP-REPORT.md` (or the root `SETUP-REPORT.md` when an
enclosing port workflow selects it); the final summary quotes the same evidence
rows.

## Port exception: the root `SETUP-REPORT.md`

**One sanctioned exception:** the maintainer dogfood workflow
  (`booley-port-ip`) may explicitly instruct Step 6 to write the report to the
  *root* of its throwaway public-IP clone (`SETUP-REPORT.md`) and commit it —
  the port *is* the deliverable there. When the enclosing workflow gives that
  instruction, write the root report **instead of** an inner copy. A normal
  setup leaves the report in `.booley/common/`.
