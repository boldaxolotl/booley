# Configuration reference

`.booley/config/booley.toml` holds your Project's Booley settings. This page
covers the Project-wide ones: Project identity, turning Flows and Specialists
off, Job limits, the Agent CLIs and their billing, models, Git submodules and
worktree hooks, and how long old Flow output is kept. Settings for one Flow or
the Sandbox live on their own pages; the table below says where.

You rarely edit this file by hand. The `booley-setup` skill writes it during
[setup](SETUP.md), and afterwards you ask the Developer Agent to change a
setting. `booley doctor` checks the file and names any setting it rejects. Come
here to look up what a setting means and what its default is.

## Where each setting lives

| Setting | Documented in |
|---|---|
| `[project]`, `enabled`, `[jobs]`, `[agent]`, `[models]`, `[submodules]`, `[retention]` | this page |
| `[flows.sim]` | [Simulation](FLOW-SIM.md#configuration-flowssim) |
| `[coverage.waivers]` and per-Target coverage settings | [Coverage](COVERAGE.md#configuration) |
| `[flows.lint]` | [Lint](FLOW-LINT.md#configuration-flowslint) |
| `[flows.synth]` | [ASIC synthesis](FLOW-SYNTH.md#configuration-flowssynth) |
| `[flows.fpga]` | [FPGA implementation](FLOW-FPGA.md#configuration-flowsfpga) |
| `[[synth_waivers]]` | [Synth Waivers](FLOW-SYNTH.md#synth-waivers) |
| `[flows.mutation]` | [Mutation testing](FLOW-MUTATION.md#configuration-flowsmutation) |
| `[sandbox]`, host `config.toml`, custom images | [SANDBOX.md](SANDBOX.md) |
| `[eda.<tool>]` | [Commercial EDA provisioning](SANDBOX.md#commercial-eda-provisioning) |
| `.core` files | [TARGETS.md](TARGETS.md) |
| Cocotb Targets | [Cocotb Targets](FLOW-SIM.md#cocotb-targets-python-testbenches) |
| `tests.toml` | [TESTS.md](TESTS.md) |
| `metrics.toml` | [Metric-Driven Development](METRIC-DRIVEN-DEVELOPMENT.md#write-metricstoml) |
| `reviews.toml` | [Reviewer](REVIEWER.md#declare-reviews-in-reviewstoml) |
| `.booley/config/doctor-waivers.toml` | [Doctor waivers](DOCTOR.md#doctor-waivers-doctor-waiverstoml) |

## booley.toml

The file sits at `config/booley.toml` in the Booley Directory
(`.booley/config/booley.toml` at the top of your repository).
`[project].name` is the Project's name; Booley UI lists the Project under it.

## Flow and Specialist availability: `enabled`

Every Flow and Specialist is on by default. Turn one off when the Project has no
use for it, for example ASIC synthesis on an FPGA-only Project:

```toml
[flows.synth]
enabled = false

[specialists.coverage_analyst]
enabled = false
```

A disabled Flow disappears from what the Developer Agent can run. A disabled
Specialist also disappears from `booley specialist` and from agent sessions. The
value must be `true` or `false`, and Doctor rejects Specialist names it doesn't
know. Custom Flows and Specialists your Project adds use the same switch.

After changing `[flows.<name>].enabled` or `[specialists.<name>].enabled`, run
`booley session down` then `booley session up` on the host so the Developer
Agent sees the updated list of Flows and Specialists. See
[Applying Sandbox changes](SANDBOX.md#applying-sandbox-changes).

<details markdown>
<summary>With host-installed licensed tools</summary>

When a Project is configured to use a Vivado Grant, toggling the FPGA Flow's
`enabled` setting changes the Sandbox's Vivado mount or license setup: apply
it with [the Sandbox settings steps](SANDBOX.md#applying-sandbox-changes)
instead. See
[Commercial EDA provisioning](SANDBOX.md#commercial-eda-provisioning).

</details>

To choose a Specialist's model, see [`[models]`](#model-selection-models).

## Jobs & concurrency (`[jobs]`)

Parallel Developer Agents don't know what the others started, so together their
EDA tools can need more memory than the Sandbox has; the kernel then kills one
(an OOM kill) and its run is lost. Booley guards against that by admitting work:
every Flow or Specialist run is a **Job**, and every Job is admitted against a
**Memory Budget**. Jobs start first come, first served, each once its memory
reservation fits in what the budget has left; until then it waits instead of
failing. The first Job that cannot start holds back every Job that arrives
after it. So a small Job can wait behind a larger earlier one even when memory
looks free; in exchange, a large Job is never held back forever by smaller
ones. There is no limit on waiting Jobs: a Job waits until it runs or you
cancel it. Running Jobs are never interrupted. For example:

```toml
[sandbox]
memory = "32g"           # the Sandbox's memory limit; the Memory Budget comes from it

[jobs.seats]
# vivado = 1             # licensed seats Booley may use at once; required for Vivado
```

The Memory Budget comes from the Sandbox's memory limit, `[sandbox].memory`,
less what the running agents and Booley's own services use. Without
swap the budget is smaller, so fewer Jobs run at once: give the Sandbox
[swap](SANDBOX.md#project-settings-sandbox). Without `[sandbox].memory` the
Sandbox has no limit, so Booley starts from the machine's installed memory;
`booley doctor` warns while it is unset and ASIC synthesis or FPGA
implementation is enabled, and notes it otherwise.

Earlier runs predict the next, so Booley Flow Jobs reserve the largest peak on
record for them ([resource history](#job-resource-history)), memory and swap
together, plus a margin. Specialists reserve a fixed amount, and a Mutation
Flow reserves memory for each build and simulation. With no record of its own,
a Flow Job borrows from the same step on the same Target, then anywhere in the
Project. ASIC synthesis and FPGA implementation borrow only from the same
Target, because their memory grows with the design: the first run of such a
Target runs alone, and Booley says it has no measurement yet. A step with no
record at all also runs alone. A Simulation Record gives each Test Run its own
[Run View](FLOW-SIM.md#sim-working-directory-flowssimrun_cwd) by default, so
its tests run in parallel while their reservations fit; they run one at a time
under `--coverage` or when attempts share a run directory. A physical-mode ASIC
synthesis Job lowers its reservation to what OpenROAD needs once Yosys
finishes. A Target's [Pre-Sim
Commands](FLOW-SIM.md#pre-sim-commands-flowssimpre_run_commands) and the
coverage merge reserve as much as that Target's build until Booley has measured
them.

If the kernel kills a Job for running out of memory because the Sandbox has
used `[sandbox].memory` plus its
[swap](SANDBOX.md#project-settings-sandbox), the Job fails and its result
names the kill, the limit and the memory the next run reserves. Raise
`[sandbox].memory`, or run less in parallel. When one test of a Simulation
(with its Pre-Sim Commands) is killed after the shared build, only that test
fails and the others keep running. A Mutant whose build or simulation is
killed counts as inconclusive.

If the host itself runs out of memory while the Sandbox stays below that
limit, the result says so: free memory on the host, or lower
`[sandbox].memory` and recreate the Sandbox, then run the Job again. A kill
Booley cannot see (inside a FuseSoC generator, for example) is a plain
failure.

Limits apply to one Project.

`[jobs.seats]` caps the licensed seats of a commercial tool, such as `vivado`.
Every licensed tool a Project uses needs one: without it Doctor fails and the
Flow is refused.

<details markdown>
<summary>With host-installed licensed tools</summary>

Seat Caps don't share commercial license seats between Projects. See
[Commercial EDA provisioning](SANDBOX.md#commercial-eda-provisioning).

</details>

### Job resource history

Booley measures every Flow Job's peak memory, peak swap, CPU time, and
wall-clock time, and keeps the newest 20 runs per Target and Job phase, with no
overall cap. An entry with no run in the last 90 days is deleted the next time
any Job records. Peak memory counts the Job's temporary files only when `TMPDIR`
is on tmpfs. `booley resources` prints the run count, which counts each Job
once, and the minimum, median, and maximum peak memory and wall-clock time for
each, and the peak swap of an entry that swapped (`--json` for scripts). Use it
to choose `[sandbox].memory`. Each Test
Variant of a simulation has its own entry (`tests=first+slow`; the default
Variant keeps the bare Test name), and the seeds of one Variant share it. A
synthesis run also has an entry for each tool (`sv2v`, `yosys`, `openroad`).
Flow runs that `booley doctor` starts are not recorded. Booley stores the
history in `.booley/common/runtime/jobs/slots/admission.db` (a SQLite
write-ahead log database in the main checkout's `.booley` directory). When the
first Job records into that database, an existing `.booley/common/runtime/resources/history.json`
is imported once, or kept as
`.booley/common/runtime/resources/history.json.unreadable-<time>` if it is not
valid JSON or was written by another Booley version. If the history is
unreadable, `booley resources` exits with an error and Flow Jobs treat the
history as unknown and run alone.

## Agent CLIs (`[agent]`)

Booley runs the Developer Agent and the Specialists on an **Agent CLI**:
Claude Code (`claude`) or Codex (`codex`). Every Sandbox offers both; see
[Agent CLI logins in the Sandbox](SANDBOX.md#agent-cli-logins-in-the-sandbox).

A Specialist without a [`[models]`](#model-selection-models) entry runs on the
first Agent CLI that is signed in (or has its API key, under
`auth = "api_key"`), Claude Code before Codex. With none signed in, the
Specialist fails and names what each CLI needs. To run a Specialist on a
particular CLI, give it a `[models]` entry.

`[agent]` sets what bills each CLI and who commits in the Sandbox.

### Pinning what bills (`[agent] auth`)

When both a subscription and an API key are available, `auth` decides which one
pays:

```toml
[agent]
auth = "subscription"   # "subscription" or "api_key"
```

- **`subscription`**: your Claude or ChatGPT plan pays, and Booley removes API
  keys from the agents' environment.
  [Sign in inside the Sandbox](SANDBOX.md#agent-cli-logins-in-the-sandbox).
  When you hit a Claude rate limit that resets soon, Booley waits and retries a
  Specialist call; otherwise, and always on Codex, the call stops and you run it
  again after the reset.
- **`api_key`**: the API key pays, per token.

Leave `auth` out and the subscription pays, whatever API key is exported.

To pay with API keys from the start, export `ANTHROPIC_API_KEY` (Claude Code) or
`OPENAI_API_KEY` (Codex), then run `booley init --auth api-key` (with a hyphen).
It records `api_key` for every Agent CLI. Commands that create or rebuild the
Sandbox, such as `booley session up`, read the key from your shell too.

To save a Codex key instead of exporting it in every shell, run
`booley auth --cli codex` on the host and paste the key. It is stored in
`~/.config/booley/`, outside every Project, so it can't be committed by
accident. Then set `auth` for Codex to `api_key` and run
`booley session refresh`.

A single value applies to both CLIs. To bill each CLI differently, use a
table with one entry per CLI:

```toml
[agent.auth]
claude = "subscription"
codex = "api_key"
```

`booley doctor` checks each Agent CLI the Sandbox offers, and each CLI a
`[models]` entry runs a Specialist on. A CLI is usable when it has the
credential its `auth` accepts: a sign-in, a token, an API key, or the gateway.

- **No usable CLI**: Doctor fails when no offered CLI is usable.
- **A `[models]` entry's CLI** that is not usable fails, naming the entry.
- **Any other CLI** that is not usable gets a note, not a warning, naming how
  to sign in or which key to export.

On the host, `booley host doctor` leaves `subscription` sign-in to the
Sandbox. It fails an `api_key` CLI without its key only when a `[models]`
entry runs on that CLI. Otherwise the missing key is a note when the other CLI
has its API key, and a warning when that CLI's login can't be checked from the
host.

To see which login each Agent CLI would use, run `booley auth --status` in a
container terminal. On the host it checks only `api_key` CLIs.

### Git identity (`[agent.git]`)

The name and email that commits made inside the Sandbox carry, whether the
agent, you in the terminal, or the editor's Git panel makes them:

```toml
[agent.git]
name = "Expected Developer"
email = "developer@example.com"
```

Without it, commits use `Dev <dev@localhost>`. It overrides any gitconfig in the
Sandbox and leaves your host checkout alone; `git -c`, `--author`, and
`GIT_AUTHOR_*`/`GIT_COMMITTER_*` still win. After a change,
[recreate the Sandbox](SANDBOX.md#applying-sandbox-changes). Doctor run
in the Sandbox warns when Git would use another identity, and names the fix.

## Model selection (`[models]`)

Each Specialist has its own `[models]` key. The model you name decides which
Agent CLI runs that Specialist: `claude-*` models run on Claude Code and
`gpt-*` models on Codex:

```toml
[models]
reviewer = "gpt-6-astra"   # runs on Codex
codex_effort = "medium"    # reasoning effort for Codex Specialists (default: "high")
```

The `[models]` keys are `reviewer`, `coverage_analyst`, and `codex_effort`. Any
other key, a model that is neither `claude-*` nor `gpt-*`, or an invalid
`codex_effort` value stops Booley from loading the config, and `booley doctor`
names the entry. A Specialist whose `[models]` CLI isn't signed in fails, naming
the entry. `[models]` configures Specialists only: you choose a thread's model
and reasoning effort in Booley UI, and a Developer Agent outside it uses your
Agent CLI's own settings.

Codex Specialists default to `high` reasoning effort. Set `codex_effort` to one
of `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, or
`persistent` to change it. `codex_effort` applies to Codex Specialists only;
Claude Code Specialists ignore it.

A Specialist without an entry runs on the
[first usable Agent CLI](#agent-clis-agent) with that CLI's built-in model, so
most Projects need no `[models]` at all:

| Used by | Claude Code | Codex |
|---|---|---|
| Specialists | `claude-opus-5-5` | `gpt-6.1-sol` |

Booley passes the model to the Agent CLI as written and never swaps it: if your
account can't run it, the Specialist fails and the error names the `[models]`
entry to change. `booley doctor --deep` checks every model ahead of time.

## Worktrees

### Worktree setup hooks (`.booley/config/hooks/`)

Keep Project setup scripts, such as a `.booley/config/hooks/post-setup.sh` that
builds a toolchain or fetches vectors, under `.booley/config/hooks/`.
`booley worktree prepare` runs `post-setup` (`.sh`, `.py`, or no suffix) in the
worktree, with `BOOLEY_WORKTREE` set to the worktree. The output is shown and
logged, and a failure removes what the run created. Keep generated build
outputs ignored by Git. `booley measure` runs the same hook in its checkout of
the commit; see [Limits](METRIC-DRIVEN-DEVELOPMENT.md#limits).

When `booley session up` starts the Sandbox, it also runs the hook in the main
checkout, before Doctor's [automatic check](DOCTOR.md#automatic-checks). The
output is shown and logged to
`.booley/common/worktrees/.logs/main-checkout.log`. If the hook fails there, a
warning names the hook and its log, and the Sandbox still starts.

## Git submodules (`[submodules]`)

Baseline comparisons and `booley measure` export the target commit and its
pinned submodules. Booley reads each submodule's objects from your local
checkout at the same path without cloning anything, so private SSH URLs are
fine. Recursive submodules work the same way.

Run this once on the host:

```bash
git submodule update --init --recursive
```

Each selected submodule must be initialized locally and hold the objects for
the commit the target revision pins. Otherwise the run stops with
`submodule objects missing for <path>` and tells you to run
`git submodule update --init`. Booley always exports the pinned commit, even
when your live submodule checkout is on a different commit.

To export only some submodules (skip a large docs or board submodule nothing
builds from), list the ones you want in `booley.toml`:

```toml
[submodules]
paths = ["deps/bus_pkg", "deps/axi_verif"]
```

Without `paths`, every top-level submodule is exported; `paths = []` exports
none. Unlisted submodules are left out of the export.
Submodules nested inside a listed one are always exported.

## Old Flow output (`[retention]`)

When a Flow starts, Booley deletes that Flow's old report run folders, every
old finished Flow console transcript, and the Simulation, FPGA, Synthesis, Lint
and `booley targets <name>` build folders no run has used for a while, in the
checkout it runs in. It also deletes old session folders under `common/job_logs/`
in the Main Booley Directory, where the Developer Agent and your CLI Specialist
and `measure` runs write their output:

```toml
[retention]
flow_reports_days = 30
build_trees_days = 14
job_logs_days = 30
```

`flow_reports_days` is the age in days, a whole number, `30` by default; `0`
keeps every report and transcript.
[Cleaning up reports](FLOW_REFERENCE.md#cleaning-up-reports) says what is
always kept. `build_trees_days` is how many days a build folder may go unused,
a whole number, `14` by default; `0` keeps every build folder.
[Cleaning up build folders](FLOW_REFERENCE.md#cleaning-up-build-folders)
says what is always kept. `job_logs_days` is the age in days of a `common/job_logs/`
session folder, a whole number, `30` by default; `0` keeps every session. All
three keys are read from the `booley.toml` of the checkout the Flow runs in. An
invalid value turns the whole cleanup off, and `booley doctor` names it.

## Advanced setups

Every Flow builds from a FuseSoC `.core` Target (see [Design
description](TARGETS.md#design-description-core)). Two extension points remain
for what a `.core` can't express:

- **A build step per test**, such as compiling the selected test's firmware or
  staging vectors: [Pre-Sim
  Commands](FLOW-SIM.md#pre-sim-commands-flowssimpre_run_commands).
- **A new kind of check** with its own pass criteria: a custom MCP tool, below.

The EDA tools Booley supports are listed in
[SUPPORTED-EDA-TOOLS.md](SUPPORTED-EDA-TOOLS.md).

### Custom MCP tools

A Project can add its own MCP (Model Context Protocol) tools for the Developer
Agent as Python files in `.booley/config/mcp_tools/`. The Sandbox discovers them
when it starts, and the agent calls them like the built-in ones; ask it to write
one. To switch one off, prefix its filename with `_`, for example
`_project_check.py`.

After adding, editing, or switching off a custom MCP tool, run
`booley session down` then `booley session up` on the host so the Developer
Agent sees the updated list of custom MCP tools. See
[Applying Sandbox changes](SANDBOX.md#applying-sandbox-changes).

## Something wrong here?

If a setting on this page doesn't behave as described, or you wish one existed,
type `/booley-feedback` in the Developer Agent chat, [open an
issue](https://github.com/boldaxolotl/Booley/issues/new), or email
[boldaxolotl@proton.me](mailto:boldaxolotl@proton.me).
