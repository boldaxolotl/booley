# Built-in Flow reports

Where the built-in `sim`, `lint`, `synth`, `fpga`, and `mutation` Flows write
their reports, and the rules a reader of those files must know. The JSON is
self-describing; [FLOW_REFERENCE.md](../user/FLOW_REFERENCE.md) says how to run
each Flow and read its verdict. Resume and the Coverage Analyst read reports
later, so every run gets its own numbered directory, and files point at each
other by relative path plus size and SHA-256.

## Where reports go

Booley picks the report root in this order:

1. `--report-dir`, if given.
2. `$BOOLEY_RUNTIME_DIR/flow-reports`, when that variable is set. Every MCP
   endpoint subprocess sets it: a Developer Agent call uses the server's
   session runtime
   (`common/job_logs/<session>/.runtime` in the Booley Directory).
3. Otherwise, `build/flow-reports/` in the Booley Directory of the checkout.

Each run reserves the next number `N` under `<report-root>/<flow>/`. Every Flow
writes these files:

| Flow | Files |
|---|---|
| all five | `<flow>/<N>/report.json`, the [invocation report](#invocation-report), and `<flow>.json`, a copy of the newest one |
| `sim` | `sim/<N>/progress.json`, the per-Target [Record layout](#simulation-record-layout) under `sim/<N>/targets/`, and `sim/.invocation-<N>.lock` |
| `lint` | `lint/<N>/lint_report.json` and `lint_report.json`, a copy of the newest one |
| `synth`, `fpga` | `<flow>/<N>/progress.json`, `<flow>/<N>/targets/<slug>.json`, and `<flow>_<slug>.json`, the per-Target report |
| `mutation` | `mutation/<N>/report.json` and the [`campaign/` evidence directory](#mutation) |

`<slug>` is the Target selector with every character outside `A-Za-z0-9_.-`
replaced by `_`, plus a `-<8 hex of its SHA-256>` suffix when that changed the
name.

The unnumbered copies (`<flow>.json`, `lint_report.json`,
`<flow>_<slug>.json`) are overwritten by the next run, including a failed one
that leaves `detail` empty. Code that needs a stable pointer must use the
numbered paths.

## Invocation report

`<flow>/<N>/report.json` covers the whole invocation, with `$schema`
`booley.simulation-report/v3` (`sim`), `booley.flow-report/v1` (other Flows), or
`booley.specialist-report/v1` (Specialists, with `mcp_tool` in place of
`flow`). `passed` means exit `0`. `resources` is a process-lifetime snapshot
(earlier work in the same process is included; a resumed run counts only the
resuming process); a missing field means unknown, never zero. `synth` and `fpga`
add an `implementation` envelope with the grade, QoR metrics, deltas, and
artifacts.

`report.json` may hold `report_blocks`: a `headline`, `highlights` (each with
`label`, `value`, and `tone`), and `sections` (each with `title` and `blocks`).
A block is `{"text", "tone"}`, `{"headers", "rows", "tones"}` (one tone per
row), or `{"code"}`; a `tone` is `met`, `warn`, `fail`, or `null`. The Dashboard
report page renders the sections, the result card takes its headline, facts, and
highlights from them, and the Job notice its headline. A missing or malformed
value is ignored, and the page opens with the `detail` section instead. `lint`
writes it once its linter has run, `sim` once it has results, `synth` and `fpga`
once they have Target results, `mutation` once it has tested Mutants or
failed with a recorded phase, and the Reviewer and Coverage Analyst when
they complete a review, re-check, or analysis. A dry run, a run that failed in
preparation, and a Specialist run that ends in an error have none. The
structured MCP result leaves it out.

## Progress

`sim`, `synth`, and `fpga` keep `<flow>/<N>/progress.json` current while they
run. `complete: true` means the run has stopped, not that it passed.
`phase: aborted` means it stopped early, with unfinished Targets in
`pending_targets`. Readers still accept `phase: superseded` from older reports.

## Dry-run plan

`--dry-run` writes `<report-root>/<flow>/flow_plan.json`, without a numbered
directory and without running an EDA tool. Its commands are templates: each
`cwd` is relative to `work_dir`, paths in `argv` are relative to that `cwd`, and
the environment is left out. For `sim`, only the Elaboration Check writes this
plan.

## `sim`

### Simulation Record layout

Every `sim` run uses one layout. Each Target gets its own directory, named by
its percent-encoded selector:

```text
<report-root>/sim/<N>/
  report.json
  progress.json
  targets/<target>/
    record/
      build-variants/.../              shared build documents, hashes and results
      work-items/.../attempts/.../     one directory per test or batch, with its attempts
    simulation.json                    versioned checkpoint, resume authority, and final Target results
    coverage.json                      coverage runs only: the Coverage Record reference
```

- **Attempts** launch the simulator from the build the Record pinned under
  the checkout's Booley Directory, read-only once recorded; `build-variants`
  holds only its documents and hashes. Records from earlier versions may still
  hold a copied simulator there, which nothing reads.
- **Coverage** nests a Coverage Record inside one attempt (see
  [Coverage Record files](#coverage-record-files)).
- **Resume** takes a new run number for its own `report.json` and
  `progress.json`, but writes results into the original run's
  `targets/<target>/simulation.json` and `record/` directory, so one Record
  stays in one place.

### Attempt files

An attempt directory (`work-items/<id>/attempts/<ordinal>-<attempt id>/`) keeps
each evidence file once:

```text
execution-evidence/    the run log, the trace and the adapter result, where the run wrote them
evidence/              files Booley derives, and copies of files written outside the attempt
runtime-inputs/        the attempt's runtime inputs
pre-sim/               pre-sim command evidence
coverage-record/       coverage runs only
```

The log that `progress.json` points at while the run is live stays at
`execution-evidence/run.log`.

The versioned `simulation.json` checkpoint (`booley.simulation-checkpoint/v2`)
is the sole authority for `--resume-from` and public `coverage.json`
validation. Measurement takes the coverage metadata the run itself published.
Resume checks the plan digest, the Target's
current sources, and the test suite, and refuses when the sources or suite
changed. `simulation.json` itself is `booley.simulation-projection/v5`.

A typed reference stores a relative `path` and names its base in `path_base`:

- `report_invocation`: this run's directory;
- `reports_root`: the report root, when a resumed run points at the original
  run's Record;
- `external_origin_target`: an original run under a different report root; the
  caller supplies that Target directory;
- `origin_target`: the Target directory (used inside `simulation.json` and
  `coverage.json`).

Copying a whole run directory, or the whole report root, keeps every reference
valid; copying only a resumed run does not. Documents with an unsupported
`$schema` are refused.

If writing the final report fails, the run exits `2` with
`detail.completion_error`; results already written stay.

### Coverage Record files

A coverage run adds a reference at Target level and the Coverage Record inside
the attempt it measured:

```text
<report-root>/sim/<N>/targets/<target>/
  coverage.json               booley.coverage-record-reference/v1
  simulation.json             the completed Target results
  record/work-items/<item>/attempts/<attempt>/coverage-record/
    coverage.json             booley.coverage-record/v1, the Coverage Record manifest
    coverage.sqlite           booley.coverage-sqlite/v1: immutable SQLite Coverage Point database
    native/raw/               one Verilator database per Test Run
    hooks/                    hook evidence, when collected
```

The reference's `coverage_record.path_base: origin_target` resolves its `path`
against the Target directory. Native paths inside the manifest resolve from the
**Coverage Record directory**.

Give the Coverage Analyst the numbered Target-level `coverage.json`: it
resolves the reference and authenticates against the completed sibling
`simulation.json` checkpoint, so the nested path alone is not a valid input.
Booley code reads a Coverage Record through
`booley.flows.sim.coverage_analysis_input` or
`booley.flows.sim.coverage_sqlite`; never open the point store directly. Keep
the reference, the attempt, and the sibling `simulation.json` together.

In `report.json`, `detail.targets[<target>]` holds each Target's results and
its `coverage_record` reference. A coverage threshold miss on a clean run still
exits `0`.

## `lint`

`lint_report.json` is the full record; `report.json` `detail` holds a preview of
up to 20 findings plus totals. A warning reported by several Targets counts
toward each in `findings_by_target`, so those counts can sum past
`findings_total`. `passed` in `lint_report.json` is false whenever
there are findings, even when `warnings_as_errors = false` lets the CLI exit
`0`.

## `synth`

`synth_<slug>.json` (also `synth/<N>/targets/<slug>.json`) is the per-Target
report. It holds one key, `implementation`: one Target's envelope plus
`recipe.snapshot`, `status.diagnostic_excerpt` and, for a Target judged against
Synth Waivers, `conditions.structural_findings` and the stored waivers. Its
`implementation.artifacts.live_dirs` are overwritten by the next run, so read
the numbered STA copies under `artifacts/synth_<slug>/timing/`. Advisory
warnings set the grade to `warn` but keep `status.passed` true. `informational`
(loop and multi-driven) warnings never set `warn`; the structure check judges
them.

## `fpga`

`fpga_<slug>.json` (also `fpga/<N>/targets/<slug>.json`) is the per-Target
report. It holds one key, `implementation`, as for `synth`. On a cache hit
(`implementation.cache.cached` is true), `provenance.producer` describes the run
that produced the results, and `provenance.consumer_run_id` is this run.

## `mutation`

Each run takes the next number `N` under `<report-root>/mutation/`. The
invocation `report.json` carries the verdict, and `campaign/` holds the
durable evidence of the one campaign:

```text
<report-root>/mutation/<N>/
  report.json
  campaign/
    manifest.json            run identity, baseline and per-Mutant status
    mutation-specs.md        every Mutant: operator, file:line, original, mutated
    mutation-results.md      the outcome of each Mutant
    baseline.log             pristine baseline simulator output
    mutant-logs/             one simulator log per tested Mutant
    variants/mutant_<i>/...  the mutated source of each Mutant
```

A run without a report directory keeps the variants only under
`build/mutation/`. A run passes when `detected >= min_detected`.
