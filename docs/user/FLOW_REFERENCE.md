# Running Flows

A **Booley Flow** runs an EDA tool on one of your Targets the same way every
time and turns the output into a verdict: pass, fail, or "could not tell". No
LLM is involved, so you can trust a Flow's verdict as you would a script's.
Booley ships five:

- [Simulation (`sim`)](FLOW-SIM.md): build and run a Target's tests and report
  whether each one passed. A Target's Tests, Test Variants and seeds are
  declared in [`tests.toml`](TESTS.md). A companion guide covers coverage:
    - [Coverage](COVERAGE.md): guide to measuring how much of the RTL your
      tests exercise, and finding what they miss.
- [Lint (`lint`)](FLOW-LINT.md): check RTL for mistakes without simulating it
  and get a list of findings.
- [ASIC synthesis (`synth`)](FLOW-SYNTH.md): estimate ASIC area and timing
  quickly while you iterate on RTL.
- [FPGA implementation (`fpga`)](FLOW-FPGA.md): implement the design for an
  FPGA and report resources and timing.
- [Mutation testing (`mutation`)](FLOW-MUTATION.md): plant small bugs in the
  RTL and check that your tests catch them.

This page covers what they share: choosing Targets, common options, following
a run, and reading the result. It also covers running
[Specialists](#specialists), the LLM agents that review code or explain
coverage.

For everyday work [Usage](USAGE.md) is enough: the Developer Agent picks the
Flow, Target, and options for you. Read on when you want to understand a
result, or run a Flow yourself to check your setup or reproduce a problem.

## Running a Flow

Ask the Developer Agent. Name the Target, and for simulation the test, or ask
for the whole suite:

> Run the `reset` test on `sim_soc`.

The agent replies with the verdict and the paths to the report and logs.

To run a Flow yourself, type these in a
[container terminal](USAGE.md#read-this-first): a Booley UI thread's terminal,
or `booley session enter` on the host.

```bash
booley flow                                   # list the Flows
booley flow lint  --target lint_soc
booley flow sim   --target sim_soc --test reset
booley flow synth --target synth_soc
booley flow fpga  --target fpga_soc
booley flow mutation --target sim_soc
booley flow <name> --help                     # every option of one Flow
```

### Background Jobs

When a Flow or Specialist started through an MCP tool outlives the inline wait,
it keeps running as a background Job and the call returns a `run_id`. With
several Jobs running, call `booley_poll` with no `run_id`: it returns the
result of whichever Job you started finishes first and says which others are
still running, or that there is nothing to wait for. Pass a `run_id` to wait for
one specific Job. For a running `sim` Job, either call also says how many Test
Runs have finished and failed. It names the latest five that failed and the
three that have run longest, with their running time, and counts the rest.
Jobs started by another Booley UI thread, another Codex conversation, or a
nested Specialist are not included. Every Booley MCP tool
response ends with one line for each finished Job you started but have not
polled yet (up to ten, then a count of the rest; input prompts carry none).
Calls the Developer Agent makes back to back share one inline wait, so a turn
with several calls still answers within about four minutes.

### Resource use

Booley measures every Flow Job's peak memory and time. `booley resources` shows
the recent range for each Target. Booley sizes each Flow Job's memory
reservation from it, and the range helps you choose `[sandbox].memory`.
Specialists reserve a fixed amount instead.
See [Job resource history](CONFIG.md#job-resource-history).

### Choosing Targets

`booley targets` lists every Target; `booley targets --for <flow>` lists the
ones a Flow can run. [TARGETS.md](TARGETS.md) explains what a Target is.

If you leave out `--target` and the Project has exactly one eligible Target,
the Flow runs it and the choice is announced. With zero or multiple eligible
Targets, the run
exits `2` and lists the eligible ones (`(none)` when there are none). A
simulation resume (`sim --resume-from`) always uses the Target of the run it
resumes.

To run several Targets in one go, repeat the flag, use commas, or both:
`--target a --target b,c` runs `a`, `b`, then `c`. `mutation` takes exactly
one simulation Target and always needs `--target`.

If two `.core` files declare the same Target name, use the longer name
`booley targets` prints, such as `lowrisc:ibex:ibex_top#lint`.

### Common options

Every built-in Flow accepts `--target`, `-C/--project`, `--timeout`,
`--dry-run`, `--report-dir` and `-q/--quiet`. Each option's text is in the
[CLI reference](CLI-REFERENCE.md#options) and in `booley flow <name> --help`;
options specific to one Flow are on its own page. `--timeout` limits active
time per unit of work, so time spent waiting in the queue doesn't count.

Without `--timeout`, a Flow uses `[flows.<name>].timeout_ms` from
`booley.toml`, or its built-in default. Simulation builds have their own limit,
`[flows.sim].build_timeout_ms`; see
[Simulation timeouts](FLOW-SIM.md#timeouts).

`synth` and `fpga` also take `--baseline <git-ref>`: they compare your current
run against that commit and report the difference, so you can see what a change
cost in area or timing. When `<git-ref>` already has a matching stored
[Measurement Run](METRIC-DRIVEN-DEVELOPMENT.md#measure-a-commit) whose toolchain
and inputs match what a fresh baseline run would use, and you did not pass
`--no-cache` or an option that overrides Target settings (such as
`--ppa-profile`), Booley reuses its results instead of running the Flow at that
commit again. Booley judges the latches, loops and multi-driven nets that run
recorded by that commit's own [Synth Waivers](FLOW-SYNTH.md#synth-waivers), so
the baseline gets the verdict a fresh run would give. When no stored run
qualifies, because a stored run did not record them or its failure cannot be
rebuilt from them, the baseline runs fresh from an
exported copy of that commit with no `.git` directory (so generators or
post-setup hooks that call `git` fail there). The `baseline:` header states
whether the baseline was reused (naming the Measurement Run ID) or run fresh.

### Live progress and logs

When you run a Flow yourself with `booley flow`, Booley keeps a small live
panel at the bottom of your terminal and redraws it in place. Its first line
names the Flow, Target, and current step, then the elapsed time and how long ago
the EDA tool last printed anything:

```text
synth · synth_soc · repair_timing   4m 10s   last output 12s ago
```

Below it are the tool's latest six output lines. Elapsed time is not a
percentage, and a quiet tool isn't necessarily stuck: EDA tools often buffer
their output. `-q/--quiet` hides the panel. When the agent runs a Flow, you see
its verdict instead, not this panel.

When a step finishes, Booley prints one line above the panel with its status,
name, and elapsed time. If the tool exited with an error, timed out, or was
stopped, up to six of its last output lines follow. The status `done` means
that the tool finished, not that a test passed: the verdict tells you that.

When the output isn't a terminal, for example when redirected to a file or run
from the agent's shell, Booley prints plain timestamped `[booley-progress]`
lines instead: one per new step, plus one every five seconds with any new
output.

Simulation runs each Test Run in its own
[Run View](FLOW-SIM.md#sim-working-directory-flowssimrun_cwd) by default, so
tests run in parallel while their memory reservations fit the
[Memory Budget](CONFIG.md#jobs--concurrency-jobs). When several tests run at
once, each gets its own progress row and output lines, labeled
`lane=<test>/<attempt>`.

On a terminal, Booley prints the log paths once, on one line, after the verdict.
In redirected output it prints them before the run starts and again after the
verdict:

- `tool-output.log`: the complete transcript of the EDA tool's output.
- `run.log`: a capped snapshot of the latest output.

The paths are inside the Sandbox. To follow a run from a second container
terminal, such as another terminal in the Booley UI thread:

```bash
tail -f <printed tool-output.log path>
```

A terminal run prints the path only at the end, so while it runs, follow the
`tool-output.log` in the `build/flow-console/invocation-*` directory that
holds an `active` file.

Use `tail -F` for `run.log`, because Booley replaces it as it updates.

Transcripts collect under `build/flow-console/` in the Booley Directory. When
any Flow starts, Booley deletes the finished ones older than
`[retention] flow_reports_days`, the same age as reports (see
[Cleaning up reports](#cleaning-up-reports)). A directory that contains an
`active` file belongs to a run that is still going and is kept. Quiet runs,
dry runs, and `--help` create no transcript.

## Reading results

Every built-in Flow uses the same exit codes:

| Exit | Meaning | What to do |
|---:|---|---|
| `0` | The check passed. | Nothing. Advisory findings, such as lint warnings with `warnings_as_errors = false`, may still be listed. |
| `1` | The design failed the check, or a simulation was inconclusive. | Fix the RTL or testbench, then rerun. |
| `2` | The Flow couldn't reach a verdict: bad configuration, missing tool, crash, or a tool or build timeout. | Fix the setup. The result says nothing about the design. |

A simulation is **inconclusive** when the simulator exits with code `0` but
without a pass or fail verdict, for example because the testbench never
printed its pass message. A simulation that runs out of time exits `1`, but a build that runs
out of time exits `2`. [Simulation results](FLOW-SIM.md#reading-results)
has the details.

**Reports.** Each run writes a JSON report and full logs under
`build/flow-reports/` in the Booley Directory, or under
`--report-dir`. Each run gets the next number under its Flow's directory, such
as `sim/12/`, with the run's `report.json` at the top. Each
Flow's page says which files in it to open.

**Dry runs.** `--dry-run` prints a JSON plan of each unit of work: Target,
sources, constraints, parameters, and the exact commands. It exits `0` when
everything can be planned and `2` otherwise, still showing the parts that
could be planned. A `mutation` dry run plans one unit for the whole run and
lists no commands. An ordinary or coverage `sim` dry run instead prints how
many work items each Target has pending.

When a Flow fails for a reason you can't explain, run `booley doctor` (see
[Doctor](DOCTOR.md)). If Booley itself seems wrong, report it
as described in [When Booley itself misbehaves](USAGE.md#when-booley-itself-misbehaves).

### Cleaning up reports

Booley keeps reports until they are deleted. Where they go decides who
deletes them:

| Run started by | Reports | Cleaned up |
|---|---|---|
| The Developer Agent | `common/job_logs/<session>/` in the Main Booley Directory, from any checkout | When any Flow starts in any checkout, once the session is old (see below). |
| You, from the CLI | `build/flow-reports/` in the Booley Directory of the checkout you run in, or `--report-dir` | When the same Flow starts again in that checkout, once old (see below); and with the worktree, for a run in a linked worktree. A `--report-dir` is never cleaned. |

When a Flow starts, Booley deletes that Flow's run folders under
`build/flow-reports/` in the checkout it runs in once they are older than
`[retention] flow_reports_days` days: 30 unless you set it (see
[Old Flow output](CONFIG.md#old-flow-output-retention)). Set it to `0` to keep
everything. Booley always keeps:

- a run that is still going;
- a Simulation run you can still
  [resume](FLOW-SIM.md#resuming-an-interrupted-run), and the run a resumed run
  continued from;
- the latest report copies at the top of `build/flow-reports/`, such as
  `sim.json` or `synth_<target>.json`.

Each Flow deletes only its own run folders, so a Flow you no longer run keeps
its old ones until you delete them.

When any Flow starts, Booley also deletes the `common/job_logs/<session>/`
folders whose newest file is older than `[retention] job_logs_days` days: 30
unless you set it. Set it to `0` to keep every session. A session with a running
or queued Job is kept. `common/job_logs/standalone/`, which holds the output of
your CLI Specialist and `measure` runs, is one such folder: it goes once
everything in it is old, unless it holds a `measure --target` run, which is
never deleted.

### Cleaning up build folders

Simulation keeps each Target's latest reusable build under
`.booley/build/edalize/sim/` in the checkout for
[build reuse](FLOW-SIM.md#build-reuse). Within a Target's folder, Booley
deletes a build once a newer one replaces it or nothing can reuse it, but a
build a kept Simulation run used stays until that run's report folder is
deleted. A resumed run keeps its builds with the folder of the run it resumes.

When a Flow starts, Booley also deletes the Simulation, FPGA, Synthesis, Lint
and `booley targets <name>` build folders under `.booley/build/edalize/` in the
checkout it runs in that no run has used for `[retention] build_trees_days`
days: 14 unless you set it (see
[Old Flow output](CONFIG.md#old-flow-output-retention)). Set it to `0` to keep
them. On Windows, Booley keeps the Lint and `booley targets <name>` folders.
Booley always keeps:

- a folder a run is using;
- a build a kept Simulation run used, and the folder holding it;
- the folders of the Targets the starting Flow is about to run;
- a folder it has not seen used before, which counts from the first Flow start
  that finds it.

You can delete the whole `.booley/build/edalize/sim/` directory when no
simulation is running. The next run rebuilds. A build a Simulation Record
kept is read-only, so make it writable first:
`chmod -R u+w .booley/build/edalize/sim && rm -rf .booley/build/edalize/sim`.
Booley's own cleanup removes it without this step.

## Specialists

A **Specialist** is a helper (an LLM agent) that checks the Developer Agent's
work for one focused task. Booley runs a Specialist as a separate agent with
a fresh context. It didn't write the code and doesn't know the reasoning behind
it, so it judges the code as it is, not as it was meant to be. Booley builds
its brief (the Reviewer's from expert-written guides); the Developer Agent
chooses the inputs, such as what to review and which spec to use, and can add
notes of its own. Use a Specialist when you want a second opinion on RTL or
tests. For a pass/fail verdict from an EDA tool, use a [Flow](#running-a-flow)
instead. Checking that your tests catch planted bugs needs no LLM, so it is a
Flow: [mutation testing](FLOW-MUTATION.md).

Booley ships two:

- **[Reviewer](REVIEWER.md)** reviews RTL or testbench code for one concern at
  a time, such as bugs, protocol, or spec compliance.
- **Coverage Analyst** explains a coverage report and suggests what to test
  next. See [Analyzing a Coverage
  Record](COVERAGE.md#analyzing-a-coverage-record).

### Running a Specialist

Ask the agent; [Reviewer](REVIEWER.md#running-a-review) and
[Coverage Analyst](COVERAGE.md#analyzing-a-coverage-record) show how. It
replies with the findings and the path to the report.

To run one yourself, in a container terminal:

```bash
booley specialist                             # list the Specialists
booley specialist reviewer --help             # its options
```

Each Specialist's options are in the
[CLI reference](CLI-REFERENCE.md#booley-specialist).

Specialists accept `-C/--project`, `--report-dir`, and, where
it applies, `--target`. `--timeout` exists only on the command line:

- `--timeout DURATION` limits each model call, not the whole run, in the
  format of a Flow's [`--timeout`](#common-options). A value below the
  Specialist's minimum of 10 minutes is raised to it.

Reports go to `build/mcp-tool-reports/` in the Booley Directory, or under
`--report-dir`.

### Configuring Specialists

- Pin a Specialist to a model, and with it the Agent CLI it runs on, with
  [`[models]`](CONFIG.md#model-selection-models). A model from the other vendor
  misses different things than the one that wrote the code: with the Developer
  Agent on Claude Code, `reviewer = "gpt-…"` runs the Reviewer on Codex.
- Turn one off with
  [`enabled = false`](CONFIG.md#flow-and-specialist-availability-enabled).

If a Specialist misbehaves, report it as described in
[When Booley itself misbehaves](USAGE.md#when-booley-itself-misbehaves).
