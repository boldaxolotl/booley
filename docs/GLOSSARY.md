# Booley glossary

The canonical vocabulary for concepts shared across Booley, for contributors and
agents writing its code, prompts, and docs. Use each term exactly as defined and
treat its _Avoid_ words as rejected synonyms. Entries say what a term means, not
how it is built. The [context map](../GLOSSARY-MAP.md) points to context-owned
vocabularies, such as B-Wave. Booley's concepts collide with overloaded industry
words, hence one term per concept.

Booley is an **agentic development environment (ADE)** for RTL design and
verification: an engineer directs Developer Agents, one session or several, each
in an isolated **Sandbox** with Booley Flows and Specialists.
_Avoid_ (for the product itself): IDE, agentic RTL IDE, framework, system, library, platform, toolkit, package, harness

## Using Booley

### Lifecycle

**Host Bootstrap** prepares the host, **Project Initialization** reconciles a
**Project**'s files, and **Project Setup** adapts it to its design.

**Host Bootstrap**:
Idempotent, Project-independent preparation of the host and the user's Booley
integrations for the installed version.
_Avoid_: Project bootstrap, machine setup, installation

**Project Initialization**:
Idempotent reconciliation of a codebase's Project files, making it a **Project**
without interpreting its design ([ADR
0085](adr/0085-run-project-initialization-anywhere.md)).
_Avoid_: Project bootstrap, Project enrollment, Project Setup

**Project Setup**:
Design-aware adaptation and validation of an initialized **Project**.
_Avoid_: Project Initialization, onboarding, porting

### Execution

How and where Booley work runs.

**Developer Agent**:
The agent of an agent session in a **Sandbox**, steered by a human; it authors
code and chooses which **Booley Flows** and **Specialists** to use.
_Avoid_: coding agent, host agent, main agent, outer agent

**Agent CLI**:
The coding-agent program an agent runs on: Claude Code or Codex.
_Avoid_: agent app, provider (in user-facing text)

**Visitor mode**:
The billing policy under which an **Agent CLI** in a hand-written **Sandbox**
uses the person's own credential, else the spec's gateway.
_Avoid_: auto

**Sandbox**:
The isolated environment, one per opened project folder, where all Booley work
executes. Its **Sandbox Policy** is the shared isolation rule set for mounts,
credentials, limits, capabilities, and egress.
_Avoid_: Session Runtime, Session Container, Docker Session, MCP sandbox; per-Flow network policy (for Sandbox Policy)

**Sandbox Image**:
The reusable immutable filesystem and program artifact from which **Sandboxes**
are created.
_Avoid_: Runtime Image, Session Image, sandbox tag, container, Dockerfile

**Sandbox Issuance**:
The host-owned act of sealing and vouching for one exact Sandbox specification.
It is distinct from **EDA Provisioning**.
_Avoid_: Session Runtime Issuance, EDA runtime spec, provisioning issuance

**Protected Input**:
A file that decides how evidence is produced: Booley configuration
(`booley.toml`, `tests.toml`, `metrics.toml`, `reviews.toml`) and coverage
waivers.
_Avoid_: frozen file, locked config, Scope

**Session**:
One agent client thread working in one checkout.
_Avoid_: connection, tab, MCP session, Sandbox session

**Sandbox Attachment**:
How a human-facing app or a script uses a Sandbox: **Booley UI** or `booley
session` terminal attachment.
_Avoid_: Runtime Attachment, remote, tunnel, app bridge

**Doctor**:
The diagnostic command for Booley's build and execution machinery in a
**Project**'s environment ([reference](user/DOCTOR.md)). A correctly reported
design failure is healthy machinery.
_Avoid_: design verification, Ticket Preflight, acceptance gate

**Unproxied Sandbox**:
A **Sandbox** explicitly declared to run without Booley's egress proxy ([ADR
0077](adr/0077-declare-unproxied-sandboxes-explicitly.md)).
_Avoid_: no proxy, open egress, direct egress

**EDA Provisioning**:
The policy for where one EDA kind's installation files originate, never where
its processes execute: an **Image-Provisioned Sandbox EDA Tool** (the default)
is in the Sandbox Image; a **Host-Provisioned Sandbox EDA Tool** has files from
the host.
_Avoid_: execution location, EDA backend; host execution, host EDA flow, trusted tool, bare tool (for a provisioned tool)

