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

In Booley the Developer Agent writes the RTL and testbenches and drives the EDA
tools; the engineer decides what to build and judges the evidence. The product
supervises agents rather than editing code: agents stay in the
[Sandbox](#the-host-and-the-sandbox) with the EDA tools, and work is accepted
on deterministic checks. See
[ADR 0083](../adr/0083-position-booley-as-an-agentic-development-environment.md).

## The host and the Sandbox

Booley on the host manages Host Bootstrap, the Sandbox lifecycle, EDA
installation registrations and Project Grants, the egress proxy, the T3 Code
relay, and the idle reaper. Developer Agent commands run only inside the
Sandbox, with one known exception through shared Git metadata (see
[Security & Trust Model](#security--trust-model)).

Preparation runs in one direction: [Host
Bootstrap](../user/INSTALL.md#host-bootstrap), then Project Initialization
([SETUP.md](../user/SETUP.md)), then the Sandbox. A later step checks the
earlier one but never repairs it, so host-wide changes stay in one command the
user runs deliberately
([ADR
0056](../adr/0056-separate-host-bootstrap-from-project-initialization.md)).

The `booley-sandbox` image supplies the open-source simulation, lint,
synthesis, timing, and waveform stack
([SUPPORTED-EDA-TOOLS.md](../user/SUPPORTED-EDA-TOOLS.md)). The container runs
as the non-root `agent` user with the Project Root and Booley Directory mounted
in. It stops on `booley session down`, or when the idle reaper finds no open
T3 Code page, no terminal session, and no Booley activity for `[sandbox]
idle_timeout_seconds` in the host `config.toml` (default 2 hours). Image
customization is in
[SANDBOX.md](../user/SANDBOX.md#custom-sandbox-image).

### Why Docker

LLM agents run real EDA flows against the user's RTL and should not run loose
on the user's machine. Docker gives the boundary, though an agent can still
damage the working copy it was handed, so review stays essential. It also ships
one pinned toolchain, so users install no open-source EDA tools; a vendor tool
such as Vivado is mounted from the host.

In a controlled Ibex comparison of 190 measured legs, the container cost no
measurable EDA runtime.

### Why one container

One container per Project folder, not one per task, lets every session's Jobs
share one Memory Budget, one MCP server, and one Sandbox configuration
([ADR 0087](../adr/0087-admit-jobs-against-a-measured-memory-budget.md),
[ADR 0082](../adr/0082-let-t3-code-own-worktrees.md)). The cost is that every
worktree in it shares one trust domain.

## Agent sessions

`booley session up` starts the Sandbox and T3 Code in it, and prints a
link that pairs a browser. The browser reaches T3 Code through the T3 Code
relay, which Booley runs on the host's loopback. A Developer Agent session
runs as a T3 Code thread, which can have its own worktree
([ADR 0082](../adr/0082-let-t3-code-own-worktrees.md)). See
[SETUP.md](../user/SETUP.md) for the lifecycle and
[USAGE.md](../user/USAGE.md#developer-agent-sessions) for daily use.

The MCP surface is the same for every Agent CLI. Every Sandbox offers both
Claude Code and Codex
([ADR 0110](../adr/0110-offer-every-agent-cli-in-every-sandbox.md)); a
Specialist without a `[models]` entry runs on the first usable one, Claude Code
first ([ADR
0084](../adr/0084-run-each-specialist-on-the-agent-cli-its-model-implies.md)).
Billing is under [`[agent]`](../user/CONFIG.md#agent-clis-agent), Specialist
models under [`[models]`](../user/CONFIG.md#model-selection-models); sign-in is
in [SANDBOX.md](../user/SANDBOX.md#agent-cli-logins-in-the-sandbox).

`booley dashboard` serves the Booley Dashboard, a web page of each worktree's
Jobs for T3 Code's preview panel that also starts enabled built-in Booley Flows
and Specialists as Standalone Jobs
([ADR
0093](../adr/0093-show-jobs-per-worktree-in-the-t3-code-preview-panel.md)).

### Why T3 Code

T3 Code is built around supervising agents, and it already owns threads and
their worktrees, so Booley only adds worktree preparation and its
Dashboard ([ADR 0082](../adr/0082-let-t3-code-own-worktrees.md),
[ADR 0093](../adr/0093-show-jobs-per-worktree-in-the-t3-code-preview-panel.md)).

## The MCP server

One MCP server runs in the Sandbox. It is the only way the Developer Agent
reaches Booley Flows, Measurement, Specialists, B-Wave, and runtime status; the
agent never spawns EDA tools itself. The server submits each Flow, Measurement,
or Specialist run as a [Job](#jobs) and returns its run id at once; the agent
polls for the result. B-Wave queries run directly, outside any Job. Allowlists
control which MCP tools each agent sees. The MCP extension model is in
[MCP-TOOLS.md](MCP-TOOLS.md).

### Why an MCP server

Agent CLIs call MCP tools natively, so a Flow is a typed function call rather
than prose turned into a shell command. It also gives Booley:

- **Schemas with no drift**, derived from each command-line parser. A built-in
  Flow's or Specialist's comes from a Pydantic input model that a contract test
  keeps in step with its CLI options. `bwave` and the other utility tools also
  declare Pydantic input models; a test checks those of `booley_measure` and
  `booley_review` against their CLI commands.
- **Curated results**: exit code, output tails, and main report fields.
- **Hidden tools stay hidden**: allowlists remove them from the agent's list.

## Jobs

Every Flow, Measurement, or Specialist run is a Job, started by the MCP server
or by a human as a Standalone Job. Job admission budgets memory only: a Job
reserves its estimated peak and waits, QUEUED, until that fits in the Memory
Budget ([ADR 0087](../adr/0087-admit-jobs-against-a-measured-memory-budget.md)).
Running Jobs are never preempted, and an out-of-memory kill fails the Job with
a diagnostic. Reservations live in SQLite (see
[Why plain files](#why-plain-files)) and are freed only when the processes that
used them are provably gone. A `booley session` terminal command ends
every process it started, except a detached Standalone Job. See
[ADR 0113](../adr/0113-release-detached-job-workers-from-terminal-attachment-cleanup.md).

## Booley Flows

A **Booley Flow** deterministically turns a structured request into EDA tool
runs and their logs into metrics and a report. Once its Job is admitted, the
Flow resolves the Target with FuseSoC, which also builds the EDA tool command
for lint, sim, and fpga with Vivado; synth renders its own Yosys and OpenROAD
scripts, and fpga with nextpnr its own Yosys and nextpnr scripts.
Mutation testing is a Flow (`booley flow mutation`), not a Specialist. A Flow
that drives interchangeable EDA tools keeps one adapter per tool. Both catalogs
are in [FLOW_REFERENCE.md](../user/FLOW_REFERENCE.md).

### Why FuseSoC

Booley owns the build so that it can trust a result: it controlled the
invocation. FuseSoC maintains file-list ordering, typed parameters, and EDA tool
integrations ([ADR 0099](../adr/0099-run-fusesoc-through-booleys-launcher.md)).
The cost is that every Project needs a `.core` with a Target, with no per-call
escape hatch; a per-test non-RTL build step is
`[flows.sim].pre_run_commands`.

## Measurement

Measurement is how a commit is accepted under [Metric-Driven
Development](../GLOSSARY.md#metric-driven-development-and-reviews): `booley
measure` runs the Flows of every Target that declares Target Metrics in
`metrics.toml` and checks each result against its bound. A run that meets every
enforced metric makes a Measured Commit; locally that verdict is advisory, and a
run in CI is the trusted one
([ADR 0092](../adr/0092-measure-commits-against-target-metrics.md)). Through MCP
it runs as one Job.

## Specialists

**Specialists** are optional capabilities the Developer Agent invokes for one
task, with fresh context: the Reviewer and the Coverage Analyst. A Specialist
didn't write the code it checks, so it judges what is there rather than what was
intended. Each Specialist runs on the Agent CLI its configured model implies
([ADR
0084](../adr/0084-run-each-specialist-on-the-agent-cli-its-model-implies.md)).

## B-Wave

**[B-Wave](../../crates/bwave/GLOSSARY.md)** is Booley's waveform query layer.
A trace is too large for an LLM to read, so B-Wave answers structured
questions about signals, events, values, and time ranges in an FST store;
`bwave register --build` converts a VCD into one. The Booley Dashboard serves
a scoped [Waveform Viewer](../../crates/bwave/GLOSSARY.md) page
([ADR 0098](../adr/0098-draw-scoped-waveform-views-from-b-wave-data.md),
[Viewing waveforms](../user/USAGE.md#viewing-waveforms)).

### Why FST is the trace contract

Every successful traced run ends with a fresh FST store that B-Wave has proven
queryable. A VCD is an unindexed text log that must be parsed from the top;
FST is indexed and compact, and GTKWave and Surfer read it.

A Verilator Target that declares `--trace-fst` stays native. Otherwise Booley
traces VCD, the one format every simulator writes, and converts it to FST.

## State

A Project's Booley Directory splits into three folders (plus `t3-worktrees/`)
([ADR
0111](../adr/0111-split-the-booley-directory-into-config-common-and-build.md)):
`common/`, in the main checkout, is shared by every checkout (Session and Job
coordination, records, evidence, caches); `config/` is the checkout's versioned
Booley Config; `build/` holds its build trees and Flow reports.

### Why plain files

State such as evidence and Job records is plain JSON, inspectable with `ls` and
`cat`, at the cost of atomic renames and lock files. Job claims and Job
Resource History live in a SQLite database
(`.booley/common/runtime/jobs/slots/admission.db`) in write-ahead log mode.
There is no database server or state daemon.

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
