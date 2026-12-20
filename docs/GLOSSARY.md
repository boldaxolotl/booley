# Booley glossary

This is the canonical vocabulary for concepts shared across Booley, written for
contributors and agents who write Booley's code, prompts, and docs. Look a term
up here when it is unfamiliar and use it exactly as defined; this is not an
onboarding sequence. Each entry says what a term means, not how it is built:
behavior and configuration belong in the user and internal docs. The
[context map](../GLOSSARY-MAP.md) points to the vocabularies that one context
owns, such as B-Wave.

Booley is an **agentic development environment (ADE)** for RTL design and
verification: the working environment where an engineer directs and supervises
Developer Agents doing RTL work, one session or several in parallel. The
Developer Agent runs in an isolated **Sandbox** with Booley Flows and
Specialists.
_Avoid_ (for the product itself): IDE, agentic RTL IDE, framework, system, library, platform, toolkit, package, harness

The glossary also records words to _avoid_. Booley's concepts collide with
overloaded industry words such as “tool,” “agent,” “target,” and “harness”; one
term per concept keeps prompts, documentation, and code aligned. Treat
each entry's _Avoid_ terms as rejected synonyms rather than loose alternatives.

## Using Booley

### Lifecycle

How a host and codebase become ready for Booley work. **Host Bootstrap** prepares
reusable host capabilities, **Project Initialization** reconciles one **Project**'s files,
and **Project Setup** adapts that Project to its design.

**Host Bootstrap**:
Idempotent, Project-independent preparation of the host environment and the current user's Booley integrations for the installed Booley version.
_Avoid_: Project bootstrap, machine setup, installation

**Project Initialization**:
Idempotent, location-neutral reconciliation of one codebase's Project files
(Booley Directory, Git integration, guidance links), making it a **Project**
without interpreting its design and without Docker, host credentials or
**Sandbox Issuance** ([ADR
0085](adr/0085-run-project-initialization-anywhere.md)).
_Avoid_: Project bootstrap, Project enrollment, Project Setup

**Project Setup**:
Design-aware adaptation and validation of an initialized **Project**, including its design description, verification intent, and Developer Agent guidance.
_Avoid_: Project Initialization, onboarding, porting

### Execution

How and where Booley work runs. The **Sandbox** is the execution environment;
the remaining entries are the machinery inside.