**Job**:
A run of a Booley Flow or Specialist, tracked by a Job record and its `run_id`
from submission to a terminal result.
_Avoid_: task, process, async call

**Standalone Job**:
A Job with no owning session, started by a human from a Sandbox shell or the
Booley Dashboard.
_Avoid_: human run, dashboard job, manual job

**Job admission**:
How a Job starts once its memory reservation fits the Memory Budget, the
Sandbox's memory limit less a reserve for the agents ([ADR
0087](adr/0087-admit-jobs-against-a-measured-memory-budget.md)).
_Avoid_: Job class, Job type, Job kind, queue

### Configuration

The design-description primitives Booley references but does not own.

**Project**:
A codebase on which Project Initialization has run, with a **Booley Directory**.
_Avoid_: repo, workspace

**Booley Directory**:
Where Booley keeps everything for a **Project**, by default `.booley/`. **Common
Booley State**, shared by all checkouts, lives in the **Main Booley Directory**;
**Checkout Booley State** is one checkout's **Booley Config** and **Build Booley
State**. A linked worktree's **Worktree Booley Directory** holds only Checkout
Booley State.
_Avoid_: Project directory, Project dir, Project data, state dir; global state, worktree state (for Common or Checkout Booley State)

**Booley Config**:
The versioned part of a checkout's **Booley Directory**, committed with the RTL.
_Avoid_: settings, Project config (for the whole Booley Directory)

**Build Booley State**:
The generated part of a checkout's **Booley Directory**, tied to that checkout's
sources.
_Avoid_: build dir, build output (for all of it), source-tied state

**Project Root**:
The top directory of a **Project**'s codebase checkout.
_Avoid_: Project directory, Project checkout, repo root

**Main Booley Directory**:
The **Booley Directory** of the main checkout.
_Avoid_: control Project, control Project directory, session Project

**Snapshot**:
A linked worktree's **Booley Directory** when Git does not track it: a copy of
its configuration.
_Avoid_: clean snapshot, project copy

**Feature Flag**:
A maintainer-only, per-**Project** switch that hides an unfinished major feature
or breaking change until a minor release deletes it.
_Avoid_: feature toggle, experiment

**Project Inventory**:
The host-owned catalog of canonical Project paths and their **Project Grants**.
_Avoid_: Project registry, workspace list, filesystem scan

**License Profile**:
A host-owned record of one approved commercial-license topology. A Sandbox
reaches it through a **FlexNet License Relay**, a fixed-destination raw-TCP
gateway, by its **FlexNet SERVER Host Identifier**.
_Avoid_: project license config, license server setting; license proxy, server hostname (for the relay)

**Project Grant**:
Host-owned authorization for one exact canonical Project path and EDA kind to
use an **EDA Installation Registration** (the host's record of an approved
installation), a **License Profile**, or both.
_Avoid_: workspace allowlist, project enrollment, inherited repository access; tool enrollment, mount registration (for a registration)

