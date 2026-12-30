# CLI reference

Every `booley` command, where it runs, and the page that explains it. Day to
day you rarely type these: ask the Developer Agent and it picks the command.
Use this page when you prepare a machine or a Project, check health, manage
worktrees, or run a Flow yourself to reproduce a problem. For the everyday
workflow, read [Usage](USAGE.md).

## Commands

Each command runs either in a **host terminal** (your own computer) or in a
**container terminal** (inside the Sandbox, the Docker container that holds
the EDA tools); see [where you type](USAGE.md#read-this-first). A command run
in the wrong place stops and prints how to run it in the right one.

<!-- BEGIN GENERATED: cli-commands -->
| Command | Where | What it does |
|---|---|---|
| [`booley dashboard`](#booley-dashboard) | Sandbox | Serve the web Dashboard |
| [`booley doctor`](#booley-doctor) | Sandbox | Run setup and environment health checks |
| [`booley flow`](#booley-flow) | Sandbox | Run a Booley Flow directly (e.g. `booley flow lint --target lint_soc`) |
| [`booley measure`](#booley-measure) | Sandbox | Measure a commit against the Target Metrics rules in metrics.toml |
| [`booley specialist`](#booley-specialist) | Sandbox | Run a Specialist directly inside the Sandbox |
| [`booley worktree`](#booley-worktree) | Sandbox | Prepare a linked worktree made with Git or Booley UI |
| [`booley cheat`](#booley-cheat) | Host or Sandbox | Print quick-reference cheatsheet |
| [`booley coverage`](#booley-coverage) | Host or Sandbox | List uncovered coverage points |
| [`booley help`](#booley-help) | Host or Sandbox | Show top-level help and exit (same as --help) |
| [`booley init`](#booley-init) | Host or Sandbox | Set up a Booley project (in a Sandbox: Project files only) |
| [`booley resources`](#booley-resources) | Host or Sandbox | Show measured peak memory and run time per Target and Job phase |
| [`booley targets`](#booley-targets) | Host or Sandbox | List or filter .core Targets; full detail resolution requires the Sandbox |
| [`booley auth`](#booley-auth) | Host | Store an API key for Codex or report agent auth status |
| [`booley bootstrap`](#booley-bootstrap) | Host | Prepare reusable Booley host resources |
| [`booley eda`](#booley-eda) | Host | Manage host commercial-EDA authority |
| [`booley host`](#booley-host) | Host | Check host readiness for the Sandbox without changing it |
| [`booley projects`](#booley-projects) | Host | List remembered Project paths and their Project Grants |
<!-- END GENERATED: cli-commands -->

`booley flow` and `booley specialist` run and list only in the Sandbox, but
`booley flow <name> --help` and `booley specialist <name> --help` also work on
the host inside an initialized Project. `booley auth --status` also runs inside
the Sandbox to report in-Sandbox sign-in state. `booley targets` lists Targets
anywhere; showing one Target in full detail needs the Sandbox.
`booley cheat --metrics` lists a Project's Targets, so it needs an initialized
Project.

`booley help`, `booley --help` and bare `booley` print the same command list;
on the host, bare `booley` adds a getting-started hint.
`booley --version` prints the version, plus its commit and that commit's UTC
date when known. [A few more commands](#commands-for-skills) serve the agent's
skills and stay out of that list.

### Set up the machine and the Project · host

```bash
booley bootstrap                  # prepare this machine once for every Project
booley bootstrap --update         # rerun after every Booley upgrade
booley init                       # set up the Project in the current directory
booley auth --cli codex           # save an OpenAI API key for Codex
booley auth --status              # show auth status (run in Sandbox for subscription)
booley host doctor                # check the host's readiness; change nothing
```

`booley init --force` also rebuilds the Project's Sandbox Image, unless you
manage that image yourself, and reissues the Sandbox settings. A running
Sandbox keeps running on the old ones until you run `booley session refresh`;
for an image you manage, follow
[Applying Sandbox changes](SANDBOX.md#applying-sandbox-changes).

Inside a Project, `booley host doctor` also runs before Host Bootstrap
([Check the host only](DOCTOR.md#check-the-host-only)).

Host Bootstrap is described in [INSTALL.md](INSTALL.md#host-bootstrap);
Project setup in [SETUP.md](SETUP.md); billing in
[Pinning what bills](CONFIG.md#pinning-what-bills-agent-auth).

`booley init` is safe to re-run and keeps your edits to the Project's
`Dockerfile` and `requirements.txt`. `booley init --check-only` changes nothing
and exits 0 when everything is current, 1 when work is pending or a required API
key is missing, and 2 when the check cannot finish or the environment is
invalid.

### Work in the Sandbox · container

```bash
booley dashboard                  # serve each worktree's Dashboard page and JSON
booley doctor                     # check setup and environment health
booley doctor --deep              # also run short real simulations, lints, syntheses, and FPGA implementations
booley measure                    # measure HEAD against its committed metrics.toml and store the run
booley measure <sha> --base <sha> # measure another commit; compare with another Base
```

- `booley dashboard` serves a page and JSON on `127.0.0.1` until you stop it,
  on port 8090 unless `--port` names another. A Sandbox with Booley UI already
  runs this server on 8090, so to start another, pass `--port`.
  Open `http://127.0.0.1:<port>/?worktree=<absolute path>` for a worktree's
  page, which refreshes every 3 s. Without `?worktree=`, `/` lists the main
  checkout and Booley UI's worktrees to pick from, or goes to the main checkout
  when it is the only one. The page's **Run** button launches enabled built-in
  Booley Flows and Specialists as Standalone Jobs in that worktree
  ([The dashboard](USAGE.md#the-dashboard)). It also serves scoped waveform
  views, opened in Booley UI's preview panel, and adds **Waveform** links on
  finished traced simulation Job cards
  ([Viewing waveforms](USAGE.md#viewing-waveforms)). For a worktree whose
  `metrics.toml`
  declares Target Metrics, the header shows its Measurement status and links to
  the rendered Measurement Report when one exists.

Sessions and parallel work are explained in
[Several agents at once](USAGE.md#several-agents-at-once), and measuring in
[Metric-Driven Development](METRIC-DRIVEN-DEVELOPMENT.md). Doctor also runs by
itself at certain points; see [Doctor](DOCTOR.md).

### Worktrees

```bash
booley worktree prepare [PATH]           # give a worktree made with Git or Booley UI its own Booley Directory
```

Run it in a container terminal. What it creates, checks, and keeps is in
[Worktrees](USAGE.md#worktrees).

### Run a Flow or a Specialist · container

```bash
booley flow                                  # list the Flows
booley flow sim --target sim_soc --test reset
booley flow sim --help                       # every option of one Flow
booley specialist                            # list the Specialists
booley specialist reviewer --help            # a Specialist's arguments
booley specialist reviewer --recheck <evidence.json>   # re-check an earlier review's findings
booley specialist reviewer --recheck <evidence.json> --waive <finding-id> "<reason>"   # propose a waiver
```

Targets, options, exit codes, and results are in
[Running Flows](FLOW_REFERENCE.md). Specialists are in
[Specialists](FLOW_REFERENCE.md#specialists), [Reviewer](REVIEWER.md), and
[Analyzing a Coverage Record](COVERAGE.md#analyzing-a-coverage-record). `booley cheat --flows`
and `booley cheat --specialists` print both lists with their main options.

### Check and look things up · either

```bash
booley cheat                      # list the cheatsheet sections
booley cheat --all                # the whole cheatsheet
booley cheat --metrics            # the measuring rules, then each Target's metrics as metrics.toml text (needs a Project)
booley coverage uncovered <coverage.json>   # uncovered points of a coverage run
booley targets                    # list Targets
booley targets <name>             # one Target in detail (Sandbox)
booley resources                  # peak memory and run time per Target and Job phase
```

Targets are explained in [TARGETS.md](TARGETS.md), resource history in
[Job resource history](CONFIG.md#job-resource-history), the coverage
listing in [Finding uncovered points](COVERAGE.md#finding-uncovered-points).

### Projects on this machine · host

```bash
booley projects                          # list known Projects and their EDA Grants
booley projects discover <dir>...        # find existing Projects under these directories
booley projects forget <project>         # forget a Project and list what it still holds in Docker
booley projects forget --purge <project> # also remove its unused image tags and state volumes
booley projects prune-stamps [<project>...]   # list, or remove, stamps of deleted Projects
```

Each successful `booley init` adds its Project to the list. `discover` stops at
each Project it finds; to add a Project nested inside another, name its path.

`forget` keeps the Project's Docker data until you add `--purge`, which also
works on a Project already forgotten or deleted. Purging deletes the agent
logins, session history, and Booley UI threads and pairings; worktrees stay. To
use a forgotten Project again, run `booley init` in it. `forget` refuses while
the Project has a live [Grant](#commercial-eda--host).

`prune-stamps` cleans up the Sandbox records of deleted Projects that
`booley host doctor` notes. It keeps their images and volumes; use
`forget --purge` to remove those too.

### Commercial EDA · host

```bash
booley eda installation register --kind vivado --source <install-dir> <name>
booley eda installation list
booley eda license list
booley eda grant add --kind vivado --installation <name> <project>
booley eda grant revoke --kind vivado <project>
```

A **Grant** is your permission for one Project to use one registered
installation or license profile. The setup is in
[Commercial EDA provisioning](SANDBOX.md#commercial-eda-provisioning);
`booley eda <group> --help` lists every subcommand.

### Commands for skills

These commands exist mainly for the agent's skills and are left out of
`booley help`. You may still run them yourself:

| Command | Where | What it's for |
|---|---|---|
| `booley session` | host | Start, enter, or stop the Sandbox; see [SANDBOX.md](SANDBOX.md#entering-the-sandbox) |
| `booley upgrade` | either | Review a Booley upgrade; see [Upgrade review](DOCTOR.md#upgrade-review) |
| `booley cleanup` | either | Remove a skill's scratch files |

## Selecting a Project

By default a command works on the checkout that contains the current
directory. To pick another one, pass `-C PATH` or `--project PATH`: any
directory inside a Project's checkout or worktree, relative to where you run
the command.

```bash
booley -C ../other targets
booley flow lint --target lint_style --project ../other
booley session -C ../other status
```

Give it once, before or after the command name. Every command that works on a
Project accepts it except `coverage` (run `coverage uncovered --waiver-entries`
from inside the Project Root) and `worktree prepare` (pass the path
positionally); `bootstrap`, `projects`, and `eda` don't, because they work on
the whole machine. The directory must exist; only `booley init` accepts one
that Booley hasn't set up yet.

## Options

Every public command's user options, as `--help` prints them;
`-C`/`--project` is in [Selecting a Project](#selecting-a-project).

<!-- BEGIN GENERATED: cli-options -->
### `booley`

| Option | Description |
|---|---|
| `--version` | Show the Booley version, plus its commit and UTC commit date when known, and exit |

### `booley dashboard`

| Option | Description |
|---|---|
| `--port PORT` | Port to serve on (default: 8090) |

### `booley doctor`

| Option | Description |
|---|---|
| `--verbose, -v` | Show extra detail that the default report omits |
| `--concise` | Hide successful check rows while preserving findings and final counts |
| `--deep` | Run real sim/lint/synthesis smoke checks and FPGA implementation |
| `--skip-agent-checks` | With --deep, skip agent credential inspection and the live Specialist provider authorization and model access probes |
| `--agent-checks` | Run plain Doctor plus the checks --skip-agent-checks leaves out; completes an earlier clean --deep --skip-agent-checks run |

### `booley flow`

| Option | Description |
|---|---|
| `flow` | Flow to run (omit to list the available Flows) |
| `args` | Arguments for the Flow; see `booley flow <flow> --help` |

### `booley flow fpga`

Run FPGA implementation for one or more Targets and report the results. Use it to see how the design implements on the Target's FPGA device. Add --baseline to compare the results with another git revision.

| Option | Description |
|---|---|
| `--report-dir REPORT_DIR` | Directory to write this run's reports to. When omitted, use the runtime report location, otherwise flow-reports under the resolved Booley Directory. |
| `--target TARGET[,TARGET...]` | FuseSoC .core Target name(s) to run. Repeat the flag or separate names with commas. List available Targets with `booley targets`. When omitted, exactly one eligible Target is selected and announced; zero or multiple eligible Targets fail and list the eligible Targets. |
| `--dry-run` | Resolve and validate the requested work without executing EDA tools. Default: off. |
| `--baseline BASELINE` | Baseline git ref for comparison. When omitted, run without baseline comparison. |
| `--no-cache` | Bypass reusable implementation results and run the recipe again. When omitted, reuse compatible implementation results. |
| `--ppa-profile {compact,balanced,max_frequency}` | Override the Target's portable FPGA optimization profile for this call. When omitted, use Target flow_options.ppa_profile, else balanced. |
| `--timeout DURATION` | Active-time budget for each Flow work unit. Overrides [flows.&lt;name&gt;].timeout_ms. Use seconds, 30m, or 1h30m. When omitted, use [flows.fpga].timeout_ms, or the Flow's default active-time budget when not configured. |
| `-q, --quiet` | Suppress human progress, live EDA output and log footers. Default: off. |

### `booley flow lint`

Run the linter over the RTL of one or more Targets and report its warnings and errors. Use it before simulation or synthesis to catch coding mistakes early. The linter (Verilator or Verible) is chosen by flow_options.tool on the Target in its .core file.

| Option | Description |
|---|---|
| `--report-dir REPORT_DIR` | Directory to write this run's reports to. When omitted, use the runtime report location, otherwise flow-reports under the resolved Booley Directory. |
| `--target TARGET[,TARGET...]` | FuseSoC .core Target name(s) to run. Repeat the flag or separate names with commas. List available Targets with `booley targets`. When omitted, exactly one eligible Target is selected and announced; zero or multiple eligible Targets fail and list the eligible Targets. |
| `--dry-run` | Resolve and validate the requested work without executing EDA tools. Default: off. |
| `--scope SCOPE` | Comma-separated file paths to filter warnings. When omitted, include all resolved files. |
| `--timeout DURATION` | Active-time budget for each Flow work unit. Overrides [flows.&lt;name&gt;].timeout_ms. Use seconds, 30m, or 1h30m. When omitted, use [flows.lint].timeout_ms, or the Flow's default active-time budget when not configured. |
| `-q, --quiet` | Suppress human progress, live EDA output and log footers. Default: off. |

### `booley flow mutation`

Measure how well the testbench catches bugs. Small deliberate faults (Mutants) are generated deterministically from the Target's RTL (or the files in --scope), the Simulation Target's tests run against each one, and the report says how many were detected. No model is involved: the same RTL, --count and --seed give the same Mutants. Use it once the tests pass, to find checks the testbench is missing. Mutants are built in private staged copies; your sources are not changed.

| Option | Description |
|---|---|
| `--report-dir REPORT_DIR` | Directory to write this run's reports to. When omitted, use the runtime report location, otherwise flow-reports under the resolved Booley Directory. |
| `--target TARGET` | The one Simulation Target whose tests judge each mutation. List available Targets with `booley targets --for sim`. Required: omission is a parse error. |
| `--dry-run` | Resolve and validate the requested work without executing EDA tools. Default: off. |
| `--scope SCOPE` | Comma-separated RTL files eligible for mutation; repeat the flag to add more. Testbench files are refused; vendored and generated files may be named explicitly. When omitted, mutate the Target's own RTL. |
| `--count COUNT` | Number of Mutants: a positive integer or 'auto'. Default: 10. |
| `--min-detected MIN_DETECTED` | Pass threshold: minimum Mutants that must be detected (some survivors may be equivalent Mutants). Raise it to demand more, lower it to accept less. Default: ceil(0.8 x --count). |
| `--seed SEED` | Non-negative integer that selects the Mutants. The same RTL, --count and --seed give the same Mutants. Default: 0. |
| `--timeout DURATION` | Active-time budget for each Flow work unit. Overrides [flows.&lt;name&gt;].timeout_ms. Use seconds, 30m, or 1h30m. When omitted, use [flows.mutation].timeout_ms, or the Flow's default active-time budget when not configured. |
| `-q, --quiet` | Suppress human progress, live EDA output and log footers. Default: off. |

### `booley flow sim`

Compile and run the RTL simulation tests of one or more Targets and report pass or fail for each test. Use it to check that a change still passes its tests. Add --mode elab-only to check that the design compiles and elaborates without running tests, or --mode elab-only-standalone to also sweep the reusable modules on their own. Leave --trace off for pass/fail runs: tracing slows simulation, so enable it only to capture waveforms, then inspect them with `bwave`.

| Option | Description |
|---|---|
| `--report-dir REPORT_DIR` | Directory to write this run's reports to. When omitted, use the runtime report location, otherwise flow-reports under the resolved Booley Directory. |
| `--target TARGET[,TARGET...]` | FuseSoC .core Target name(s) to run. Repeat the flag or separate names with commas. List available Targets with `booley targets`. When omitted, exactly one eligible Target is selected and announced; zero or multiple eligible Targets fail and list the eligible Targets. On resume the manifest owns selection and an explicit Target conflicts with --resume-from. |
| `--dry-run` | Resolve and validate the requested work without executing EDA tools. Default: off. |
| `--coverage, --cov` | Collect a native Verilator Coverage Record for each selected Target. Default: off for new Simulation Records; resume restores the manifest's coverage policy and rejects this flag. |
| `--no-waivers` | With --coverage, report raw coverage without applying approved waivers. When omitted, approved waivers apply on new coverage-collecting Simulation Records; resume restores the manifest's waiver policy and rejects this flag. |
| `--mode {simulate,elab-only,elab-only-standalone}` | Execution mode: run tests, elaborate only, or elaborate then perform the standalone module sweep. When omitted, use simulate for new Simulation Records; on resume omission is required because the manifest owns the workload. |
| `--test TEST_RUN` | Run only the named Test Runs: test, test+variant, test@seed, test+variant@seed, or test[+variant]@xN for N drawn seeds; a bare test means its default Test Variant; repeat the flag for more. With --coverage the report lists them in sorted order, otherwise in the order given. When omitted, use the configured suite and skip policy; on resume the manifest owns test selection. Cannot combine with --tests-file or --resume-from. |
| `--seed {N,random}` | Seed for every selected Test Run (1..2147483647), or 'random' to draw one seed per Test Run. When omitted, each Test Run uses the seed its --test names, else the Target's Default Seed. Cannot combine with a --test that names a seed, or with --resume-from. |
| `--tests-file TESTS_FILE` | Read Test Run selectors from PATH, one per line; blanks and # comments ignored. When omitted, use --test or the configured suite and skip policy. Cannot combine with --test or --resume-from. |
| `--resume-from SIMULATION_JSON` | Resume one exact Simulation Record simulation.json. When omitted, start a new Simulation Record; resumes ordinary, Cocotb, and coverage Simulation Records from unfinished work items. |
| `--trace` | Enable waveform trace (to debug or view waveforms — do not use for pass/fail checks). Default: off for new Simulation Records; resume restores the manifest's trace policy and rejects this flag. |
| `--no-kill` | Skip zombie process cleanup. When omitted, zombie process cleanup is enabled. |
| `--timeout DURATION` | Active-time budget for each Flow work unit. Overrides [flows.&lt;name&gt;].timeout_ms. Use seconds, 30m, or 1h30m. When omitted, use [flows.sim].timeout_ms, or the Flow's default active-time budget when not configured. |
| `-q, --quiet` | Suppress human progress, live EDA output and log footers. Default: off. |

### `booley flow synth`

Run ASIC synthesis for one or more Targets. Use it for a quick PPA (power, performance, area) estimate while optimizing RTL; it is not tape-out sign-off. Timing constraints come from the SDC file in the Target's .core fileset; a physical Target needs one. The flags below override the Target's flow_options for one run.

| Option | Description |
|---|---|
| `--report-dir REPORT_DIR` | Directory to write this run's reports to. When omitted, use the runtime report location, otherwise flow-reports under the resolved Booley Directory. |
| `--target TARGET[,TARGET...]` | FuseSoC .core Target name(s) to run. Repeat the flag or separate names with commas. List available Targets with `booley targets`. When omitted, exactly one eligible Target is selected and announced; zero or multiple eligible Targets fail and list the eligible Targets. |
| `--dry-run` | Resolve and validate the requested work without executing EDA tools. Default: off. |
| `--baseline BASELINE` | Baseline git ref (SHA/branch/tag) for comparison. When omitted, run without baseline comparison. |
| `--flatten, --no-flatten` | Enable or disable hierarchy flattening before tech-mapping; overrides the selected Target. When omitted, use Target flow_options.flatten and backend defaults. |
| `--frontend {sv2v,slang,verilog}` | RTL frontend: 'sv2v' (transpile + read_verilog), 'slang' (native Yosys read_slang, requires the Yosys&gt;=0.67 sandbox image) or 'verilog' (Yosys read_verilog, plain Verilog sources only); overrides the selected Target's flow_options.frontend. When omitted, use Target flow_options.frontend, else sv2v. |
| `--synth-mode {physical,logical}` | Lower a physical Target to 'logical' for this call: Yosys only, mapped area and estimated Fmax. Use it for area-only exploration; run physical for timing, Fmax, changes on the critical path, and anything measured. 'physical' on a logical Target is refused. When omitted, use Target flow_options.synth_mode. |
| `--no-cache` | Run OpenROAD even when its inputs match the last run of this Target, and replace the stored OpenROAD result. When omitted, reuse the stored OpenROAD result when every OpenROAD input matches. |
| `--ppa-profile {compact,balanced,max_frequency}` | Override the project PPA profile for this call. When omitted, use Target flow_options and the default profile. An explicit profile skips configured backend overrides; explicit expert overrides still apply. |
| `--abc-recipe {default,balanced,fast}` | Expert Yosys override for the profile's ABC recipe. When omitted, use Target flow_options / selected profile/backend defaults. Cannot combine with --abc-script. |
| `--abc-script ABC_SCRIPT` | Expert raw Yosys ABC +script. When omitted, use Target flow_options / selected profile/backend defaults. Cannot combine with --abc-recipe. |
| `--generic-abc-before-mapping, --no-generic-abc-before-mapping` | Enable or disable generic ABC before technology mapping; overrides configured behavior. When omitted, use Target flow_options / selected profile/backend defaults. |
| `--abc-delay-ps ABC_DELAY_PS` | Expert ABC delay target. When omitted, use Target flow_options / selected profile/backend defaults. |
| `--utilization-pct UTILIZATION_PCT` | Expert OpenROAD floorplan override. When omitted, use Target flow_options / selected profile/backend defaults. |
| `--placement-density PLACEMENT_DENSITY` | Expert OpenROAD global-placement density override. When omitted, use Target flow_options / selected profile/backend defaults. |
| `--repair-setup, --no-repair-setup` | Enable or disable setup timing repair; overrides configured behavior. When omitted, use Target flow_options / selected profile/backend defaults. |
| `--repair-hold, --no-repair-hold` | Enable or disable hold timing repair; overrides configured behavior. When omitted, use Target flow_options / selected profile/backend defaults. |
| `--gate-cloning, --no-gate-cloning` | Enable or disable gate cloning; overrides configured behavior. When omitted, use Target flow_options / selected profile/backend defaults. |
| `--setup-margin-ns SETUP_MARGIN_NS` | Expert OpenROAD setup margin. When omitted, use Target flow_options / selected profile/backend defaults. |
| `--repair-tns-percent REPAIR_TNS_PERCENT` | Expert OpenROAD violating-endpoint repair percentage. When omitted, use Target flow_options / selected profile/backend defaults. |
| `--timeout DURATION` | Active-time budget for each Flow work unit. Overrides [flows.&lt;name&gt;].timeout_ms. Use seconds, 30m, or 1h30m. When omitted, use [flows.synth].timeout_ms, or the Flow's default active-time budget when not configured. |
| `-q, --quiet` | Suppress human progress, live EDA output and log footers. Default: off. |

### `booley measure`

| Option | Description |
|---|---|
| `<sha>` | The commit to measure (default: HEAD); uncommitted work is never measured |
| `--base <sha>` | Compare with this commit instead of the default Base |
| `--all` | Evaluate every table even after an unmet or error verdict |
| `--again` | Measure again even when the commit is already Measured; otherwise, without --target, its stored run is shown |
| `--target <name>` | Measure only this Target's tables; the run is kept with the Job, never stored or Measured |
| `--json` | Print the report as JSON |
| `--validate` | Check the working tree's metrics.toml against the Flows, Targets and tests; measure nothing |

### `booley specialist`

| Option | Description |
|---|---|
| `specialist` | Specialist to run (omit to list the available Specialists) |
| `args` | Arguments for the Specialist; see `booley specialist <specialist> --help` |

### `booley specialist coverage_analyst`

Explain the results of one Coverage Record: which coverage holes remain and what to try next. Use it after `booley flow sim --coverage` leaves coverage short of where you want it. The suggestions are advisory and your RTL and testbench sources are not changed.

| Option | Description |
|---|---|
| `--report-dir REPORT_DIR` | Directory to write this run's reports to |
| `--instruction INSTRUCTION` | Freeform instruction for the Specialist (e.g. distilled plan) |
| `--transcript-dir TRANSCRIPT_DIR` | Directory for Specialist transcript output |
| `--record RECORD` | Exact canonical coverage.json path |
| `--timeout DURATION` | Specialist model-call timeout; minimum 10m (600s), shorter values are raised to the minimum. Use seconds, 30m, or 1h30m. |

### `booley specialist reviewer`

Have an AI reviewer discover findings in the --scope files with one review focus and list the issues it finds by severity. Use it for a second opinion on a change before you merge it. The reviewer reads code and never edits it.

| Option | Description |
|---|---|
| `--report-dir REPORT_DIR` | Directory to write this run's reports to |
| `--instruction INSTRUCTION` | Freeform instruction for the Specialist (e.g. distilled plan) |
| `--transcript-dir TRANSCRIPT_DIR` | Directory for Specialist transcript output |
| `--scope SCOPE` | Comma-separated review files. RTL: .v, .vh, .sv, .svh. TB: .v, .vh, .sv, .svh, .py and C/C++ (.c, .cc, .cpp, .cxx, .h, .hh, .hpp, .hxx). |
| `--base COMMIT` | Review only the change to --scope files since the merge-base of COMMIT and HEAD (uncommitted changes included), rather than whole files; any pre-existing issues encountered in the changed code are listed separately as non-blocking observations |
| `--category {rtl,tb}` | Review category: rtl or tb |
| `--focus FOCUS` | Review focus category. RTL: bugs, code_style, optimization, protocol, security, spec. TB: quality. |
| `--steer STEER` | Developer Agent context and steering instructions. Repeat the flag to add more. |
| `--spec SPEC` | Path to the specification the review checks. Required for spec-focused reviews unless --spec-text is given; pass the Project specification path. |
| `--spec-text TEXT` | Specification text the review checks, instead of a --spec file. |
| `--fail-on {critical,major,minor}` | Exit with failure when an open finding is at or above this severity; without it a completed review exits 0. |
| `--recheck PATH` | Re-check the open findings of the Reviewer evidence file at PATH, which an earlier review or re-check wrote, against the current sources: each becomes fixed, still open or can't tell, and no new finding is reported. Category, focus and scope come from the file. |
| `--waive FINDING_ID REASON` | Propose waiving the open finding FINDING_ID for REASON, only with --recheck; repeatable. The Reviewer may refuse a waiver. |
| `--dry-run` | Validate inputs and preview planned work without invoking Specialists or EDA tools |
| `--timeout DURATION` | Specialist model-call timeout; minimum 10m (600s), shorter values are raised to the minimum. Use seconds, 30m, or 1h30m. |

### `booley worktree`

Prepare a linked worktree made with Git or Booley UI

### `booley worktree prepare`

Give a worktree made with Git or Booley UI its own Booley Directory

| Option | Description |
|---|---|
| `PATH` | A folder in the linked worktree (default: the current directory) |

### `booley cheat`

| Option | Description |
|---|---|
| `--commands` | Public `booley` subcommands |
| `--metrics` | Measuring rules and `metrics.toml` basics, then each Target's metrics as `metrics.toml` text (needs a Project) |
| `--flows` | Deterministic end-to-end orchestration |
| `--specialists` | LLM specialists, review focuses, and mutation goals |
| `--targets` | FuseSoC Targets and `booley targets` |
| `--project-files` | Editable .booley files and affected capabilities |
| `--skills` | Project workflow skills |
| `--sandbox, --runtime, --docker` | Sandbox, Sandbox Image, and container commands |
| `--list` | List section flags (default) |
| `--all` | Print the whole cheatsheet, overriding section flags |

### `booley coverage`

List uncovered coverage points

### `booley coverage uncovered`

List every uncovered scored point of one Coverage Record

| Option | Description |
|---|---|
| `COVERAGE_JSON` | sim/&lt;N&gt;/targets/&lt;target&gt;/coverage.json of a retained coverage run |
| `--metric {line,branch,expression,toggle,cover_property}` | List only this metric |
| `--source PATH` | List only this Project-relative source (exact match) |
| `--waiver-entries` | Print each point as a waiver entry with its source-line digest |

### `booley help`

Show top-level help and exit (same as --help)

### `booley init`

| Option | Description |
|---|---|
| `--check-only` | Run health checks without modifying anything |
| `--skip-credentials` | Skip agent credential inspection; --auth api-key is still recorded |
| `--force` | Refresh Booley-managed host and Project resources; preserve user-owned files and caches |
| `--verbose, -v` | Enable verbose logging output |
| `--seed` | Issue or re-issue the Sandbox spec for the Project in this folder or worktree, without scaffolding; run once per worktree |
| `--auth {subscription,api-key}` | Bill every Agent CLI through its API key (api-key) or its subscription; a fresh init records only api-key, since a missing policy bills the subscription |
| `--scaffold IP_NAME` | Scaffold a new IP from scratch in a fresh repo: starter RTL, testbench, .core, and populated config, then run the regular init steps. Asks nothing: a missing flag below takes the default init reports, and `/booley-setup new` runs this with your answers. May follow a plain `booley init` |
| `--sim-eda-tool {verilator,icarus}` | Scaffold simulator (default: verilator) |
| `--tb-style {sv,cocotb}` | Scaffold: testbench style (default sv; cocotb is sandbox-sim only) |
| `--lint-eda-tool {verilator,verible}` | Scaffold: lint EDA tool of lint_&lt;name&gt; (default verilator, with -Wall; verible makes it the only, style, lint Target) |
| `--style-lint, --no-style-lint` | Scaffold: add the Verible style lint Target lint_&lt;name&gt;_style (default on with the Verilator lint Target) |
| `--asic, --no-asic` | Scaffold: ASIC synthesis Target (default on; physical mode adds SDC) |
| `--synth-mode {logical,physical}` | Scaffold: synthesis mode (default physical; logical uses Yosys without SDC) |
| `--fpga-part PART` | Scaffold: enable fpga for this Vivado part (default off) |

### `booley resources`

| Option | Description |
|---|---|
| `--json` | Machine-readable statistics |

### `booley targets`

| Option | Description |
|---|---|
| `NAME\|GLOB` | Target to detail (bare name or vlnv#name), or a glob like 'soc*' to filter the listing |
| `--for, --for-flow FLOW` | Only Targets this Booley Flow could drive (synth, fpga, sim, lint) |
| `--json` | Machine-readable output (same data as the listing/detail view) |
| `--files` | List all resolved file paths in the single-Target detail view (no truncation) |

### `booley auth`

| Option | Description |
|---|---|
| `--cli {claude,codex}` | Agent CLI (use --cli codex to store or clear a Codex API key; status reports this CLI only, else every Agent CLI the Sandbox offers, Claude first) |
| `--status` | Report which credential each agent would use |
| `--clear` | Remove the stored credential |
| `--token-stdin` | Read the credential from stdin instead of prompting |

### `booley bootstrap`

| Option | Description |
|---|---|
| `--check-only` | Inspect Host Bootstrap readiness without modifying anything |
| `--force` | Refresh Booley-managed host resources even when they are current |
| `--update, --upgrade` | Update Host Bootstrap after upgrading Booley |
| `--egress {proxy,unproxied}` | Record the Sandbox egress mode in the host config, then bootstrap under it |
| `--verbose, -v` | Show detailed reconciliation output |

### `booley eda`

Manage host commercial-EDA authority

### `booley eda installation`

Manage EDA installations

### `booley eda installation register`

Register an installed EDA tool

| Option | Description |
|---|---|
| `name` | Name to register the installation under |
| `--kind {vivado}` | EDA tool |
| `--source SOURCE` | Release root directory of the installation |
| `--json` | Print the result as JSON |

### `booley eda installation remove`

Remove an installation that no Grant uses

| Option | Description |
|---|---|
| `name` | Registered installation name |
| `--json` | Print the result as JSON |

### `booley eda installation list`

List registered installations

| Option | Description |
|---|---|
| `--json` | Print the result as JSON |

### `booley eda installation show`

Show one registered installation

| Option | Description |
|---|---|
| `name` | Registered installation name |
| `--json` | Print the result as JSON |

### `booley eda license`

Manage fixed License Profiles

### `booley eda license register`

Register a FlexNet license server

| Option | Description |
|---|---|
| `name` | Name to register the License Profile under |
| `--server-ipv4 SERVER_IPV4` | License server IPv4 address |
| `--server-hostid SERVER_HOSTID` | License server host ID |
| `--lmgrd-port LMGRD_PORT` | lmgrd TCP port |
| `--vendor-port VENDOR_PORT` | Vendor daemon TCP port |
| `--json` | Print the result as JSON |

### `booley eda license remove`

Remove a License Profile that no Grant uses

| Option | Description |
|---|---|
| `name` | Registered License Profile name |
| `--json` | Print the result as JSON |

### `booley eda license list`

List registered License Profiles

| Option | Description |
|---|---|
| `--json` | Print the result as JSON |

### `booley eda license show`

Show one registered License Profile

| Option | Description |
|---|---|
| `name` | Registered License Profile name |
| `--json` | Print the result as JSON |

### `booley eda grant`

Manage exact Project grants

### `booley eda grant add`

Grant one Project use of an EDA tool

| Option | Description |
|---|---|
| `project` | Project folder |
| `--kind {vivado}` | EDA tool |
| `--installation INSTALLATION` | Registered installation the Project may use |
| `--license-profile LICENSE_PROFILE` | Registered License Profile the Project may use |
| `--json` | Print the result as JSON |

### `booley eda grant revoke`

Revoke a Project's Grant

| Option | Description |
|---|---|
| `project` | Project folder of the Grant |
| `--kind {vivado}` | EDA tool |
| `--json` | Print the result as JSON |

### `booley host`

Check host readiness for the Sandbox without changing it

### `booley host doctor`

Check host readiness for the Sandbox without changing it

| Option | Description |
|---|---|
| `--verbose, -v` | Show extra detail that the default report omits |
| `--concise` | Hide successful check rows while preserving findings and final counts |

### `booley projects`

| Option | Description |
|---|---|
| `--json` | Emit machine-readable JSON |

### `booley projects discover`

Remember initialized Projects beneath explicit search roots

| Option | Description |
|---|---|
| `ROOT` | Directory to search for initialized Projects |
| `--json` | Emit machine-readable JSON |

### `booley projects forget`

Forget one root with no live Project Grants

| Option | Description |
|---|---|
| `project` | Project folder to forget |
| `--purge` | Also remove the Project's unused managed image tags and state volumes (agent login and history, Booley UI threads) |
| `--json` | Emit machine-readable JSON |

### `booley projects prune-stamps`

Remove the Sandbox issuance stamps of the named deleted Projects that are absent from the Project Inventory; keep their images and state volumes; with no ROOT, list them

| Option | Description |
|---|---|
| `ROOT` | Deleted Project whose stamps to remove |
| `--json` | Emit machine-readable JSON |
<!-- END GENERATED: cli-options -->

If a command misbehaves or this page is wrong, see
[When Booley itself misbehaves](USAGE.md#when-booley-itself-misbehaves).
