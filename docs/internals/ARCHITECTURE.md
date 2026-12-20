# Architecture

This page is for contributors and agents changing Booley. It explains how
Booley's parts fit together and why the main ones are built the way they are;
read it before changing the Sandbox, the MCP server, a Booley Flow, or Job
admission. It is not a usage guide: how to use Booley is in
[USAGE.md](../user/USAGE.md) and [CLI-REFERENCE.md](../user/CLI-REFERENCE.md).
Terms such as Booley Flow, Target, Specialist, and Sandbox are defined in the
[glossary](../GLOSSARY.md), and an architecture test enforces which packages may
import which.

## Overview

Booley is an agentic development environment (ADE) for RTL design and
verification. It makes EDA workflows drivable by LLM agents without trusting
the agents' claims: it wraps EDA toolchains as **Booley Flows** with
structured inputs and machine-checkable results, and exposes those Flows and
LLM-backed **Specialists** to the Developer Agent through MCP.

[![Booley architecture: on the host, Booley issues and supervises one Sandbox per Project folder, and the browser reaches T3 Code in it through the T3 Code relay on the host's loopback. In the Sandbox, T3 Code starts the Developer Agent sessions and shows the Booley Dashboard in its preview panel. The sessions edit the Project's Git worktrees (the main checkout plus the worktrees T3 Code creates for its threads, which Booley prepares) and call the one MCP server. The MCP server submits each Booley Flow or Specialist run as a Job, admitted against the Memory Budget. A Flow resolves the Target with FuseSoC, runs the EDA tools, and parses their logs into metrics and a report. B-Wave queries FST traces outside any Job. Vivado is mounted read-only from the host, and egress goes through the host's egress proxy by default.](../user/assets/architecture.svg#gh-light-mode-only)](../user/assets/architecture.svg)
[![Booley architecture: on the host, Booley issues and supervises one Sandbox per Project folder, and the browser reaches T3 Code in it through the T3 Code relay on the host's loopback. In the Sandbox, T3 Code starts the Developer Agent sessions and shows the Booley Dashboard in its preview panel. The sessions edit the Project's Git worktrees (the main checkout plus the worktrees T3 Code creates for its threads, which Booley prepares) and call the one MCP server. The MCP server submits each Booley Flow or Specialist run as a Job, admitted against the Memory Budget. A Flow resolves the Target with FuseSoC, runs the EDA tools, and parses their logs into metrics and a report. B-Wave queries FST traces outside any Job. Vivado is mounted read-only from the host, and egress goes through the host's egress proxy by default.](../user/assets/architecture-dark.svg#gh-dark-mode-only)](../user/assets/architecture-dark.svg)

The diagram reads from the outside in, and so does this page:

1. [The host and the Sandbox](#the-host-and-the-sandbox): Booley on the host
   prepares and supervises one container per Project folder, and all Booley
   work runs inside it.
2. [Agent sessions](#agent-sessions): the engineer reaches T3 Code in the
   Sandbox from a browser, and each Developer Agent session runs as a
   T3 Code thread; concurrent sessions get their own worktrees.
3. [The MCP server](#the-mcp-server): the one surface through which every
   session reaches Booley.
4. [Jobs](#jobs): how every run the MCP server starts shares the container's
   memory.
5. [Booley Flows](#booley-flows), [Measurement](#measurement),
   [Specialists](#specialists), and [B-Wave](#b-wave): what those runs do.
6. [State](#state): where Booley keeps what it records.
7. [Security & Trust Model](#security--trust-model): what the boundary
   protects and where it leaks.

### Why an ADE, not an IDE

An IDE is built around a person typing code. In Booley the Developer Agent
writes the RTL and testbenches and drives the EDA tools; the engineer decides
what to build, answers the agent's questions, and judges the evidence.
[Warp](https://www.warp.dev/articles/what-is-an-agentic-development-environment)
coined the term agentic development environment for a terminal where agents
are first-class.
[T3 Code](https://github.com/pingdotgg/t3code), an open-source control plane
for coding agents, is built the same way: it runs Claude Code and Codex
threads side by side and manages their git worktrees.

Booley differs from a software ADE in four ways:

1. **Sandboxed.** The agent and every command it runs stay inside the
   [Sandbox](#the-host-and-the-sandbox) container, with no host command
   channel and, by default, network access only through the egress proxy.
   That costs an RTL task little: it rarely needs the internet, while a
   software task often fetches packages or calls web APIs.
2. **EDA tools included.** The Sandbox Image ships the open-source EDA stack;
   a vendor tool such as Vivado is installed on the host and mounted into the
   Sandbox read-only.
3. **Deterministic checks.** Hardware tolerates far fewer bugs than software,
   so Booley accepts work on deterministic checks and measured metrics, not on
   the agent's word: [Booley Flows](#booley-flows) report area, timing, cycle
   counts, and coverage from fresh runs, and [Measurement](#measurement)
   checks them against the Project's Target Metrics.
4. **Hardware-specific tools.** [B-Wave](#b-wave) answers queries about
   simulation waveforms, and the Mutation Flow (`booley flow mutation`)
   measures how well a Target's tests catch injected RTL bugs.

The framing also decides where product work goes: into supervising agents
(several sessions at once, Job progress, fast review), not into editor features.
To read or edit code, the engineer uses their own editor on the host, on
the Project Root or a thread's worktree.

## The host and the Sandbox

Booley installed on the host manages Host Bootstrap, the Sandbox lifecycle,
EDA installation registrations and Project Grants, the egress proxy, the
T3 Code relay, and the idle reaper. Developer Agent commands run only inside
the Sandbox, with one known exception through shared Git metadata (see
[Security & Trust Model](#security--trust-model)).

Preparation runs in one direction: [Host
Bootstrap](../user/INSTALL.md#host-bootstrap), then Project Initialization
([SETUP.md](../user/SETUP.md)), then the Sandbox. A later step checks the
earlier one but never repairs it: `booley init --force` rebuilds only the
Project's own images, and when the base image is missing or stale it stops and
asks for `booley bootstrap --update`. This keeps host-wide changes in one
command the user runs deliberately.

The Sandbox is the shared execution and containment boundary. The
`booley-sandbox` image supplies the open-source simulation, lint, synthesis,
timing, and waveform stack, so most Projects need nothing installed; the
packaged EDA tools are listed in
[SUPPORTED-EDA-TOOLS.md](../user/SUPPORTED-EDA-TOOLS.md). The container runs
as the non-root `agent` user with the Project Root and Booley Directory
mounted in. It stops on `booley session down`, or when the idle reaper finds
no open T3 Code page and no terminal session in it and no Booley activity
for the last `[sandbox] idle_timeout_seconds` in the host `config.toml`
(default 2 hours).
Setup and image customization are in [SETUP.md](../user/SETUP.md) and
[SANDBOX.md](../user/SANDBOX.md#custom-sandbox-image).

### Why Docker

Booley runs LLM agents that execute real EDA flows against the user's RTL,
and those agents should not run loose on the user's machine. Docker gives the
Sandbox boundary: the agent has no host command channel and no unmediated
network. A misbehaving or hijacked agent can still damage the working copy it
was handed, so review stays essential.

The container is also a shared development environment. The whole open-source
stack (Verilator, Icarus, Verible, Yosys, OpenROAD, sv2v, `bwave`, Python) ships
in the image, so the user installs no EDA tools and everyone on a Project runs
the same pinned versions.

<details markdown>
<summary>The container costs no measurable EDA runtime</summary>

On a 16-core Intel Core i7-14650HX workstation, a controlled Ibex comparison ran
all four Ibex configurations through clean, warm, direct-runtime, and traced
Verilator simulation, plus Yosys/OpenROAD synthesis, as CPU-pinned
container/host pairs (190 measured legs). Pooled median differences ranged from
-0.13% to +0.20%, within ordinary run-to-run variation.

</details>

### Why one container

Cloud coding agents (Codex cloud, Devin) and research harnesses (SWE-agent,
OpenHands) start a fresh sandbox per task. Booley uses one container per
Project folder instead, because EDA Jobs such as synthesis need a lot
of memory. A container per agent would have to be sized for the largest Job
that agent might run, which wastes memory while it runs nothing that large.
In one container, every session's Jobs draw on one Memory Budget, and
[Job admission](#jobs) schedules them: a Job starts when its memory is free
and queues until then.

One container also suits T3 Code, which runs in it and holds every thread
of the Project in one app. Every thread shares one MCP server, one EDA
stack, and one Sandbox configuration; the MCP server routes a call that
names no `work_dir` to the calling thread's checkout
([ADR 0082](../adr/0082-let-t3-code-own-worktrees.md)), so another
parallel session is just another thread. The cost is that every worktree
in the container shares one trust domain.

## Agent sessions

`booley session up` starts the Sandbox and T3 Code in it, and prints a
link that pairs a browser. The browser reaches T3 Code through the T3 Code
relay, which Booley runs on the host's loopback. A Developer Agent session
runs as a T3 Code thread, which can have its own worktree
([ADR 0082](../adr/0082-let-t3-code-own-worktrees.md)). See
[SETUP.md](../user/SETUP.md) for the lifecycle and
[USAGE.md](../user/USAGE.md#developer-agent-sessions) for daily use.

The MCP surface is the same for every Agent CLI. Every Sandbox offers both
Claude Code and Codex; a Specialist without a `[models]` entry runs on the
first usable one, Claude Code first. Billing is under
[`[agent]`](../user/CONFIG.md#agent-clis-agent), Specialist models under
[`[models]`](../user/CONFIG.md#model-selection-models); sign-in and billing
are in [SETUP.md](../user/SETUP.md#sign-in-and-billing).

`booley dashboard` serves the Booley Dashboard, a web page of each worktree's
Jobs for T3 Code's preview panel that also starts enabled built-in Booley Flows
and Specialists as Standalone Jobs. The design is in
[ADR 0093](../adr/0093-show-jobs-per-worktree-in-the-t3-code-preview-panel.md).

### Why T3 Code

T3 Code is Booley's user interface because it is built around supervising
agents, where
[ADR 0083](../adr/0083-position-booley-as-an-agentic-development-environment.md)
directs an ADE's UI work. It holds Developer Agent sessions as threads and
gives each thread a terminal. It already gives a thread a worktree and
removes it with the last thread that uses it, so Booley only prepares each
new worktree; a second owner would disagree with T3 Code about names,
location, and removal
([ADR 0082](../adr/0082-let-t3-code-own-worktrees.md)). And T3 Code already
lists threads, so Booley adds only its Dashboard of Jobs, which T3 Code's
preview panel shows without a fork, as decided in
[ADR 0093](../adr/0093-show-jobs-per-worktree-in-the-t3-code-preview-panel.md).

## The MCP server

One MCP server runs in the Sandbox. It is the only way the Developer Agent
reaches Booley Flows, Measurement, Specialists, B-Wave, and runtime status; the
agent never spawns EDA tools itself. The server submits each Flow, Measurement,
or Specialist run as a [Job](#jobs) and returns its run id at once; the agent
polls for the result. B-Wave queries run directly, outside any Job. Allowlists
control which MCP tools each agent sees. The MCP extension model is in
[MCP-TOOLS.md](MCP-TOOLS.md).

### Why an MCP server

Claude Code and Codex both call MCP tools natively, so a Flow offered as an MCP
tool is a typed function call the model was trained to make, not prose it must
turn into a shell command. Both
[Anthropic](https://platform.claude.com/docs/en/agents-and-tools/tool-use/how-tool-use-works)
and [OpenAI](https://openai.com/index/function-calling-and-other-api-updates/)
train their models for native tool calls, and
[MCPVerse](https://arxiv.org/abs/2508.16260) measured a large accuracy drop when
the same tool definitions moved from the native tool list into the prompt. A
well-documented CLI can match the success rate, but in
[one Claude Code comparison](https://mariozechner.at/posts/2025-08-15-mcp-vs-cli/)
it cost about 40 times the tokens. The MCP surface also gives Booley:

- **Schemas with no drift.** An MCP tool's input schema is derived from its
  command-line parser, so the agent never needs a `--help` round-trip and no
  prompt doc can fall out of date. A built-in Specialist's schema comes from a
  Pydantic input model that a contract test keeps in step with its CLI options.
  The other built-in MCP tools (`bwave`, the Job, status, report and Target
  tools, and coverage evidence) also declare their inputs as Pydantic models;
  the schemas of `booley_measure` and `booley_review` are checked against their
  CLI commands.
- **Curated results.** The server returns the exit code, the tail of stdout
  (12,000 characters by default) and stderr, and the main report fields; the
  full report travels as structured content. Through a shell the agent gets raw
  output and has to remember to read the report.
- **Hidden tools stay hidden.** Allowlists remove MCP tools from the list the
  agent sees. With a CLI, the same restriction is only a request in the prompt.

## Jobs

Every Flow, Measurement, or Specialist run is a Job, whether the MCP server
submits it or a human starts it as a Standalone Job. The Job is the whole run,
not one EDA command. Job admission decides when each Job starts, and memory is
the only resource it budgets: Jobs started together slow down by competing for
CPU, but they fail by running out of memory.

- **Budget.** The Memory Budget is the container's memory limit
  (`[sandbox].memory`, else the host memory the container sees) minus a
  reserve for the agents, the MCP server, `t3 serve` and the headless Chrome
  processes, each measured while it runs.
- **Estimate.** A Job reserves its estimated peak memory: the largest recent
  peak recorded for the same Target and phase, plus headroom. A Job with no
  history borrows the largest estimate for that phase elsewhere in the
  Project, except ASIC synthesis and FPGA implementation, which borrow only
  from the same Target; with nothing to borrow, it runs alone. A Specialist
  instead reserves a fixed amount for each Agent CLI call it runs at once and
  records no history, because its memory depends on the Agent CLI, not on the
  Target.
- **Admission.** A Job starts when its reservation fits in the memory that is
  free; otherwise it waits, QUEUED, and holds no memory while it waits.
  Queue order is strict: interactive work before background work, oldest
  first within each. A Job that doesn't fit yet holds back every Job behind it
  in that order, so a big synthesis is not starved by later, smaller runs. A
  Job estimated above the whole budget waits until nothing else runs, then
  runs alone. A Job that needs a licensed EDA tool also needs a free seat
  under the Project's Seat Cap.
- **Running.** A running Job is never preempted. Its reservation shrinks as
  its phases finish and never grows, so it never waits partway through.
- **Out of memory.** On Linux, Booley launches EDA subprocesses with static
  `oom_score_adj = 500` while coordinators, the Developer Agent, the MCP
  server, and `t3 serve` stay at `0`; the kernel also weighs each process's
  memory, so the bias holds within the `50%` share bound of
  [ADR 0087](../adr/0087-admit-jobs-against-a-measured-memory-budget.md).
  A Job killed at the Sandbox's limit runs once and fails with a diagnostic
  naming the kill; its next run's estimate is raised. A kill while the Sandbox
  stayed below its limit is the host's: the Job fails with that cause.
- **Parallel tests.** Each test of a Simulation Record is admitted on its
  own, so free memory decides how many tests run at once, never more than the
  cores.

Reservations are rows in the local SQLite database
(`.booley/common/runtime/jobs/slots/admission.db`; see
[Why plain files](#why-plain-files)). Booley frees one only when the processes
that used it are provably gone; otherwise a Job whose root process died could
free its memory while its EDA tools still run, and the next Job would start on
top of them.

A `booley session` terminal command is supervised the same way: when it ends,
every process it started ends with it, so none keeps running on memory that
looks free. A detached Standalone Job started from it is the one exception: it
keeps running, and its reservation is held and recovered by its own process, as
[ADR 0113](../adr/0113-release-detached-job-workers-from-terminal-attachment-cleanup.md)
describes.

## Booley Flows

A **Booley Flow** deterministically turns a structured request into EDA tool
runs and their logs into metrics and a report. Once its Job is admitted, the
Flow resolves the Target with FuseSoC, which also builds the EDA tool command
for lint, sim, and fpga; synth renders its own Yosys and OpenROAD scripts.
Mutation testing is a Flow (`booley flow mutation`), not a Specialist: it needs
no model. The catalogs are in
[FLOW_REFERENCE.md](../user/FLOW_REFERENCE.md) and
[SPECIALISTS.md](../user/SPECIALISTS.md).

A built-in Flow that drives interchangeable EDA tools keeps one adapter per
EDA tool: simulation has Cocotb, Icarus, and Verilator; synthesis has Yosys
and OpenROAD; FPGA implementation has Vivado.

### Why FuseSoC

Booley owns the build: the layer that turns a design into the exact command
for each EDA tool. That ownership makes trusted results possible: Booley can
only trust a result it produced from an invocation it controlled. Booley, not
the agent's prompt, decides how a Flow runs.

Booley doesn't write that build system itself. FuseSoC is the most mature
open-source EDA build system and generates the per-tool command for most
Flows. File-list ordering, typed parameters,
per-flow targets, and the long tail of EDA tool integrations are code FuseSoC
maintains.

The cost is that every Project needs a FuseSoC `.core` with a Target before
Booley can build it. The setup skills write it, and for a Project with
existing file lists it is a mechanical restatement of them. Booley offers no
per-call escape hatch for ad-hoc files or defines: that would bring back a
second source-discovery path and builds Booley didn't control. The one thing a
`.core` can't express, a non-RTL build step per test, is covered by
`[flows.sim].pre_run_commands` rather than a parallel build path.

## Measurement

Measurement is how a commit is accepted under [Metric-Driven
Development](../GLOSSARY.md#metric-driven-development-and-reviews): `booley
measure` runs the Flows of every Target that declares Target Metrics in
`metrics.toml` and checks each result against its bound. A run that meets every
enforced metric makes a Measured Commit; locally that verdict is advisory, and a
run in CI is the trusted one. Through MCP it runs as one Job.

## Specialists

**Specialists** are optional capabilities the Developer Agent invokes for one
task, with fresh context: the Reviewer and the Coverage Analyst. A Specialist
didn't write the code it checks, so it judges what is there rather than what was
intended. Each Specialist runs on the Agent CLI its configured model implies.

## B-Wave

**[B-Wave](../../crates/bwave/GLOSSARY.md)** is Booley's waveform query layer.
A trace is too large for an LLM to read, so B-Wave answers structured
questions about signals, events, values, and time ranges in an FST store;
`bwave register --build` converts a VCD into one.

For visual inspection, the Booley Dashboard serves a scoped
[Waveform Viewer](../../crates/bwave/GLOSSARY.md) page in T3 Code's preview
panel backed by B-Wave data
([ADR 0098](../adr/0098-draw-scoped-waveform-views-from-b-wave-data.md),
[Viewing waveforms](../user/USAGE.md#viewing-waveforms)).

### Why FST is the trace contract

Every successful traced run ends with a fresh FST store that B-Wave has proven
queryable. A VCD is an unindexed text log: finding a signal's value at time T
means parsing from the top, which for a multi-gigabyte trace is a batch job,
not a query. FST is indexed and compact, which makes `bwave`'s time-range
reads, trigger sampling, and data tracing fast enough for an agent to iterate
on. GTKWave and Surfer read it, so a viewer needs no export step.

- **A Verilator Target that declares `--trace-fst` stays native.** It already
  has a matching C++ harness and trace options; Booley only points the output
  at an `.fst` path. Rewriting half of that setup could make the Verilator
  flags disagree with the harness, and converting through VCD would add work
  without adding evidence.
- **Otherwise Booley adds VCD tracing and converts the VCD to FST.** The
  converter is not specific to Icarus or Verilator: VCD is the one trace
  format every simulator writes, commercial ones included, so one VCD-to-FST
  converter covers every simulator Booley drives today and any it adds later.
  For a Verilator Target, when the native `bwave` binary is present,
  the simulator writes VCD into a named pipe while `bwave` converts it in
  parallel, so the large VCD never reaches disk and conversion overlaps the
  run. Otherwise, and for Cocotb and Icarus Targets, Booley converts after the
  run. A Target that already asks for VCD takes the same path without its
  options being rewritten.

## State

A Project's Booley Directory splits into three folders (plus `t3-worktrees/` at
the root for T3 Code worktrees). Common Booley State, which every checkout
shares (Session and Job coordination, Project-wide records and evidence, shared
caches), lives under `common/` in the main checkout's Booley Directory, and a
command run in any worktree reaches it there. Checkout Booley State belongs to
one checkout: Booley Config versioned with its code under `config/`
(`booley.toml`, `cores/`, hooks) and Build Booley State under `build/` (build
trees and Flow reports of its sources). The MCP server records evidence for
each call.

### Why plain files

Booley keeps most state in plain files: evidence state as JSON and Job records,
so that state can be inspected with `ls` and `cat`. Job claims and Job Resource
History live together in a local SQLite database
(`.booley/common/runtime/jobs/slots/admission.db`) in write-ahead log mode so
concurrent Jobs can admit, release, append records, and advance a committed
revision without lock files or whole-file rewrites. There is no database server
or state daemon, so nothing needs installing or keeping alive. For the
plain-file state, the cost is that atomic renames and lock files are the
concurrency primitives, and they take care to get right.

## Security & Trust Model

Booley treats the Developer Agent as untrusted, whether a bad action comes
from a mistake or from adversarial input. The Sandbox is the boundary: agents,
MCP tools, Flows, and EDA tools all run inside it, with no command channel to
the host.

- **Mounts.** The container gets the Project Root, its Booley Directory,
  linked worktrees, and resources the host explicitly granted. It gets no host
  home directory, SSH keys, Docker socket, or host EDA configuration. A
  mounted or symlinked `.ssh` is host authority and fails Doctor; a local one
  holding only `authorized_keys` just lets someone log in to the Sandbox.
- **Processes.** A non-root user, all capabilities dropped,
  `no-new-privileges`, and a PID limit. A memory limit applies only when the
  Project sets `[sandbox].memory`.
- **Network.** Egress is per Sandbox, not per Flow. By default every process
  reaches only the egress proxy's allowlist: the endpoints the Agent CLIs need
  plus the hosts in the host `config.toml` `egress_allowlist`. An
  [Unproxied Sandbox](../user/SANDBOX.md#host-configuration-configtoml) skips
  the proxy.
- **Host EDA tools.** The host registers an installation and grants it to a
  Project; Booley mounts it read-only and revalidates the grant before a
  Sandbox resumes. License traffic goes through a fixed-destination relay,
  not the proxy. A missing, stale, or revoked grant stops the Sandbox from
  starting; Booley never falls back to running the tool on the host.
- **Evidence inputs.** Protected Input checks guard the configuration that
  produces evidence.

**Known escape hatch:** the Sandbox can write the shared Git metadata. An
agent can plant Git configuration or hooks that a later Git command on the
host runs, Booley's own host-side Git calls included, with the host user's
authority and no Docker or kernel exploit. Doctor does not detect it. The fix
is tracked in [#1529](https://github.com/boldaxolotl/booley/issues/1529); see
the
[current precautions](../user/SANDBOX.md#known-sandbox-escape-through-shared-git-metadata).

The Sandbox removes most of the agent's host authority but is not complete
isolation. Besides the Git escape hatch, the remaining risks are container or
kernel escape, wrong host provisioning, vendor EDA tool behavior inside the
Sandbox, and license-server traffic the host approved.