**Target**:
A named FuseSoC `.core` build target, the single source of truth for one
design-description: filesets, typed parameters, defines, and top module.
`tests.toml` Tests bind to it, and a Booley Flow selects it by name
([naming](user/TARGETS.md#target-authoring),
[selection](user/FLOW_REFERENCE.md#choosing-targets)).
_Avoid_: Design Configuration, build config, profile, named config

**Cocotb Target**:
A sim **Target** whose testbench is a cocotb Python module rather than HDL. Its
**Tests** are cocotb test functions, and its verdicts come from cocotb's
`results.xml`, not a **Simulation Sentinel**.
_Avoid_: python testbench config, cocotb core, cocotb suite

**Pre-Sim Commands**:
Project-declared shell commands run in the **Sandbox** before each simulator
process, for per-test build steps FuseSoC cannot express.
_Avoid_: Pre-Run Commands, pre-test hook, prebuild adapter, test fixture script

### Flows, EDA tools, and MCP tools

**Booley Flow**:
Deterministic end-to-end orchestration (`lint`, `sim`, `synth`, `fpga`,
`mutation`) that turns a request on a **Target** into evidence inside the
**Sandbox**.
_Avoid_: B-Tool, mechanical tool, utility, command

**EDA tool**:
A concrete external program driven by a Flow, such as Verilator, Yosys, or
Vivado. The Booley Flow, not the EDA tool, owns orchestration and evidence.
_Avoid_: bare tool, Booley Flow, backend

**MCP tool**:
The protocol-level mechanism that invokes a Flow or Specialist; say **Booley
Flow** or **Specialist** unless the protocol boundary is the subject.
_Avoid_: bare tool, Booley Flow (when referring specifically to the protocol endpoint)

**Elaboration Check**:
A Simulation Flow mode that compiles, elaborates, and links a Target without
running tests; it yields no `sim` evidence.
_Avoid_: syntax check, compile-only, Elaboration Flow, simulation substitute

**Specialist**:
An optional capability the **Developer Agent** invokes for one task, with fresh
context ([list](user/FLOW_REFERENCE.md#specialists); see [Coverage
Analyst](../src/booley/flows/sim/GLOSSARY.md)). Under **Specialist Source
Isolation**, one that judges one side of the RTL/testbench divide cannot see the
other side's sources.
_Avoid_: agentic MCP tool, agent, worker; optional blindness, reviewer independence (for Specialist Source Isolation)

**Custom Flow**:
A project-authored Booley Flow, added alongside the built-ins; it does not
replace the EDA tool an existing Flow drives.
_Avoid_: Custom Tool, plugin, user tool, project tool

**Mutation Flow**:
The Booley Flow that measures how well a Target's tests catch injected RTL bugs
(**Mutants**), deterministically ([ADR
0088](adr/0088-generate-mutants-deterministically-in-a-mutation-flow.md)).
_Avoid_: mutation agent, LLM mutation, fault injection

**Mutant**:
One seeded source change with a stable ID, made by a **Mutation Operator** (a
fixed rule of Booley's table) and judged detected or not by the Target's tests.
_Avoid_: mutation (for one change), variant, fault; mutator, mutation rule (for an operator)

**Synth Waiver**:
A merge-approved, reasoned entry that lets one module definition contain latches
or combinational loops ([ADR
0109](adr/0109-waive-latches-and-loops-per-module.md)). It is not part of a
Simulation Coverage [Waiver Set](../src/booley/flows/sim/GLOSSARY.md).
_Avoid_: expected count, allowance, structural waiver

**PDK**:
The process design kit a Project's `synth` Flow maps Targets onto: a
standard-cell library with its timing and physical views, selected by id
([ADR 0114](adr/0114-select-one-pdk-per-project-for-synthesis.md)).
_Avoid_: technology, cell library (for the selected kit)

**Gate Equivalent**:
The area of the selected **PDK**'s reference NAND2 cell; synthesis area in kGE
is meaningful only together with its PDK id.
_Avoid_: NAND2 equivalent

### Simulation evidence

**Test**:
A named stimulus scenario that a sim **Target**'s testbench implements and
`tests.toml` registers for it.
_Avoid_: test case, testcase, bench test, sequence

**Test Variant**:
A named, fixed set of run-time arguments and environment for one **Test**,
written `test+variant`. A Test with Variants has exactly one default, which the
bare Test name means.
_Avoid_: test config, preset, profile, flavor, plusarg override, build variant

**Test Run**:
One **Test Variant** simulated with one seed, written `test+variant@seed`; with
no seed named it uses the **Default Seed**, a Booley-wide constant a Target may
override.
_Avoid_: run (bare), iteration, seed run, QA Run; random seed (for the Default Seed)

**Simulation Record**:
The durable, resumable record of one Simulation Flow invocation's workload and
outcome on one **Target**. It may contain a [**Coverage
Record**](../src/booley/flows/sim/GLOSSARY.md) ([ADR
0090](adr/0090-rename-simulation-and-coverage-campaigns-to-records.md)).
_Avoid_: Simulation Campaign, campaign, regression run, test batch

**Simulator Bundle**:
An authenticated simulator executable and its supporting outputs, shared by
compatible work items of one **Simulation Record**. Every attempt
launches it in place from the read-only build the Record pinned, with its
hashes recorded at build.
_Avoid_: binary cache, global build cache, simulator image

**Run View**:
One simulation attempt's private view of the **Project Root** under the **Booley
Directory** ([ADR
0101](adr/0101-run-each-simulation-attempt-in-its-own-run-view.md)).
_Avoid_: attempt directory, own run directory, owned run directory, attempt run
directory, run directory (bare, for the whole view), overlay, mirror, shadow
tree

**Trace Artifact**:
Fresh waveform evidence from a traced simulation, an FST store proven queryable
by [B-Wave](../crates/bwave/GLOSSARY.md).
_Avoid_: sim output, log, no-sim

**Simulation Sentinel**:
A configured output string that decides an HDL-testbench simulation's verdict;
fail sentinels outrank pass sentinels, and neither after a clean run is
inconclusive.
_Avoid_: regex, marker, exit-code-only verdict

### Presentation

**Booley UI**:
The web user interface the Sandbox serves, built on open-source [T3
Code](https://github.com/pingdotgg/t3code).
_Avoid_: T3 Code (in user docs, except when crediting the project), T3, web
app, frontend

**Booley Dashboard**:
The per-worktree web page of Booley Flow and Specialist Jobs, from which a human
can also run them.
_Avoid_: control room, console, monitor

## Execution and evidence

**Criterion**:
A named boolean condition bound to the evidence and subject it evaluates.
_Avoid_: check, gate, acceptance test

### Metric-Driven Development and reviews

[ADR 0092](adr/0092-measure-commits-against-target-metrics.md) measures commits
against Target Metrics, and [ADR
0091](adr/0091-review-commits-outside-measurement.md) reviews them outside that
measurement (`booley review`, behind the `reviewed-commits` Feature Flag).

**Metric-Driven Development**:
Accepting work by measuring a commit against its Project's **Target Metrics**
instead of a per-task list of criteria. Adoption is optional.
_Avoid_: Sign-off, sign-off flow, acceptance mode

**Target Metrics**:
The metrics a Target declares in `metrics.toml`, each **enforced** (a bound that
must be met) or **tracked** (reported, never blocking).
_Avoid_: Criteria, Goals, thresholds, KPIs

**Measured Commit**:
A commit whose latest full **Measurement Run** (one stored `booley measure` over
every Target with metrics) met every enforced Target Metric with no error. Its
**Measurement Report** gives each value, bound and verdict. Only a CI run is
trusted.
_Avoid_: signed-off commit, passing commit, green commit; Sign-off run, Sign-off Report (for its run and report)

**Base**:
The commit a measured or reviewed commit is compared with, by default its
merge-base with the default branch. A Base the caller names (`--base`, or the
MCP `base` argument) is a requested Base.
_Avoid_: baseline (a Booley Flow's `--baseline` compares one Target with another revision), reference commit

**Declared Review**:
A Reviewer focus a Target declares in `reviews.toml` for one source role (RTL or
testbench), with the severity at which findings must be resolved.
_Avoid_: review kind, review type, Review Goal

**Reviewed Commit**:
A commit whose latest **Review Run** (one stored run of its Declared Reviews,
discovery or verify) against the default **Base** left no finding open at or
above their threshold and had no failed review; a run that reviewed nothing
never makes one, nor does a run in which a changed file lost a Declared Review
it had at the **Base** (dropped, or kept at a laxer `resolve`), nor a verify
run that did not re-check a covered file changed since discovery, or does not
record those changes
([ADR 0091](adr/0091-review-commits-outside-measurement.md)).
It is independent of being a **Measured Commit**.
_Avoid_: approved commit, signed-off commit, clean review; review session, review receipt (for a Review Run)

## Retired and ambiguous terminology

Renamed or removed terms, met in older records, code, or docs.

- **Harness** → **none**: retired name for Ticket lifecycle orchestration; name
  the evidence machinery or Sandbox capability. The `booley.harness` package
  still holds CLI, Doctor, and setup code.
- **Result Cache** and **`booley ci`** → **Measurement Run** ([ADR
  0092](adr/0092-measure-commits-against-target-metrics.md)).
- **Interactive Mode** → **none**: say "Developer Agent session" or "Sandbox".
- **TB Coder** → **none**: the Developer Agent writes testbenches itself.
- **Goal Mode**, **Goal**, **Goalset**, **Review Package** → **none**: a human
  steers the Developer Agent.
- **"tool"**: never bare: say **Booley Flow**, **EDA tool** (the external
  program), or **MCP tool** (the protocol mechanism).
- **"agent"**: name the **Developer Agent** in full at first mention and beside
  a **Specialist**; never use "agent" for a Specialist.
- **"engine" / "core"**: legacy orchestration names; name the capability or
  source module.
- **"parameter override"** / **`-d`** / **`--define`**: retired; declare the
  value in the **Target**, or use another Target.
- **"target"**: unqualified, the FuseSoC build **Target**; say "target device"
  or "part" for the silicon.
