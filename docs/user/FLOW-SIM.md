# Simulation (`sim`)

The simulation Flow, `sim`, simulates your design with one of the supported
simulator EDA tools: Verilator or Icarus (see
[Supported EDA tools](SUPPORTED-EDA-TOOLS.md)). Each simulation Target picks its
simulator and kind of testbench (HDL or cocotb) and declares the Tests to run;
`sim` reports which ones passed. Use it to check that a change still passes its
tests, to reproduce a failure with a waveform, or, with an
[elaboration check](#elaboration-checks), to see quickly whether the design
still compiles. It does not catch style problems or estimate area and timing:
use [Lint](FLOW-LINT.md) and [ASIC synthesis](FLOW-SYNTH.md) for those.

What all Flows share (choosing Targets, common options, live progress, exit
codes) is in [Running Flows](FLOW_REFERENCE.md). How to declare a Target's
Tests, Test Variants and seeds is in [`tests.toml`](TESTS.md); measuring how much RTL
the tests exercise is in [Coverage](COVERAGE.md); checking that the tests
catch planted bugs is the job of the Mutation Flow, see
[Mutation testing](FLOW-MUTATION.md).

## Running a simulation

1. Check that the Project has a simulation Target (`booley targets --for sim`
   lists them) and that its Tests are declared. Project Setup normally does
   both; see [Adding a Test](#adding-a-test) to add one yourself.
2. Ask the Developer Agent to run the tests, naming the Target and, if you
   want, the tests:

    > *"Run simulation: all tests on the `sim_soc` Target."*
    >
    > *"Run the `irq` and `reset` tests on the `sim_soc` Target."*
    >
    > *"Run the `stress` test with 20 random seeds on the `sim_soc` Target."*

3. The agent reports each Test Run as passed or failed. When a test fails, it
   reads that Test Run's log, and it can rerun that one Test Run with the same
   seed and a waveform to find the cause:

    > *"Rerun the failing seed with a waveform and find out why it fails."*

4. To find out what the waveform shows, see
   [Viewing waveforms](USAGE.md#viewing-waveforms).

To reproduce a run yourself inside the Sandbox:

```bash
booley flow sim --target sim_soc                        # all tests for this Target
booley flow sim --target sim_soc --test reset --test irq
booley flow sim --target sim_soc --test stress@x20      # 20 random seeds
booley flow sim --target sim_soc --test irq --trace     # with a waveform
booley flow sim --target sim_soc --mode elab-only       # compile only
```

Every option: `booley flow sim --help`, or the
[CLI reference](CLI-REFERENCE.md#booley-flow-sim).

### Adding a Test

1. Ask the agent to add the test, for example *"Add a test for FIFO overflow
   to the `sim_soc` Target."* The agent writes the testbench code and registers
   the Test name in [`tests.toml`](TESTS.md).
2. The agent runs `booley doctor`, which checks `tests.toml` and names the
   entry and the rule for any mistake.
3. Ask the agent to run it: *"Run `fifo_overflow` on `sim_soc`."* A run of the
   whole Target includes it from now on.

### Test Runs, Test Variants and seeds

`--test` selects [Test Runs](TESTS.md#seeds-seed-default_seed): one
[Test Variant](TESTS.md#test-variants-variants) at one seed, named
`test+variant@seed`. It accepts:

| You write | Booley runs |
|---|---|
| `stress` | The Test's default Variant at the Target's Default Seed (`1` unless [`default_seed`](TESTS.md#seeds-seed-default_seed) says otherwise). |
| `stress+soak` | The Variant `soak` at the Default Seed. |
| `stress@42`, `stress+soak@42` | That Variant with seed 42 (1 to 2147483647). |
| `stress@x20`, `stress+soak@x20` | 20 Test Runs of that Variant, each with a different random seed. N is 1 to 1000. |

`--seed 42` gives every selected Test Run seed 42; `--seed random` draws a
separate seed for each. Booley picks every seed before the run starts, so a
report always names the seed that ran.

Without `--test`, Booley runs the default Variant of every Test at the Default
Seed, minus the Tests in [`skip`](TESTS.md#skipping-known-bad-tests-skip).
Naming Tests runs exactly those, skipped or not.

Each run stands alone: Booley does not name or schedule regressions, compare
results across runs, or group related failures.

One request runs at most 1000 Test Runs of one Target (999 with `--coverage`);
Booley checks the request before anything builds.

By default each attempt runs in its own
[Run View](#sim-working-directory-flowssimrun_cwd), so a Target's Test Runs run
in parallel, up to one per CPU core, while their memory reservations fit the
Memory Budget (see [Jobs & concurrency](CONFIG.md#jobs--concurrency-jobs)). A
`--coverage` run always runs its Tests one at a time. On a
[Cocotb Target](#cocotb-targets-python-testbenches), Tests with the same seed,
Variant arguments, and environment run as one batch in one simulator process.

## Reset and X checking

Verilator Targets only, with an HDL or a cocotb testbench. A reset and X check
can find state that the design reads before it writes it, typically a flop
missing from the reset. A normal Verilator run starts every variable at zero,
so the bug stays hidden when zero is also the reset value. A run with the
`xinit` [Test Variant](TESTS.md#test-variants-variants) starts
unreset state at random values instead.

On such a Target, a new scaffold gives each Test an `xinit` Variant, and Project
Setup gives one to the reset and smoke Tests (or to the first Test, when it
can't identify either). Both also add `--x-assign unique` and
`--x-initial unique` to the Target's Verilator options.

1. Ask the agent, for example:

    > *"Run the `reset` test with `xinit` at 8 seeds on the `sim_soc` Target."*

2. Each seed is recorded. When a Test Run fails, rerun its name, such as
   `reset+xinit@42`, and Booley repeats it exactly.

Inside the Sandbox:

```bash
booley flow sim --target sim_soc --test reset+xinit@x8   # 8 random seeds
```

To check another Test, ask the agent to add `xinit` to it.

Limits:

- The check is probabilistic: at one seed, missing reset state can happen to
  start at a value that passes. Run several seeds.
- It is not X-propagation, and it does not model X-optimism in `if` and `case`.
- HDL testbench variables and memories start at random values too, so an HDL
  testbench that relies on them starting at zero must initialize them.
- A custom C++ `main()` must pass the command-line arguments to Verilator
  (`commandArgs`) before it builds the model.
- With `--x-assign unique`, an explicit `X` in the design or testbench takes a
  value picked from the run's seed in every run, plain runs included.

A Project may also add an all-ones Variant, which passes
`+verilator+rand+reset+1`.

## Cocotb Targets (Python testbenches)

A **Cocotb Target** is a sim Target whose testbench is a
[cocotb](https://www.cocotb.org/) Python module instead of HDL. Setting
`cocotb_module` in the Target's flow options is all it takes:

```yaml
filesets:
  rtl:
    files:
      - rtl/counter.sv: {file_type: systemVerilogSource}
  tb:
    files:
      - tb/test_counter.py: {file_type: user, copyto: test_counter.py}
      # multi-file TBs: copyto keeps the package layout
      - tb/helpers/util.py: {file_type: user, copyto: helpers/util.py}
    tags: [tb]                       # required, as for an SV testbench

targets:
  sim_cocotb:
    flow: sim
    flow_options:
      tool: icarus                   # icarus | verilator
      cocotb_module: test_counter    # this makes it a Cocotb Target
      iverilog_options: [-g2012]     # SystemVerilog sources need -g2012
      timescale: 1ns/1ps
    filesets: [rtl, tb]
    toplevel: counter                # what the Python TB attaches to
```

```toml
# .booley/config/tests.toml
[sim_cocotb]
tests = ["test_reset", "test_basic"]   # cocotb test IDs
```

How it differs from an SV Target:

- **`toplevel` is the module the Python testbench drives.** Usually that is
  the DUT itself. A DUT with SystemVerilog interface ports needs a thin HDL
  wrapper that instantiates the interfaces and the DUT, because cocotb's bus
  models bind to interface instances; then the wrapper is the `toplevel`.
- **`tests.toml` lists cocotb test IDs.** A plain test's ID is its function
  name. A test generated by `TestFactory`, `generate_tests`, or
  `@cocotb.parametrize` has one rendered ID per case (for example
  `run_test_tx/ifg=12`), not the function name. Doctor can't check these IDs
  ahead of time; a wrong one comes back inconclusive when the test runs, with a
  reason that names this rule.
- **No `select` or `seed` template in `tests.toml`.** Booley picks tests and
  seeds through cocotb's own environment variables (and also passes
  `+verilator+seed+<seed>` on Verilator); a `select` is a setup error. On
  Verilator, Test Variants (such as `xinit`) may pass runtime plusargs (`+...`)
  and environment variables; on Icarus, they carry environment variables only.
  See [Test Variants](TESTS.md#test-variants-variants) and
  [Seeds](TESTS.md#seeds-seed-default_seed).
- **Pass/fail comes from cocotb's `results.xml`**, not from
  [sentinels](#passfail-sentinels-and-cycle-counts). A missing
  or truncated `results.xml` is *inconclusive*, never a pass. RTL assertion
  output is still checked.
- **One test module per Target.** A second module is a second Target, and
  build variants (a `-D` set per hardware flavour) multiply that. Rather than
  the full matrix, a common choice is every module on the default variant,
  plus only the modules that exercise the difference on the other variants.
- **Icarus or Verilator only.** Commercial simulators can't run Cocotb Targets.

## Reading results

The run ends with a block per Target: its verdict (`PASS`, `FAIL`, `ERROR` or
`INCONCLUSIVE`, see below), the paths to its Simulation Record
(`simulation.json`) and the report,
and for a failure the end of the simulator output. The Test Runs are listed
when there is more to say than "everything passed at the Default Seed" (a
failure, another seed or Variant, a Test that ran more than once, or a
[`--trace`](#waveforms) run that saved a waveform). Each failed Test Run comes
with a command that reruns it with the same seed, and every Test Run that did
not pass names its log.

Example (Verilator, a `--trace` run):

```text
sim_soc: FAIL (Simulation Record 3f2a9c1e-…)
  manifest: /work/.booley/build/flow-reports/sim/12/targets/sim_soc/simulation.json
  report: /work/.booley/build/flow-reports/sim/12/report.json
  <end of the failed test's simulator output>
  Test Runs: 2 (1 passed, 1 failed)
    PASS         stress+soak@1804289383
      waveform: /work/.booley/build/flow-reports/sim/12/targets/sim_soc/record/work-items/0001-…/attempts/0001-…/execution-evidence/trace.fst
    FAIL         stress+soak@846930886
      log: /work/.booley/build/flow-reports/sim/12/targets/sim_soc/record/work-items/0002-…/attempts/0001-…/execution-evidence/run.log
      waveform: /work/.booley/build/flow-reports/sim/12/targets/sim_soc/record/work-items/0002-…/attempts/0001-…/execution-evidence/trace.fst
  Rerun a failed Test Run with the same seed:
    booley flow sim --target sim_soc --test=stress+soak@846930886
```

A `--trace` run names the waveforms and lists the Test Runs even when all of
them passed. A card prints paths for at most eight Test Runs, failures first;
the Simulation Record holds the rest. A
[Cocotb Target](#cocotb-targets-python-testbenches) with no Tests in
`tests.toml` runs its test functions as one batch, so its card prints one rerun
command for the whole batch at that seed.

The paths:

- **`manifest`** is the Target's `simulation.json`, its results and resume
  file. Pass it to `--resume-from` to
  [resume an interrupted run](#resuming-an-interrupted-run). A Test Run that
  was resumed names the files of the attempt that finished.
- **`report`** is the run's own `report.json`. Booley also keeps a copy of the
  newest run's report at `build/flow-reports/sim.json`; the next run overwrites
  it.
- **`log`** is the full simulator output of a Test Run that did not pass,
  unless it never started a simulator (a build failure, for example). A Test
  Run that passed prints no log path.
- **`waveform`** is the [waveform](#waveforms) a `--trace` Test Run saved,
  printed under passing Test Runs too.

The Test Runs of one [Cocotb Target](#cocotb-targets-python-testbenches) run as
a batch, so they share one log and one waveform, except under `--coverage`,
where each Test Run has its own simulator process. Each run has its own
numbered directory (`sim/12/` above; see
[Running Flows](FLOW_REFERENCE.md#reading-results)).

Each Test Run gets one verdict:

| Verdict | Meaning | Exit |
|---|---|---:|
| Pass / fail | An HDL testbench passes or fails by the [message it prints](#passfail-sentinels-and-cycle-counts). [Error and assertion messages](#passfail-sentinels-and-cycle-counts) in the output fail a test even when it printed its pass message, and so does a nonzero simulator exit code. A test also fails when it reads a `$readmemh` file that is missing and not declared in the Target (reported as `missing_input`; [declare it with `copyto`](TARGETS.md#design-description-core)), or when a [Pre-Sim Command](#pre-sim-commands-flowssimpre_run_commands) preparing it fails or times out. | `0` / `1` |
| Inconclusive | The simulator exited with code `0` without printing a pass or fail message, or a `--trace` run produced no usable waveform. It never counts as a pass. | `1` |
| Timeout | The simulation ran past its time limit (`timeout_ms`, ten minutes by default). It counts as a failure: look for a deadlock in the RTL or testbench, or raise the limit if the test really needs longer. | `1` |
| Error | An infrastructure problem stopped the test, such as a build timeout, a build failure with no recognised design error, a missing tool, or Pre-Sim Commands that can't start; the result says nothing about the design. An RTL compile error or a simulator crash is a failure instead. | `2` |

On a [Cocotb Target](#cocotb-targets-python-testbenches), the verdict comes
from cocotb's result file; error and assertion messages in the output still
fail a test, and so does a nonzero simulator exit code.

If every Test Run comes back inconclusive, the testbench prints no
[sentinel](#passfail-sentinels-and-cycle-counts) that Booley looks for.

## Pass/fail sentinels and cycle counts

A simulation that exits with code `0` hasn't necessarily passed: a testbench
can call `$finish` early or never check anything. So for an HDL testbench
Booley looks for a pass or fail message, a **sentinel**, in the simulator
output. By default these are `[SIM_RESULT] PASSED` and `[SIM_RESULT] FAILED`:

```systemverilog
$display("[SIM_RESULT] PASSED");
```

If your testbench already prints its own messages, declare them instead of
editing a testbench you don't own:

```toml
[flows.sim]
pass_sentinels = ["ALL TESTS PASSED."]
fail_sentinels = ["ERROR!", "TIMEOUT"]
```

Your lists replace the defaults. When both a pass and a fail sentinel appear,
the test fails. A [Cocotb Target](#cocotb-targets-python-testbenches) takes its
verdicts from cocotb, so pass and fail sentinels don't apply to it.

**Error and assertion messages.** A pass sentinel isn't enough on its own.
A test also fails, on any simulator and testbench kind, when its output
contains `$error`, `$fatal`, `] Error:` or `Fatal:`, a line with `Assertion`
and `FAILED` or `ERROR`, or a line starting with `ERROR: `. This catches SVA
assertions that fire while the testbench still reports success. If your
testbench prints such words as ordinary text, reword those messages.

**Cycle counts.** Cycle count is the performance number for RTL work: a
faster divider or a better branch predictor shows up as fewer cycles for the
same test. The simulator can't tell Booley that number, because only the
testbench knows which cycles count (say, from the benchmark's start to its
end, not the reset sequence). So the testbench reports it by printing
`[SIM_CYCLES] <test> <count>`, for example `[SIM_CYCLES] coremark 12345`.
Without it, Booley has no cycle count for the test.
`cycle_sentinels` replaces that prefix with one your testbench already prints,
such as `["CoreMark completed in:"]` for `CoreMark completed in: coremark 12345`.
Counts appear as `cycles=N` on the verdict card and in the report, for a
[Cocotb Target](#cocotb-targets-python-testbenches) too.

## Custom metrics

To track another number your testbench knows, such as
instructions per cycle or a peak queue depth, declare it in
`.booley/config/metrics.toml`:

```toml
[sim_metrics.ipc]
better = "higher"      # or "lower"
unit = "instr/cycle"   # optional

[sim_metrics.queue_depth]
better = "lower"
sentinel = "Peak queue depth:"  # optional: a line your testbench already prints
```

The testbench reports the value as `[SIM_METRIC] <test> <metric> <value>`,
for example `[SIM_METRIC] coremark ipc 0.92`. With a `sentinel` it prints that
text instead, followed by `<test> <value>` at the end of the line. The test
name is optional in both forms, and the value is an integer or a decimal
number.

Values appear as `ipc=0.92` beside `cycles=N` on the verdict card and in the
report. A test needs exactly one such line of its own; otherwise it has no
value, and `booley measure` says why. To bound a custom metric, see
[Write `metrics.toml`](METRIC-DRIVEN-DEVELOPMENT.md#write-metricstoml).

## Waveforms

Ask the agent to rerun a failing test with a waveform, or pass `--trace`.
Then ask the agent what happened in that run, for example why a test failed
or when a signal changed, and it answers by reading the waveform with B-Wave.
A traced run that produces no fresh, readable waveform is inconclusive rather
than passing silently. The card names each Test Run's waveform; see
[Reading results](#reading-results).

A traced run also registers its waveforms as B-Wave sessions, so queries need
no trace path. Each traced Target becomes session `@<target>`, so
`bwave @<target> list` reads it. The session points at the waveform of the
last Test Run that did not pass if any, else of the last Test Run. The last
Target's waveform also becomes the default session, so `bwave list` alone reads
the newest trace. Each checkout, the main checkout or a linked worktree, keeps
its own sessions in its Booley Directory, so `@<target>` and the default session
are that checkout's latest traced run, and a new worktree starts with none. A
failure to register never changes the run's result.

Booley stores every waveform as FST, a compact format that B-Wave and common
viewers (GTKWave, Surfer) read. An FST file from the simulator is used as
it is; a VCD file is converted to FST for you. How tracing is switched on, and
when the conversion runs, depends on the simulator.

With Icarus, Booley adds its own waveform dump module, so the testbench needs
no changes; Icarus writes a VCD, and Booley converts it after the run.

<details markdown>
<summary>With Verilator</summary>

Booley builds with tracing and passes `+trace` and `+tracefile=<file>` to the
simulation, which the Target's C++ `main()` must handle. A Target built with
`--trace-fst` writes FST directly. Otherwise the dump is VCD, converted while
the test runs, so the full VCD never lands on disk.

If your `main()` takes other options, declare them in `trace_args`.
`{file}` becomes the waveform path, and the list replaces the default pair.
Without it, a binary that doesn't know `+trace` ignores it and writes an empty
waveform:

```toml
[flows.sim]
trace_args = ["--trace={file}"]
```

</details>

On a [Cocotb Target](#cocotb-targets-python-testbenches) Booley drives the dump
itself, writes the VCD and converts it after the run; see
[Tracing a Cocotb Target](#tracing-a-cocotb-target).

If an HDL testbench writes its dump to a fixed file name of its own, tell
Booley where to find it:

```toml
[flows.sim]
trace_files = ["fpu.vcd"]   # .fst also works; globs are allowed
```

Booley looks for each entry in the
[run directory](#sim-working-directory-flowssimrun_cwd), then the trace
directory, then the build directory, and only when its own waveform file is
missing. The file must be written by the current run. An FST file is used as it
is. A VCD file of any size is converted after the run, within the
`trace_convert_timeout_ms` budget. If the conversion fails or runs out of time,
the run reports a trace incident and keeps the VCD for diagnosis. A failing
simulation stays failed and a passing one is reported inconclusive (no
waveform to query); neither becomes a timeout. Dump FST instead, or raise
`trace_convert_timeout_ms`, when conversion is too slow.

A literal relative `.vcd` entry inside the run directory is converted while the
test runs, so no VCD is left on disk, and none is kept when that conversion
fails; every other entry is converted after the run as above.

### Tracing a Cocotb Target

`booley flow sim --target <target> --trace` works on a Cocotb Target with no
trace setup in the `.core`. The simulator writes a VCD, and Booley converts it
to FST after the run. If the conversion fails, the VCD is kept as `trace.vcd`
in the Target's simulation work directory, next to the error output.
[`[flows.sim].trace_args`](#waveforms)
has no effect here: Booley drives the dump itself.

On Verilator, `verilator_options` may contain `--trace` or `--trace-vcd`, or no
trace flag at all. `--trace-fst` is refused: replace it with `--trace` and
remove any `-DVM_TRACE_FMT_FST` define.

## Elaboration checks

`--mode elab-only` compiles, elaborates and links the simulator without running
any tests: a fast "does it still build?" check.

`--mode elab-only-standalone` also elaborates each reusable RTL module on its
own. This catches a module that compiles only thanks to a define or include
that the Target happens to supply. Each module is elaborated with the
simulator of every selected Target that uses it, together with only the
package and interface files of those Targets. A module shared by Targets with
different simulators is compiled once per simulator. A parse error from the
Target's own compiler is a design failure (exit `1`) and the report names the
compiler.

Both modes skip Pre-Sim Commands, and refuse options that only make sense when
tests run, such as `--test`, `--trace` and `--no-kill`. A compile error in the
RTL exits `1`; a tool, setup or timeout problem exits `2`.

## Resuming an interrupted run

For a long run, such as a multi-hour regression, resuming saves re-running the
tests that already finished. For a short run, just start it again.

Every run records its plan and results in a Target's `simulation.json`. The CLI
prints each Target's `simulation.json` path before it starts, and the verdict
card repeats it. Ask the Developer Agent to resume the run, or:

```bash
booley flow sim --resume-from <simulation.json> --dry-run   # list the Test Runs still to run; runs nothing
booley flow sim --resume-from <simulation.json>
```

- `simulation.json` fixes the Target, the Test Runs with their seeds, the mode,
  coverage and tracing, so you can't give those options again. A resumed
  `--seed random` or `@xN` run keeps the seeds it drew at the start. Timeout
  and output options may change.
- One resume continues one Target. For a run of several Targets, resume each
  unfinished Target's `simulation.json`.
- Only Test Runs without a result run again. They run on the read-only build
  the original run kept, and resume never rebuilds it (a run stopped before
  its build finished builds once). It refuses (exit `2`) and
  prints the command for a fresh run when that build was deleted or replaced,
  its files changed, the run comes from a Booley version that kept no build,
  or finished Test Runs ran on another build (a run an earlier Booley version
  resumed). `--dry-run` refuses the same way.
- A `--coverage` run resumes per Test Run and finishes an interrupted merge
  without rerunning tests; see
  [Resuming a coverage run](COVERAGE.md#resuming-a-coverage-run).
- A test with a recorded result is finished, even if it failed. Resume never
  re-runs failures; start a new run for that.
- Resume refuses (exit `2`) after a new commit, or when the Target's sources,
  Tests or simulation settings have changed since the original run: start a new
  run. For uncommitted changes the refusal names what changed and prints the
  command. A moved checkout or a changed simulator refuses too.
- If you remove `run_cwd` from `booley.toml`, a resume still runs in the run
  directory the original run used.
- Don't edit Simulation Record files by hand: resume checks that they are
  intact.
- On a [Cocotb Target](#cocotb-targets-python-testbenches) outside coverage,
  the unit of work is the whole batch (every test that shares a seed and Test
  Variant). Finished batches are skipped; an interrupted batch reruns all its
  tests. Under `--coverage`, each Cocotb Test Run runs and resumes on its own.

## Pre-Sim Commands (`[flows.sim].pre_run_commands`)

Some tests need a non-RTL build step before the simulation starts, typically a
CPU core whose testbench loads firmware compiled for each test. Declare that
step as **Pre-Sim Commands**: shell lines that Booley runs inside the Sandbox
immediately before each simulator process. That is once per Test Run.

```toml
[flows.sim]
pre_run_commands = ["make -C tests build_case CASE=$BOOLEY_TEST_NAME"]
```

For a [Cocotb Target](#cocotb-targets-python-testbenches), the commands run
once per batch; under [`--coverage`](COVERAGE.md#collecting-coverage), once per
Test Run, with that one Test in `BOOLEY_TEST_NAMES`.

The commands run in the Project Root, not in `run_cwd`: write paths relative to
the Project Root, or `cd "$BOOLEY_RUN_CWD"` first. Nothing creates output
directories for you, so `mkdir -p` any you write into. Booley exports:

| Variable | Value |
|---|---|
| `BOOLEY_TARGET` | The Target being run. |
| `BOOLEY_TEST_NAME` | The Test, when exactly one Test is being prepared. |
| `BOOLEY_TEST_NAMES` | The Tests being prepared, space-separated. |
| `BOOLEY_TEST_RUN_NAMES` | The Test Runs being prepared (`stress+soak@42`), space-separated. |
| `BOOLEY_TEST_RUN_NAME`, `BOOLEY_TEST_VARIANT`, `BOOLEY_TEST_SEED` | The Test Run, its Variant and seed, when exactly one Test Run is prepared and it has them. |
| `BOOLEY_RUN_CWD` | The directory the simulation runs in: the attempt's Run View (or the relative `run_cwd` subdirectory inside it), or the configured templated or absolute `run_cwd`. |
| `BOOLEY_PROJECT_ROOT`, `BOOLEY_DIR` | The Project Root of the checkout being simulated and that checkout's own Booley Directory (`/work/.booley` for the main checkout inside the Sandbox). |
| `BOOLEY_SIM_EDA_TOOL` | The simulator: `verilator` or `icarus`. |

For example, to build different firmware per Test Variant:

```toml
[flows.sim]
pre_run_commands = [
  "make -C tests build_case CASE=$BOOLEY_TEST_NAME FLAVOUR=${BOOLEY_TEST_VARIANT:-plain}",
]
```

The commands get their own fixed ten-minute limit, separate from the
simulation's. If they fail or time out, the tests they were preparing fail
with the command's output, and the run goes on with the next test. Each firing
is listed in the report with its exit status and duration, `--dry-run` shows
where the commands will run, and `booley doctor` checks their format.

Each firing gets its own empty `TMPDIR`, deleted when the firing ends, before
the tests it prepared run: keep files the tests read under `$BOOLEY_RUN_CWD`
or the Project.

The commands can't change the simulator build: they run after it is built and
see only run-time inputs, so the build can be reused across tests. A step that
changes what gets compiled, such as generating RTL or a header the RTL
includes, belongs in a FuseSoC `generators:` entry of the Target's `.core`.

Because Test Runs execute in parallel, Pre-Sim Commands of the same Target take
turns by default (`pre_sim_concurrency = "per-target"`) so parallel firings
don't race on shared build files. Set `pre_sim_concurrency = "per-test"` when
your commands are safe to overlap across different Tests of the same Target.

To reuse Pre-Sim Command output across attempts without writing into the
checkout, build shared outputs under `$BOOLEY_DIR/build/pre-sim` (for
example `$BOOLEY_DIR/build/pre-sim/fw-cache`) and copy or link what the Test
reads into `$BOOLEY_RUN_CWD`.

For a setup step that runs per checkout rather than before every test, use
the [worktree setup hook](CONFIG.md#worktree-setup-hooks-booleyconfighooks)
instead.

## Sim working directory (`[flows.sim].run_cwd`)

By default each simulation attempt runs in its own **Run View** under the
Booley Directory. Booley links top-level Project entries except the Booley
Directory and untracked or ignored top-level files, and gives each attempt its
own working directory (plus private paths for `copyto` inputs and declared
trace files).

Files the testbench writes in its working directory stay inside the attempt's
Run View instead of the Project Root. Booley removes each Run View once its
attempt finishes; logs, waveforms, and reports stay in the run's report
directory (see [Reading results](#reading-results) and
[Waveforms](#waveforms)).

A testbench that loads vectors or firmware with relative paths (`data/…`,
`../fw/…`) can point `run_cwd` at the subdirectory those paths are relative to,
usually the testbench directory:

```toml
[flows.sim]
run_cwd = "tests/work"   # relative to the Project Root
```

A relative literal `run_cwd` runs each attempt in its own Run View with that
subdirectory as its working directory. `run_cwd` itself must not contain a `..`
component: Booley refuses it before running. Paths the testbench opens from
there, such as `../fw/…`, work inside the Run View. The directory must already
exist in every checkout: Booley doesn't create it, so commit a placeholder file
such as `.gitkeep`.

On Windows, if symlinks cannot be created in the Booley Directory, Booley warns
and falls back to running attempts one at a time in the shared directory (the
Project Root or the literal `run_cwd`); see
[Windows support](INSTALL.md#windows-support).

Other `run_cwd` forms:

- **Templated (`{attempt}`, `{target}`, `{test}`, `{record}`):** e.g.
    `run_cwd = "runs/{attempt}"`. Booley creates the expanded directory, copies
    only the Target's [`copyto` files](TARGETS.md#design-description-core) into
    it, and removes it afterwards. Templates with `{attempt}` or `{test}`
    isolate attempts; templates without either (such as `runs/{target}`) share
    a directory and run Tests one at a time.
- **Absolute path:** shared across attempts, so Tests run one at a time.

Because each attempt runs in a Run View under the Booley Directory, a testbench
must not rely on:

- Relative paths with `../` that escape above the Run View.
- Top-level files created in the Project Root by something else during the run,
    or untracked top-level files.
- Isolation for writes inside a linked top-level directory: those writes reach
    the checkout.

## Build reuse

A repeat Verilator run skips the build when nothing that goes into it has
changed: sources, cores, toolchain, flags and environment. Icarus builds
again on every run, and a [Cocotb Target](#cocotb-targets-python-testbenches)
always rebuilds. Each Target's result says why a build was or wasn't reused.

## Verilator builds

Verilator turns the design into C++ that has to be compiled, which is often the
slowest part of a run. Booley compiles with the Job's share of the Sandbox's
CPU cores ([`[jobs]`](CONFIG.md#jobs--concurrency-jobs); a `-j` in the Target's
`make_options` overrides it), and with a compiler cache shared by every
checkout of the Project, sized by `[flows.sim.compiler_cache]`. The cache
lives under `/work/.booley/common/.runtime/compiler-cache/ccache`; inside the
Sandbox, `CCACHE_DIR=<that path> ccache --show-stats` inspects it and
`ccache --clear` empties it. Without ccache the build warns and compiles
without it.

## Configuration (`[flows.sim]`)

Simulation settings live in `.booley/config/booley.toml`. All are optional; the
values shown are the defaults. Coverage settings are on the
[Coverage](COVERAGE.md) page, and the Tests themselves are in
[`tests.toml`](TESTS.md).

```toml
[flows.sim]
# enabled = true                     # see CONFIG.md
# timeout_ms = 600000                # time limit per simulation (10 minutes)
# build_timeout_ms = 3600000         # time limit per simulator build (1 hour)
# trace_convert_timeout_ms = 1800000 # time limit for converting a run's VCD to FST (30 minutes)
# pass_sentinels = ["[SIM_RESULT] PASSED"]    # see Pass/fail sentinels
# fail_sentinels = ["[SIM_RESULT] FAILED"]
# cycle_sentinels = ["[SIM_CYCLES]"]
# run_cwd = ""                       # unset: each attempt runs in its own Run View
# pre_run_commands = []              # see Pre-Sim Commands
# pre_sim_build_access = "immutable" # the only accepted value
# pre_sim_concurrency = "per-target" # or "per-test" to overlap Pre-Sim Commands across Tests
# trace_args = ["+trace", "+tracefile={file}"]   # Verilator; see Waveforms
# trace_files = []                   # see Waveforms
# max_rundir_bytes = 5368709120      # stop a run that writes more than 5 GiB; 0 = off
# sim_time_grace_s = 180             # cocotb: stop a run whose clock never starts; 0 = off

[flows.sim.compiler_cache]
# enabled = true
# max_size = "5G"                    # M, G, Mi or Gi; trimmed after each build, not a hard limit
```

### Timeouts

`timeout_ms` (or `--timeout` for one run) limits each simulation, and in
`elab-only-standalone` mode the module sweep. A simulation that runs out of
time is a test failure (exit `1`); a sweep that runs out of time exits `2`.
`build_timeout_ms` limits each simulator build, for normal runs, coverage and
elaboration checks alike; it defaults to `3600000` (one hour), and running out
of time is an error (exit `2`). `timeout_ms` limits only the simulation: under
`--trace`, converting the VCD to FST has its own `trace_convert_timeout_ms`
budget (default `1800000`, 30 minutes) for the whole attempt, and running out
of it is a trace incident, not a timeout. Pre-Sim Commands have an independent
fixed 600-second budget that neither setting changes.

**Run directory limit.** `max_rundir_bytes` stops a run whose directory grows
by more than the limit, for example a testbench that dumps every signal to
disk; the message names the largest files.

On a [Cocotb Target](#cocotb-targets-python-testbenches), `sim_time_grace_s`
stops a run whose simulation time is still zero that many seconds after cocotb
starts, which usually means the cocotb version doesn't match the simulator; see
[Python dependencies](SANDBOX.md#python-dependencies-sandboxpip_requirements).
Raise it if your testbench spends minutes in Python setup before the first
clock edge.
