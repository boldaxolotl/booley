# Coverage

Coverage tells you how much of your RTL the tests actually exercise: which
lines, branches, expressions, toggles, and cover properties were hit, and
which never were. Use it to judge whether a testbench is thorough or to find
logic no test reaches. It is part of the [Simulation Flow](FLOW-SIM.md) and
works only on Verilator Targets; an Icarus Target cannot collect coverage.
Coverage does not replace pass/fail checks: a fully covered design can still
be wrong.

## What is measured

Verilator splits the design into **coverage points**, small things that a
test either hits or misses. Each metric counts a different kind of point:

| Metric | One point is | Covered when |
|---|---|---|
| `line` | a block of statements that always run together | the block runs |
| `branch` | one outcome of an `if` or `case`: the `if` taken, its `else` taken, one `case` item | that outcome happens |
| `expression` | one combination of a Boolean expression's terms that decides its result, such as `a` false in `a && b` | that combination occurs |
| `toggle` | one bit of a signal changing in one direction: `count[3]` 0→1 and `count[3]` 1→0 are two points | that bit makes that change |
| `cover_property` | one SystemVerilog `cover property` | the property matches |

One hit by one test is enough. Verilator also records FSM and covergroup
data; Booley keeps it in the Coverage Record but gives it no percentage, so no
threshold applies to it.

## Collecting coverage

1. Make sure the Target simulates with Verilator and every testbench file in
   its fileset carries the `tb` tag. An untagged testbench file is counted as
   RTL and skews the numbers.
