---
status: accepted
---

# Make the `simulation.json` checkpoint the resume authority

## Context

Each Target's `simulation.json` carries the final projection for Booley
Dashboard and external readers. A separate `record/manifest.json` authority
duplicated state and made readers authenticate against per-work-item store
files.

## Decision

The versioned checkpoint in `simulation.json` is the sole authority for
`--resume-from`, public `coverage.json` validation, and Measurement coverage
reading.

- `SimulationRecord` owns the frozen plan, Simulator Bundle, scheduling,
  checkpoint, aggregation and resume. `SimulateFlow` is the CLI adapter and
  publishes each Target's final `simulation.json` projection.
- Each Target publishes an incomplete checkpoint before execution, updates it
  atomically on attempt ownership and terminal work-item results, and marks
  it complete only when the final projection and any `coverage.json`
  reference are published.
- `--resume-from` takes one `targets/<Target>/simulation.json`, takes the
  origin lock, finalizes interrupted lanes before cleanup or retry, re-plans
  the recorded command to verify the frozen workload, and skips committed
  work items. Older `record/manifest.json` paths are refused with a
  migration message.
- Publications use atomic replacement without `fsync`, so process death
  never exposes torn files; attempt ownership markers use direct writes
  without `fsync`.
- Ordinary, Cocotb and coverage attempts launch from the pinned, read-only
  build the Record recorded, hashed once at build; an adopting lane checks the
  recorded generation and its build identity key.
- A coverage run plans one work item per Test Run, all on one pinned
  instrumented build per Target, then one merge-and-publish item once every
  Test Run has a terminal result. Each Test Run result keeps its raw coverage
  data's digest or why it has none; failures are kept.
- The merge replays the kept Test Runs, in frozen plan order, through the
  collector and Coverage Record publication. `coverage.json` is the commit
  marker: a partial merge is never published, and an interrupted merge is
  redone from kept data.
- Resume launches every remaining work item on the build its variant pinned
  and never rebuilds; a variant the run never built builds once. It refuses
  (exit 2, with a fresh command) when the recorded generation is missing, its
  build identity key differs, or a launch artifact or runtime input no longer
  matches its recorded hash (checked once, before the first launch), when a
  ready build records no generation, or when a finished result ran on a
  different or unrecorded generation. Data from two builds is never merged.
- Single whole-Target coverage records are refused on `--resume-from` with a
  fresh-run command.

## Rejected alternatives

- **`record/manifest.json` as the authority:** every reader would traverse
  per-work-item store files.
- **Inferring the latest resumable run:** it can pick the wrong Target or
  workload.
- **Per-checkpoint `fsync`:** costs I/O without protecting against a
  Developer Agent inside the Sandbox.
- **Rebuilding on resume:** one record could hold results, or merge data,
  from two builds.

## Consequences

- Resume refuses workload, revision, checkout or simulator changes, Cycle Count
  baseline records, single whole-Target coverage records, and records written
  before generations were pinned.
- Ordinary HDL tests and coverage Test Runs checkpoint one per work item;
  Cocotb batches outside coverage checkpoint per batch.
- Dashboard and Measurement readers consume one `simulation.json` per Target.
