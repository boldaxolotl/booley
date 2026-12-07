---
status: accepted
---

# Make the `simulation.json` checkpoint the resume authority

## Context

Each Target's `simulation.json` already carries the final projection for Booley
Dashboard and external readers. Maintaining a separate append-only
`record/manifest.json` authority for resume and Coverage Record ownership
duplicated state across directories and forced readers to authenticate against
legacy per-work-item files.

## Decision

The versioned `simulation.json` checkpoint (`booley.simulation-checkpoint/v1`)
is the sole authority for `--resume-from`, public `coverage.json` validation,
and Measurement coverage reading.

- `SimulateFlow` remains the CLI and immediate-presentation adapter and
  publishes each Target's final `simulation.json` projection.
- `SimulationRecord` owns the frozen workload plan, Simulator Bundle,
  scheduling, checkpoint persistence, aggregation, and explicit resume.
- Every Target publishes an initial `simulation.json` with `complete: false`
  and an embedded `booley.simulation-checkpoint/v1` payload before execution
  starts, updates it atomically on active-attempt ownership and terminal
  work-item results, and flips `complete` to `true` only when the final
  projection and any sibling `coverage.json` reference are published.
- `--resume-from` accepts one exact `targets/<Target>/simulation.json` path,
  acquires the origin invocation lock, finalizes interrupted lanes before
  cleanup or retry, verifies frozen workload identity by re-planning the
  recorded command, and skips work items with committed terminal results.
  Older `record/manifest.json` paths are refused with a migration message.
- Public `coverage.json` validation and Measurement coverage readers
  authenticate against the completed sibling `simulation.json` checkpoint
  rather than `record/manifest.json`.
- Checkpoint and execution publications use atomic temp-and-rename replacement
  without `fsync` so process death never exposes torn files; attempt ownership
  markers use direct writes without `fsync`.
- Simulator Bundle verification runs in place on recovery or reuse, before
  launch, and after process-tree exit, skipping redundant per-attempt SHA-256
  re-hashing of unchanged read-only artifacts within one process while always
  hashing writable bundle manifest and build-evidence JSON files.

## Rejected alternatives

- **Keeping `record/manifest.json` as the resume authority:** forces every
  resume and coverage reader to traverse legacy per-item store files alongside
  `simulation.json`.
- **Inferring the latest resumable run:** an implicit choice can combine
  evidence with the wrong Target or workload.
- **Per-checkpoint `fsync` durability:** adds I/O overhead without protecting
  against a Developer Agent inside the Sandbox.

## Consequences

- Resume refuses workload, revision, checkout-location, or simulator changes
  and refuses coverage or Cycle Count baseline records.
- Ordinary HDL tests resume independently; Cocotb batches and coverage runs
  checkpoint at their real execution granularity.
- Booley Dashboard and Measurement readers consume one authoritative
  `simulation.json` per Target with no dual-read of legacy manifests.