2. Ask the agent for a coverage run, for example "Run sim_soc with coverage."
   The agent runs `booley flow sim --target sim_soc --coverage` (short form
   `--cov`). It runs the same Test Runs as a plain `sim` run
   ([selecting Test Runs](FLOW-SIM.md#test-runs-test-variants-and-seeds)).
3. Read the result (next section).
4. To find out what is missing and why, ask the agent to run the
   [Coverage Analyst](#analyzing-a-coverage-record) on the run.

If any selected Target does not use Verilator, the whole run is refused
before anything builds. A coverage run first builds an instrumented simulator,
then runs any Pre-Sim Commands and starts the simulator for its Test Runs.
Coverage runs only in the default `--mode simulate`. `--trace` can be combined
with `--coverage`.

Generated or custom C++ mains, HDL testbenches, and cocotb all work.

<details markdown>
<summary>With a cocotb testbench</summary>

A coverage run gives each Test Run of a
[Cocotb Target](FLOW-SIM.md#cocotb-targets-python-testbenches) its own
simulator process, instead of one process per batch of Test Runs that share a
seed and Test Variant. Its
[Pre-Sim Commands](FLOW-SIM.md#pre-sim-commands-flowssimpre_run_commands)
therefore run once per Test Run, each with one Test in `BOOLEY_TEST_NAMES`.

</details>

### Resuming a coverage run

If a coverage run is interrupted, resume that Target from its `simulation.json`
path (see
[Resuming an interrupted run](FLOW-SIM.md#resuming-an-interrupted-run)):

```bash
booley flow sim --resume-from <simulation.json> --dry-run   # list unfinished work; runs nothing
booley flow sim --resume-from <simulation.json>
```

Do not pass `--coverage` or `--no-waivers` on resume; `simulation.json` restores
the run's coverage and waiver policy.

- **What is kept:** finished Test Runs (including failures) and their raw
  coverage data, the verified original instrumented build, and the frozen Test
  Runs, seeds, thresholds, and waivers. Resuming an already-completed record
  skips execution and merge while preserving the recorded verdict and exit code.
- **What reruns:** unfinished Test Runs, and any interrupted merge or
  `coverage.json` publication (redone from the kept data without rerunning
  tests). If the run stopped before the instrumented build finished, resume
  builds it once and continues.
- **When resume is refused:** Booley exits `2` and prints the exact
  `booley flow sim ... --coverage` command for a fresh run (preserving the
  frozen Test Runs, seeds, and report directory) when the original instrumented
  build fails verification, when a new commit or changes to sources, Tests,
  simulation settings, thresholds, or waivers occur, or when the record was
  written as one whole-Target coverage work item. If the pinned Verilator
  collector is unavailable, fix Verilator and re-run `--resume-from`.

## Reading results

Each Target gets its own **Coverage Record**: the coverage evidence of one
Target in one run. The easiest way to read it is to ask the agent, for example
"What coverage did sim_soc reach?". The agent gets every metric's percentage,
any threshold and whether it was met, and the Coverage Record's location.

A run you start yourself prints a block per Target. Example (Verilator):

```text
sim_soc: simulation PASS · coverage collection COMPLETE · evaluation PASS (Simulation Record …)
  manifest: /work/.booley/build/flow-reports/sim/12/targets/sim_soc/simulation.json
  report: /work/.booley/build/flow-reports/sim/12/report.json
  coverage: line 92.3% · branch 81.0% (min 80%, met) · toggle 64.2%
  Coverage Record: /work/.booley/build/flow-reports/sim/12/targets/sim_soc/coverage.json
```

The first line has three verdicts:

- **simulation**: whether the tests passed, as in
  [Simulation results](FLOW-SIM.md#reading-results).
- **coverage collection**: `COMPLETE`, or `COLLECTOR_ERROR`, `INCOMPLETE` or
  `INCOMPATIBLE` followed by a diagnostic code in brackets. Anything but
  `COMPLETE` means the numbers can't be trusted.
- **evaluation**: whether the thresholds were met. `NOT_REQUESTED` means
  there were none to check, which is the normal case. `FAIL` names the first
  metric that
  missed, for example `evaluation FAIL (branch: observed 1/2 points;
  displayed 50%; minimum 80%)`. `BLOCKED` gives a code, such as an invalid
  [waiver](#coverage-waivers).

The other lines:

- **`manifest`** and **`report`** are the same as in any `sim` run; see
  [Simulation results](FLOW-SIM.md#reading-results). `report` is this run's
  own `sim/<N>/report.json`.
- **`coverage`** is printed only when collection is `COMPLETE`. It lists each
  metric that has points, in the order line, branch, expression, toggle,
  `cover_property`. A metric with points but none eligible (all waived) shows
  `n/a`. A threshold adds its minimum and whether it was `met` or `missed`.
  Percentages are cut off, not rounded, to one decimal (or to the
  decimals of the minimum, if it has more), so `100.0%` always means every
  point is covered and a `met` metric never prints below its minimum.
- **`Coverage Record`** is the Target's `coverage.json`, described
  below. It is printed whatever the collection status, and also for the
  Targets that finished before a run failed or was cancelled.

### Where the numbers are

Each run gets a numbered directory under `build/flow-reports/` in the Booley
Directory (or `--report-dir`), `sim/12/` above. Coverage results are in two
of its files.

**`sim/<N>/report.json`** has each Target's percentages, under
`detail.targets.<target>`:

```json
"sim_soc": {
  "simulation": "pass",
  "collection": "complete",
  "evaluation": "not_requested",
  "coverage_metrics": {
    "line":       {"percent": 98.58, "threshold": null, "met": null},
    "branch":     {"percent": 77.19, "threshold": null, "met": null},
    "expression": {"percent": 79.51, "threshold": null, "met": null},
    "toggle":     {"percent": 88.98, "threshold": null, "met": null}
  }
}
```

`percent` is rounded to two decimals here, so `77.19` is printed as `77.1%` on
the terminal for a metric without a finer minimum. `threshold` and `met` are
filled in when a
threshold is set for that metric. A metric the design has no points for, such as
`cover_property` in a design without `cover property` statements, is left out.

**`sim/<N>/targets/<target>/coverage.json`** is the Coverage Record. Pass
its path to [`booley coverage uncovered`](#finding-uncovered-points) to list
the uncovered points, or to the [Coverage Analyst](#analyzing-a-coverage-record)
to
find out what is uncovered and why.

### How the numbers are counted

- Each test writes its own coverage data, and Booley merges them: a
  [point](#what-is-measured) is covered if any test hit it. Booley keeps which test hit what.
- A metric's percentage is covered RTL points divided by all RTL points.
  Testbench (`tb`-tagged) and generated code are reported but not counted.
  [Coverage waivers](#coverage-waivers) remove their points from the count.
- Points are per instance: a module instantiated four times has four sets of
  points, and each instance must be exercised.
- Only code instantiated under the testbench top has points. Booley warns
  about RTL files that produced no points at all (usually a module that is
  never instantiated). The check is a simple per-file text scan, so it can
  miss a file or flag one by mistake. The warning does not change any number.
- Nothing is merged across Targets or across runs. To measure a combined
  suite, run all its tests in one coverage run.

Simulation results and coverage are judged separately: a failing test can
still produce valid coverage, and a passing suite can miss a threshold. The
exit code covers simulation and collection only:

| Exit | When |
|---:|---|
| `0` | No test failed and coverage was collected. A missed threshold also exits `0`; the result names the missed metric. |
| `1` | A test failed. |
| `2` | Coverage could not be trusted: the run was refused, collection failed, or evaluation was blocked (for example an invalid waiver or the wrong set of tests). |

With several Targets, each Target keeps its own results even when another
Target decides the exit code.

### Finding uncovered points

`booley coverage uncovered` lists every point no test hit. It works in a host
terminal and in the Sandbox; without `--waiver-entries`, it only reads the file
you give it. Pass the `Coverage Record:` path the run printed:

```bash
# In the Sandbox
booley coverage uncovered /work/.booley/build/flow-reports/sim/<N>/targets/<target>/coverage.json
# On the host, from the Project
booley coverage uncovered .booley/build/flow-reports/sim/<N>/targets/<target>/coverage.json
# Only one metric, or one source file, or both
booley coverage uncovered <coverage.json> --metric branch
booley coverage uncovered <coverage.json> --metric toggle --source rtl/fifo.sv
# Ready-to-paste waiver entries with source-line digests
booley coverage uncovered <coverage.json> --waiver-entries
```

It prints one line per uncovered point, sorted by source file, line, and
metric, then a count. Example (Verilator):

```text
rtl/fifo.sv:42  toggle  wr_ptr[2]:1->0  TOP.tb.dut.u_fifo
rtl/fifo.sv:57  branch  else  TOP.tb.dut.u_fifo
2 uncovered points; 1 waived point not listed
```

The columns are the file and line, the metric, which point, and the instance.
Bit 2 of `wr_ptr` on line 42 never fell from 1 to 0 in instance `u_fifo`. For a
`branch` point the third column is the outcome (`if`, `else`, a `case` item);
for an `expression` point, the term combination; for a `line` point, the kind
of block Verilator reports, such as `block`, `if`, `else` or `case`. The
third column can contain spaces, so read the columns by eye rather than
splitting on them.

- Only points that count toward the percentage are listed. Testbench and
  generated code is skipped, and so are [waived](#coverage-waivers) points, which the
  last line counts.
- `--metric` takes `line`, `branch`, `expression`, `toggle`, or
  `cover_property`. `--source` matches the path exactly, and a path that
  matches nothing prints `0 uncovered points`.
- The exit code is `0` whether or not points are uncovered: this is a reader,
  not a gate. It is `2`, with a message naming the file, when the file is
  missing, is not a coverage record, or its point store is damaged. It is also
  `2`, with a message listing the valid metrics, for any other `--metric`
  value, such as `Branch` or `fsm`.
- A run whose coverage collection failed (anything but `COMPLETE` in the
  result) prints a warning first: its list may be incomplete, and is not a
  coverage result.
- `--waiver-entries` prints each uncovered point as a `[[waiver]]` TOML entry
  with its `point_id`, `target`, and `source_lines_sha256` computed from the
  Project's verified RTL source, plus placeholder `reason` and `justification`
  fields ready to paste into a waiver file. Run it from inside the Project
  checkout so it can read the RTL sources. When a source file has changed or is
  missing since collection, the entry comments that `source_lines_sha256` is
  unavailable.
- The path must be the exact `sim/<N>/targets/<target>/coverage.json`, reached
  without passing through symlinked folders.
- For a per-file count, pipe the list:
  `booley coverage uncovered <coverage.json> | awk -F: 'NF > 1 {print $1}' | sort | uniq -c | sort -rn`.

Ask the Developer Agent, which runs the
[Coverage Analyst](#analyzing-a-coverage-record), to explain why points are
uncovered.

## Coverage waivers

Some coverage points can never be hit (dead defaults, tied-off inputs) or are
deliberately out of scope. A waiver removes one such point from the count.
Waivers live as plain per-point TOML entries in your
[waiver directory](#waiver-directory-coveragewaivers). Merging a waiver change
is its approval: reviewers judge every added or edited waiver directly in the
commit diff.

Every coverage run applies current waivers: waived points are reported as
`waived` and left out of the percentages.

- **Stale entries only warn.** Each entry binds to one point and hashes its RTL
  source lines (`source_lines_sha256`). An entry becomes stale when its point
  belongs to another RTL file, is not scorable, names an unknown Target, or
  when those source lines change. For an entry that sets `target`, it also
  becomes stale when its point is absent from that Target's Coverage Record;
  because a `point_id` encodes line numbers, inserting or deleting lines in an
  RTL file stales Target-scoped waivers on lines below the edit. (An entry
  without `target` is skipped silently when a Target's Coverage Record lacks
  that `point_id`.) A stale entry is ignored with a warning in the report;
  other valid entries still apply.
- **File-level errors block evaluation.** A malformed TOML file, an unsupported
  schema (including an unconverted `booley.coverage-waivers/v1` file), an
  unknown or missing field, a duplicate point-and-Target entry, or a symlink in
  the waiver directory blocks evaluation and exits `2`. Fix the file, or rerun
  with `--no-waivers`.

How to add a waiver:

1. Find the point's `point_id` and `source_lines_sha256`. Run
   `booley coverage uncovered <coverage.json> --waiver-entries` to print
   ready-to-paste `[[waiver]]` entries, or ask the Developer Agent to run the
   [Coverage Analyst](#analyzing-a-coverage-record), which reports screened
   Waiver Candidates with each point's `point_id` and `source_lines_sha256`.
2. Add the `[[waiver]]` entry to the mirrored `.toml` file in your
   [waiver directory](#waiver-directory-coveragewaivers), filling in `reason`
   and `justification`. Either you or the Developer Agent can write the entry.
3. Rerun coverage to confirm the point is reported as `waived`.
4. Review the waiver diff before merging.

In a
[Measurement Report](METRIC-DRIVEN-DEVELOPMENT.md#read-the-measurement-report),
**Changed files** lists any coverage waiver file modified since the Base commit
and turns the report header amber with `coverage waivers changed` so reviewers
see it; it never changes the exit code or metric verdicts.

### Converting `booley.coverage-waivers/v1` files

Coverage runs refuse files with `schema = "booley.coverage-waivers/v1"` and
name the converter command. Run:

```bash
booley coverage convert-waivers
```

The converter rewrites each `booley.coverage-waivers/v1` file in the waiver
directory as `booley.coverage-waivers/v2` per-point entries. Entries whose RTL
file matches the recorded digest are carried with fresh `source_lines_sha256`
digests; entries whose RTL file changed or is missing are dropped and printed
so you can re-author them if still needed. A file with no carried entries is
deleted after its dropped entries are printed. Non-TOML files in the waiver
directory are left untouched and listed so you can remove them if unused.

## Analyzing a Coverage Record

The **Coverage Analyst** is a Specialist that explains one Coverage Record:
what is uncovered, the likely reasons, which tests to add, and which points
look like Waiver Candidates. Ask the agent, for example "Why is
branch coverage on sim_soc so low?". Its model only reads the evidence: it
never runs simulation or writes waivers. Screened Waiver Candidates include
each point's `point_id` and `source_lines_sha256` (when verified sources are
available) as advice for writing a waiver entry. Pick its model like
any Specialist's, under [`[models]`](CONFIG.md#model-selection-models).

To run it yourself inside the Sandbox, pass the Target's
[`coverage.json`](#reading-results):

```bash
booley specialist coverage_analyst --record <path to coverage.json>
```

It prints its hypotheses, recommendations and limitations, then the path of
the report it saved.

## Disk space

Coverage runs are large: each one keeps a raw Verilator database per Test Run
plus a merged one, often tens of megabytes per test. Booley never deletes
them; see [Cleaning up reports](FLOW_REFERENCE.md#cleaning-up-reports).

## Configuration

Coverage is collected only when a run asks for it; no setting turns it on.
Other Simulation settings are on the
[Simulation page](FLOW-SIM.md#configuration-flowssim).

### Testbench settings in the `.core`

Two optional settings live with the Target in its `.core` file:

```yaml
targets:
  sim_counter:
    flow: sim
    flow_options:
      tool: verilator
      booley:
        coverage:
          reset_included: false
          custom_main_hooks: [start_hook, write_hook]
```

- `reset_included` (default `true`) counts initialization and reset. Set it to
  `false` to leave reset out; each test must then call
  `booley_coverage_start()` exactly once after reset.
- `custom_main_hooks` is only for Targets with your own C++ `main`. Declare
  `write_hook` and call `booley_coverage_write()` exactly once on every normal
  exit path. With `reset_included: false`, also declare `start_hook` and call
  start before write; `start_hook` is invalid when reset is included.

Booley reports unknown, duplicate, or missing hooks as errors.

### Waiver directory (`[coverage.waivers]`)

Configure where waiver files live in `booley.toml`:

```toml
[coverage.waivers]
anchor = "project_data_repository"
directory = "coverage-waivers"
```

`anchor` is `project_data_repository` (`config/` in the Booley Directory) or
`rtl_repository` (the RTL repository). `directory` is a relative path below it.

The directory may be absent until you add the first waiver: coverage then runs
with no waivers, and its report notes that the directory does not exist. Only
`.toml` files inside the directory are read as waiver files; non-TOML files are
ignored.

Waiver files mirror RTL paths: waivers for `rtl/counter.sv` go in
`coverage-waivers/rtl/counter.sv.toml`. A file looks like this:

```toml
schema = "booley.coverage-waivers/v2"

[[waiver]]
point_id = "<point id from --waiver-entries or the Coverage Analyst>"
target = "acme:demo:counter:1#sim_counter"
reason = "excluded"
justification = "Reserved behavior is intentionally excluded."
source_lines_sha256 = "sha256:<digest from --waiver-entries or the Coverage Analyst>"
```

- `point_id` identifies the exact Coverage Point in the mirrored RTL file.
- `target` is optional. Omit it to apply the waiver to every Target that
  compiles that RTL file, or set a Target identity to scope it to one Target.
- `reason` is `excluded` (out of scope) or `unreachable`.
- `justification` is a non-empty explanation of why the point need not be
  covered.
- `source_lines_sha256` is the SHA-256 digest of the point's source lines. Get
  it from `booley coverage uncovered <coverage.json> --waiver-entries` or from
  a Coverage Analyst report.
