---
status: accepted
---

# Make the Simulation Campaign the resume authority

This ADR's campaign terminology is superseded by
[ADR 0090](0090-rename-simulation-and-coverage-campaigns-to-records.md): read
Simulation Campaign as Simulation Record. Its other decisions stand.

`SimulateFlow` remains the CLI and immediate-presentation adapter and publishes
each Campaign Outcome's `simulation.json` projection.
A deep `SimulationCampaign` module owns the immutable workload plan, Simulator
Bundle, scheduling, per-work-item persistence, aggregation, and explicit resume.
An immutable `manifest.json` and immutable terminal work-item results are the
authority; replaceable summaries and `simulation.json` are projections. This
supersedes ADR 0058's placement of campaign policy in `SimulateFlow` while
retaining its normalized simulator-adapter seam and evidence contract.

## Considered Options

- Extending `SimulateFlow` was rejected because storage, recovery, build reuse,
  and capacity accounting would widen the CLI adapter and expose those policies
  to every caller.
- Making `simulation.json` authoritative was rejected because it is a
  replaceable compatibility projection.
- Inferring the latest resumable run was rejected because an implicit choice can
  combine evidence with the wrong Target or workload.

## Consequences

Resume names one exact Simulation Campaign Manifest. Workload changes fail
closed, while execution policy may change. To check the workload, resume plans
the record's frozen command (its Target, Test Runs and trace setting) as a new
run, and continues the record only when that plan's workload matches the
recorded one, comparing only the resumed Target's Tests. The continued record
keeps its id, creation time and origin. The workload includes the checkout's
location and the simulator found on the search path, so a moved checkout or
another simulator refuses. A record with Cycle Count baseline prerequisites
never resumes. Ordinary HDL tests are independently resumable; Cocotb and
coverage initially publish coarser work-item results that match their real
execution granularity.

Simulation Record persistence and child protocol writes use atomic
temp-and-rename replacement (`Durability.NONE`) and standard directory creation
so process death cannot expose torn files. Per-attempt power-loss `fsync`
durability is omitted because it adds I/O without protecting against a Developer
Agent inside the Sandbox. Record evidence precedes terminal results, and
terminal results precede the `simulation.json` projection.

Simulator Bundle verification runs in place on recovery or initial verification
with full SHA-256 hashing, and again before launch and after process-tree exit.
Stored `bundle_verification` evidence retains its four-field schema and
semantics. Within one process, read-only bundle artifacts avoid redundant
per-attempt re-hashing by matching a per-bundle stat stamp (device, inode, size,
mode, `mtime_ns`, `ctime_ns`), while small writable JSON metadata files
(`bundle.json`, `build-execution.json`) are always hashed unconditionally. This
targets unintended mutation by a running simulator or tool rather than an
adversary inside the Sandbox (note: Windows `st_ctime_ns` tracks file creation
time rather than POSIX inode change time).

On read, a scan decodes each work item's final attempt and result and binds them
by attempt ID and ordinal without re-reading the build or bundle chain or
re-hashing evidence files. Readers do not re-authenticate earlier attempts'
Pre-Sim evidence, re-hash a nested Coverage Record, or refuse a record file for
extra hard links or for changing during the read, because the Developer Agent
can rewrite a record and its digests inside the Sandbox. Retention owns the
files a completed attempt's result names and its Booley-written build trees.
