# Run each simulation attempt in its own Run View

Status: accepted (2026-12-05). Decided in
[#6401](https://github.com/boldaxolotl/booley/issues/6401).

## Context

With the Project Root as the default working directory, attempts share it, so
a Target's Test Runs run one at a time. The `{attempt}` placeholder gives each
attempt a directory, but it holds only the Target's `copyto` files, so a
testbench that reads Project files by relative path cannot use it.

## Decision

- **Each simulation attempt runs in its own Run View**: a directory under the
  Booley Directory that links each top-level Project entry, except the Booley
  Directory and top-level files Git does not track or ignores. It holds real
  directories only for the working directory and where Booley writes:
  `copyto` destinations, declared trace files, and the simulator's dump. A
  file the testbench creates at the top level or in a real directory stays
  private to the attempt. Attempts of a Target therefore run in parallel
  while their reservations fit the Memory Budget.
- **A relative literal `run_cwd` names the working directory inside the Run
  View.** An absolute `run_cwd`, or one with `..` or placeholders, keeps its
  meaning.
- **Pre-Sim Commands run from the Project Root** with `BOOLEY_RUN_CWD` naming
  the attempt's working directory. Firings of one Target take turns; a
  Project may opt in to turns per Test when its firings share nothing.
- **Booley adds no cache for Pre-Sim Command output.** A Project that reuses
  it across attempts builds under the Booley Directory and copies what the
  Test reads into `BOOLEY_RUN_CWD`.
- **Each finished attempt's Run View is removed once the attempt exits**,
  after its logs, reports, and Trace Artifacts are captured into the
  invocation directory.
- **A write through a link reaches the Project.** Booley performs no Project
  Root write-watching or Doctor stale-output scan, and there is no declaration
  of private directories.
- **Where symlinks cannot be created in the Booley Directory**, as on some
  bind-mounted Windows checkouts, a single symlink probe detects it and the
  run falls back to the shared run directory with a warning, running attempts
  one at a time. The Simulation Record freezes the choice, so a resume keeps
  it.

## Consequences

- Measured on 24 cores with warm builds, a Target gains about 1.3–1.4× with
  Tests of 1–120 s and 1.08× with 0.2 s Tests. The longest Test bounds the
  gain; fixed costs per record and per attempt dominate short Tests. The
  spike built a directory of 25 links in under 1 ms.
- A Pre-Sim Command that builds into `BOOLEY_RUN_CWD` rebuilds per attempt,
  and turns cost a few seconds on a cold cache.
- A testbench must not rely on top-level files that something else creates
  during the run.
- A run that falls back to the shared run directory still stages `copyto`
  files there, so deleting the staged-input ledger and literal-directory
  staging ([#6411](https://github.com/boldaxolotl/booley/issues/6411)) must
  keep or replace that staging for it.

## Rejected alternatives

- **A deep copy of the Project tree per attempt**: its time and disk grow with
  the Project for every attempt, where links copy no content.
- **A Booley-owned cache directory for Pre-Sim Commands**: Booley cannot tell
  when a hook's output is stale; the Project that writes the hook can.
- **Building Run Views on a Linux-native filesystem inside the Sandbox** for
  Windows checkouts: host tools and relative paths would not resolve the same
  directory tree.