**Developer Agent**:
The agent of an agent session (Claude Code or Codex) in a **Sandbox**. It
authors code and chooses which **Booley Flows** and **Specialists** to use. A
human steers it through its CLI in a Sandbox terminal. Commits are accepted by
[Metric-Driven Development](#metric-driven-development-and-reviews).
_Avoid_: coding agent, host agent, main agent, outer agent

**Agent CLI**:
The coding-agent program an agent runs on: Claude Code (`claude`) or Codex
(`codex`). Every **Sandbox** offers both. A **Specialist** runs on the Agent CLI
its model implies, else on the first usable one, Claude Code first.
_Avoid_: agent app, provider (in user-facing text)

**Visitor mode**:
The billing policy under which an **Agent CLI** in a hand-written **Sandbox**
uses the credential the person in it signs in with or exports, else the gateway
the spec provides. A Project selects it by recording `visitor` in `[agent] auth`.
_Avoid_: auto

**Sandbox**:
The isolated environment, one per opened project folder, where all Booley work
executes: file access, shell, git, EDA subprocesses, MCP servers, logs, and
secrets. Its **Sandbox Policy** is the shared isolation rule set for mounts,
credentials, memory, process limits, capabilities, and egress. Docker by
default. Egress goes through the egress proxy, and the Sandbox's enforcement
layer blocks direct egress unless it is an **Unproxied Sandbox**.
_Avoid_: Session Runtime, Session Container, Docker Session, MCP sandbox; per-Flow network policy (for Sandbox Policy)

**Sandbox Image**:
The reusable immutable filesystem and installed-program artifact from which
**Sandboxes** are created: a Booley-owned, Project-derived, or external image. A
mutable tag is only a locator, not the image's identity.
_Avoid_: Runtime Image, Session Image, sandbox tag, container, Dockerfile

**Sandbox Issuance**:
The host-owned act of sealing and vouching for one exact Sandbox specification, including its immutable image, trusted mounts, network policy, and granted provisioning inputs. It is distinct from **EDA Provisioning**, which decides where EDA installation files originate.
_Avoid_: Session Runtime Issuance, EDA runtime spec, provisioning issuance

**Protected Input**:
A file that decides how evidence is produced: Booley configuration
(`booley.toml`, `tests.toml`, `metrics.toml`, `reviews.toml`) and coverage
waivers. A Measurement Report flags edits to them as protected edits, and
switches to an amber header when `metrics.toml`, `tests.toml`, or coverage
waivers changed.
_Avoid_: frozen file, locked config, Scope

**Session**:
One agent client thread working in one checkout: a **Booley UI** thread, or a
Claude or Codex conversation. A Job records the Session that started it.
_Avoid_: connection, tab, MCP session, Sandbox session

**Sandbox Attachment**:
The connection method by which a human-facing app or a script uses a
Sandbox: **Booley UI** or `booley session` terminal attachment.
_Avoid_: Runtime Attachment, remote, tunnel, app bridge

**Doctor**:
The diagnostic command for Booley's build and execution machinery in a
**Project**'s environment, including integration with Project build
configuration. Correctly executed and interpreted design failures are compatible
with healthy machinery; see the [Doctor reference](user/DOCTOR.md).
_Avoid_: design verification, Ticket Preflight, acceptance gate

**Unproxied Sandbox**:
A **Sandbox** that explicitly opts out of Booley's egress proxy, so agents and
tools reach the network the platform provides, such as a Codespace. It is never
inferred; Doctor keeps it visible as the waivable WARN `sandbox.unproxied` ([ADR
0077](adr/0077-declare-unproxied-sandboxes-explicitly.md)). It is the declared
way out when the Sandbox leaks to public addresses: a `proxy` Sandbox that
does so FAILs instead. The declaration is not a boundary, and a process can
set it for itself.
_Avoid_: no proxy, open egress, direct egress

**EDA Provisioning**:
The policy selecting whether one EDA kind is image-provisioned or
host-provisioned for a **Sandbox**: where installation files originate, never
where EDA processes execute. An **Image-Provisioned Sandbox EDA Tool**, the
default, is installed in the Sandbox Image; a **Host-Provisioned Sandbox EDA
Tool** has files supplied by the host.
_Avoid_: execution location, EDA backend; host execution, host EDA flow, trusted tool, bare tool (for a provisioned tool)

**Job**:
A run of a Booley Flow or Specialist, tracked by a Job record and its `run_id`
from submission to a terminal result. A Developer Agent's Job follows a submit →
poll contract; one waiting for admission against the Memory Budget shows QUEUED
and can be cancelled by `run_id`.
_Avoid_: task, process, async call

**Standalone Job**:
A Job with no owning session, started by a human from a Sandbox shell or the
Booley Dashboard. It is admitted against the Memory Budget like any other Job.
_Avoid_: human run, dashboard job, manual job

**Job admission**:
How a Job starts: it reserves its estimated peak memory, and Jobs start in
arrival order, each once its reservation fits the Memory Budget, the
Sandbox's memory limit less a reserve for the agents. The first Job that cannot
start holds back every later one ([ADR
0087](adr/0087-admit-jobs-against-a-measured-memory-budget.md)).
_Avoid_: Job class, Job type, Job kind, queue

### Configuration

The design-description primitives Booley references but does not own. **Target** is the load-bearing one: almost every other entry binds to a Target by name.

**Project**:
A codebase on which Project Initialization has run, with a **Booley Directory** for its configuration and state.
_Avoid_: repo, workspace

**Booley Directory**:
Where Booley keeps everything for a **Project**: configuration, evidence, logs,
and worktrees; by default `.booley/` at the **Project Root**. **Common Booley
State**, what all checkouts share, lives only in the **Main Booley Directory**;
**Checkout Booley State** belongs to one checkout: its **Booley Config** and
its **Build Booley State**. A linked worktree's **Worktree Booley Directory**
holds only Checkout Booley State.
_Avoid_: Project directory, Project dir, Project data, state dir; global state, worktree state (for Common or Checkout Booley State)

**Booley Config**:
The versioned part of a checkout's **Booley Directory**: the **Project**'s
Booley configuration, committed with the RTL.
_Avoid_: settings, Project config (for the whole Booley Directory)

**Build Booley State**:
The generated part of a checkout's **Booley Directory**, tied to that
checkout's sources: build trees, Flow reports, locks and logs, not only build
output.
_Avoid_: build dir, build output (for all of it), source-tied state

**Project Root**:
The top directory of a **Project**'s codebase checkout, and the default home of its **Booley Directory**.
_Avoid_: Project directory, Project checkout, repo root

**Main Booley Directory**:
The **Booley Directory** of the main checkout. It holds the Common Booley State
and the main checkout's Checkout Booley State, and so owns the **Project**'s
lifecycle files.
_Avoid_: control Project, control Project directory, session Project

**Snapshot**:
A linked worktree's **Booley Directory** when Git does not track it: a copy of
its configuration taken when the worktree is prepared.
Results, logs, and Common Booley State stay in the Main Booley Directory.
_Avoid_: clean snapshot, project copy

**Feature Flag**:
A maintainer-only switch, registered in `FEATURE_FLAGS` and enabled per
**Project**, that keeps an unfinished major feature or breaking change
invisible until a minor release deletes it.
_Avoid_: feature toggle, experiment

**Project Inventory**:
The host-owned catalog of canonical Project paths and their **Project Grants**, including Projects whose **Booley Directory** is missing or uninitialized.
_Avoid_: Project registry, workspace list, filesystem scan

**License Profile**:
A host-owned record of one approved commercial-license topology: its fixed
server identity, literal upstream address, and license-manager ports. A
**Project Grant** authorizes it for one Project Root and EDA kind; Project
configuration never selects one. A Sandbox reaches it via a **FlexNet License
Relay**, a fixed-destination raw-TCP gateway, by its **FlexNet SERVER Host
Identifier**.
_Avoid_: project license config, license server setting; license proxy, server hostname (for the relay)

**Project Grant**:
Host-owned authorization for one exact canonical Project path and EDA kind to
use an **EDA Installation Registration**, the host's record of one approved
host-provisioned installation; a **License Profile**; or both. A moved or copied
Project is a different path and needs its own grant.
_Avoid_: workspace allowlist, project enrollment, inherited repository access; tool enrollment, mount registration (for a registration)

**Target**:
A named FuseSoC `.core` build target, the single source of truth for one
design-description: filesets, typed parameters with their values, defines, and
top module. Booley's tests (`tests.toml`) bind to a Target, and a
Booley Flow selects it by name ([naming](user/TARGETS.md#target-authoring),
[selection](user/FLOW_REFERENCE.md#choosing-targets)).
_Avoid_: Design Configuration, build config, profile, named config

**Cocotb Target**:
A sim **Target** whose testbench is a cocotb Python module, declared in the
Target's flow options rather than authored as HDL. Its **Tests** are cocotb test
functions registered in `tests.toml`, and its verdicts come from cocotb's
`results.xml`, not from a **Simulation Sentinel**.
_Avoid_: python testbench config, cocotb core, cocotb suite

**Pre-Sim Commands**:
Project-declared shell commands that Booley executes inside the **Sandbox**
immediately before each simulator process, for non-RTL per-test build steps that
FuseSoC cannot express. They run once per Test Run, or once per batch for a
**Cocotb Target** outside a coverage run.
_Avoid_: Pre-Run Commands, pre-test hook, prebuild adapter, test fixture script

### Flows, EDA tools, and MCP tools

**Booley Flow**:
Deterministic end-to-end orchestration: `lint`, `sim` (Simulation), `synth`
(ASIC Synthesis), or `fpga` (FPGA Implementation), invoked through MCP or the
CLI inside the **Sandbox**. Every Booley Flow builds its command for a resolved
**Target** through Booley's FuseSoC/Edalize path, executes it inside the
Sandbox, and interprets the result into evidence.
_Avoid_: B-Tool, mechanical tool, utility, command

**EDA tool**:
Concrete external program driven by a Flow, such as Verilator, Icarus, Verible,
Yosys, or Vivado. A Target's EDA-selection field normally selects the program;
the FPGA Flow always drives Vivado. The Booley Flow, not the EDA tool, owns
orchestration, evidence normalization, and artifacts.
_Avoid_: bare tool, Booley Flow, backend

**MCP tool**:
Protocol-level mechanism used to invoke a Flow or Specialist. MCP tools are implementation details rather than Booley's product taxonomy: describe the invoked capability as a **Booley Flow** or **Specialist** unless the protocol boundary itself is the subject.
_Avoid_: bare tool, Booley Flow (when referring specifically to the protocol endpoint)

**Elaboration Check**:
A fast Simulation Flow mode that compiles, elaborates, and links a simulation
Target without running its tests. It does not yield `sim` evidence, which
requires test execution.
_Avoid_: syntax check, compile-only, Elaboration Flow, simulation substitute

**Specialist**:
An optional capability the **Developer Agent** invokes for one task, with fresh
context and no history: the Reviewer and the [Coverage
Analyst](../src/booley/flows/sim/GLOSSARY.md)
([list](user/SPECIALISTS.md)). Under **Specialist
Source Isolation**, one that judges one side of the RTL/testbench divide cannot
see the other side's sources.
_Avoid_: agentic MCP tool, agent, worker; optional blindness, reviewer independence (for Specialist Source Isolation)

**Custom Flow**:
A project-authored Booley Flow that does not ship with Booley, implemented under
`.booley/config/mcp_tools/` and discovered and invoked like the built-in Flows.
It adds a new Flow alongside the built-ins (for example, a DRC check); it does
not replace the EDA tool an existing Flow drives.
_Avoid_: Custom Tool, plugin, user tool, project tool

**Mutation Flow**:
The Booley Flow `booley flow mutation` that measures how well a Target's tests
catch injected RTL bugs: it injects **Mutants** made by fixed Mutation
Operators, runs the tests against each, and reports how many are detected. It
runs no model, so equal sources and settings give equal Mutants ([ADR
0088](adr/0088-generate-mutants-deterministically-in-a-mutation-flow.md)).
_Avoid_: mutation agent, LLM mutation, fault injection

**Mutant**:
One seeded source change with a stable ID, made by a **Mutation Operator**, one
rule of Booley's fixed table (such as swapping a relational operator) that
Projects cannot change, and judged detected or not detected by the Target's
tests. Its ID comes from the change and its enclosing design unit, so it
survives edits elsewhere.
_Avoid_: mutation (for one change), variant, fault; mutator, mutation rule (for an operator)

**Synth Waiver**:
An entry, approved by merging, that lets one module definition contain
latches or combinational loops, with a reason. It covers every instance of
that module in the synth and FPGA Flows and names no signal. See
[ADR 0109](adr/0109-waive-latches-and-loops-per-module.md).
It is not part of a Simulation Coverage [Waiver
Set](../src/booley/flows/sim/GLOSSARY.md), which waives Coverage Points.
_Avoid_: expected count, allowance, structural waiver

### Simulation evidence

**Test**:
A named stimulus scenario that a sim **Target**'s testbench implements and that `tests.toml` registers for that Target. Booley tells the testbench which Test to run; for a **Cocotb Target**, a Test is one cocotb test function.
_Avoid_: test case, testcase, bench test, sequence

**Test Variant**:
A named, fixed set of run-time arguments and environment for one **Test**,
declared in `tests.toml` and written `test+variant`. A Test with Variants has
exactly one default Variant, which is what the bare Test name means.
_Avoid_: test config, preset, profile, flavor, plusarg override, build variant

**Test Run**:
One **Test Variant** simulated with one seed, written `test+variant@seed`. With
no seed named it uses the **Default Seed**, a Booley-wide constant a Target may
override.
_Avoid_: run (bare), iteration, seed run, QA Run; random seed (for the Default Seed)

**Simulation Record**:
The durable, resumable record of the exact simulation workload one Simulation
Flow invocation runs on one **Target**, with the strict aggregate outcome of all
selected work. It may contain a [**Coverage
Record**](../src/booley/flows/sim/GLOSSARY.md) ([ADR
0090](adr/0090-rename-simulation-and-coverage-campaigns-to-records.md)).
_Avoid_: Simulation Campaign, campaign, regression run, test batch

**Simulator Bundle**:
An authenticated simulator executable and its supporting build outputs, built
for a declared build variant of one **Simulation Record**. Its scope is shared
by compatible work items in that Simulation Record; it is not a cross-record
cache.
_Avoid_: binary cache, global build cache, simulator image

**Run View**:
One simulation attempt's view of the **Project Root**: a directory under the
**Booley Directory** that links the Project's top-level entries and is private
to the attempt ([ADR
0101](adr/0101-run-each-simulation-attempt-in-its-own-run-view.md)). A
relative literal `run_cwd` without `..` names the working directory inside it.
_Avoid_: attempt directory, own run directory, owned run directory, attempt run
directory, run directory (bare, for the whole view), overlay, mirror, shadow
tree

**Trace Artifact**:
Fresh waveform evidence produced by a traced simulation and proven queryable by
[B-Wave](../crates/bwave/GLOSSARY.md). It is an FST store; VCD is an input or
intermediate, not successful trace evidence.
_Avoid_: sim output, log, no-sim

**Simulation Sentinel**:
A configured output string that Booley scans to determine the verdict of an
HDL-testbench simulation. Fail sentinels take priority over pass sentinels; when
none is found after a clean run, the result is inconclusive.
_Avoid_: regex, marker, exit-code-only verdict

### Presentation

**Booley UI**:
The web user interface the Sandbox serves to your browser, built on open-source
[T3 Code](https://github.com/pingdotgg/t3code). It hosts Developer Agent
threads, their terminals, their worktrees, and the **Booley Dashboard** panel.
_Avoid_: T3 Code (in user docs, except when crediting the project), T3, web
app, frontend

**Booley Dashboard**:
The web page, one per worktree and served from inside the Sandbox, of that
worktree's Booley Flow and Specialist Jobs, from which a human can also Run them
as Standalone Jobs. It shows no sessions, Goals, or health signals.
_Avoid_: control room, console, monitor

## Execution and evidence

**Criterion**:
A named boolean condition bound to the evidence and subject it evaluates.
_Avoid_: check, gate, acceptance test

### Metric-Driven Development and reviews

How a commit is accepted: [ADR
0092](adr/0092-measure-commits-against-target-metrics.md) measures commits
against metrics their Targets declare, and [ADR
0091](adr/0091-review-commits-outside-measurement.md) reviews commits outside
that measurement. `booley measure` checks `metrics.toml` and measures and stores
runs; `booley review` stores Review Runs behind the `reviewed-commits` Feature
Flag until a minor release deletes the flag.

**Metric-Driven Development**:
Accepting work by measuring a commit against the **Target Metrics** its Project declares, in place of approving a list of criteria for each task. Adoption is optional: a Project that declares no metrics is unaffected.
_Avoid_: Sign-off, sign-off flow, acceptance mode

**Target Metrics**:
The metrics a Target declares for its Booley Flows in `metrics.toml`. Each is **enforced** (it has an absolute bound that must be met) or **tracked** (reported; its value never blocks).
_Avoid_: Criteria, Goals, thresholds, KPIs

**Measured Commit**:
A commit whose tree's latest full **Measurement Run**, one stored `booley
measure` run over every Target that declares metrics, met every enforced Target
Metric with no error. Locally it is advisory; a run in CI is the trusted one.
Its **Measurement Report** gives each metric's value, bound and verdict.
_Avoid_: signed-off commit, passing commit, green commit; Sign-off run, Sign-off Report (for its run and report)

**Base**:
The commit a measured or reviewed commit is compared with: by default its merge-base with the default branch. A stored Measurement Run of the Base is optional; it adds deltas to the Measurement Report and never decides a verdict.
A Base the caller names (`--base`, or the MCP `base` argument) is a requested
Base.
_Avoid_: baseline (a Booley Flow's `--baseline` compares one Target with another revision), reference commit

**Declared Review**:
A Reviewer focus that a Target declares in `reviews.toml` for one source role (RTL or testbench), optionally narrowed to matching files, with the spec it reviews against and the severity at which findings must be resolved.
_Avoid_: review kind, review type, Review Goal

**Reviewed Commit**:
A commit whose latest **Review Run** against the default **Base**, discovery or
verify, ran at least one review, left no finding open at or above the Declared
Reviews' threshold and had no failed review; a run that reviewed nothing never
makes one, and an earlier run never decides. A **Review Run** is one stored
run of its Declared Reviews:
the discovery pass over changes since the **Base**, or the verify pass
re-checking open findings. It is not reproducible, never gates CI, and is
independent of being a **Measured Commit**.
It is local to one clone and one commit sha: another clone does not inherit its
Review Runs, and the commit rewritten under a new sha has none.
_Avoid_: approved commit, signed-off commit, clean review; review session, review receipt (for a Review Run)

## Retired and ambiguous terminology

You will not need these unless you are reading older work records, code, or docs; they are terms that were renamed or removed. Skim now, refer back when you hit one.

- **Harness** → **none**: Retired name for Ticket lifecycle orchestration. Name
  the evidence machinery or Sandbox capability concerned. The `booley.harness`
  package still contains active CLI, Doctor, and setup code.
- **Result Cache** and **`booley ci`** → **Measurement Run**: the Result Cache
  was never finished, and [ADR
  0092](adr/0092-measure-commits-against-target-metrics.md) measures commits
  instead.
- **Interactive Mode** → **none**: Booley has one way of working; say
  "Developer Agent session" or "Sandbox" where a noun is needed.
- **TB Coder** → **none**: the Developer Agent writes testbenches itself.
- **Goal Mode**, **Goal**, **Goalset**, **Review Package** → **none**: a human
  steers the Developer Agent, and [ADR
  0092](adr/0092-measure-commits-against-target-metrics.md) measures commits
  against Target Metrics.

- **"tool"**: Overloaded across Booley, agent clients, MCP, and EDA. Never use the bare word in Booley prose or identifiers: say **Booley Flow** for deterministic orchestration, **EDA tool** for the external program a Flow drives, and **MCP tool** only for the protocol-level invocation mechanism.
- **"agent"**: Name the **Developer Agent** in full at its first mention in a document or section, and in every sentence that discusses it alongside a **Specialist**. After that first mention, "the agent" is an allowed short form within the same section when no Specialist is a possible referent. Never use "agent" for a Specialist.
- **"engine" / "core"**: Legacy names for retired orchestration infrastructure. No replacement umbrella term; name the capability or source module.
- **"parameter override"** / **`-d`** / **`--define`**: Retired. There is no per-call build-time injection into a **Target**; declare the value in the Target, or use a different Target.
- **"target"**: Overloaded: a FuseSoC `.core` build **Target** vs. an EDA "target device/part" (the FPGA/ASIC the design maps to). The part is one field *inside* a Target, not a synonym for it. Always mean the FuseSoC build **Target** unqualified; say "target device" or "part" for the silicon.
