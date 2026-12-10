# PicoRV32 Simulation Record QA fixture

This runbook gives the QA agent running the picorv32 mission the exact steps
for its `sim-record` area ([MISSION.md](../../MISSION.md)): exact
test selection, checkpoint authority, interruption and resume, and measurement
scope on a small Icarus Target. Coverage Simulation
Record recovery lives in the [coverage
fixture](../../../../shared/coverage/simulation-record/RUNBOOK.md).
Automated regressions and `validate_campaign.py` protect the public contracts;
they do not replace running these steps against the build under test.

## Setup

Use this fixture only inside a run-owned copy of the PicoRV32 Project, and do
not edit the pinned upstream source.

1. Copy `campaign.core` and `campaign_tb.sv`, unchanged, into a run-owned
   `qa_campaign/` folder at the Project Root. Fileset paths resolve from the
   `.core` file.
2. Merge the `sim_campaign` table from `tests.toml` into the Project's active
   test catalog. Its suite is `quick`, `slow`, `tail`, in that order.
3. Add the copied files and the catalog entry to `resources.md` before running
   anything.

`slow` spins simulation time so the interruption case has a real wall-clock
window; if it finishes in under about 15 s on your host, lengthen it as the
header comment in `campaign_tb.sv` says.

Every command below uses `--report-dir <run-owned-root>`. Save the exact argv,
stdout and stderr, exit status, directory listings, and copies of every
referenced JSON document under `evidence/sim-record/`. A Target's files are
under `<root>/sim/<N>/targets/sim_campaign/`: `simulation.json`, whose
`checkpoint` holds the frozen workload and each work item's state and result,
and the attempt directories under `record/work-items/<item>/attempts/`.

`validate_campaign.py` is a read-only structural cross-check with one
subcommand per check; run `python3 validate_campaign.py <check> --help` for
its arguments. Your own reading of the evidence against the steps below
decides a finding.

| Check | What it validates |
|---|---|
| `selection` | Exact ordered selection in the checkpoint |
| `record` | `simulation.json` and its checkpoint name one Simulation Record; a complete record has every result |
| `resume` | The frozen workload and completed results are unchanged across a resume |
| `rejection` | A refused request left no new attempt and started no simulator |

## Exact selection and tests-file normalization

1. Run `booley flow sim --target sim_campaign --test tail --test quick`. The
   checkpoint selection, work-item order, terminal results and the Test Run
   rows in `simulation.json`'s top-level `test_runs` must stay `tail, quick`,
   not catalog order.
2. Run a new Simulation Record with `--tests-file reverse-tests.txt`.
   Comments and blank lines must drop out, leaving the same selection.
3. Snapshot the report root and process table, then invoke
   `--test quick --test quick`. It must exit 2 with no new `simulation.json`,
   no new Icarus process and no simulator log. Evidence from a parser-only
   unit test does not count.

## Checkpoint authority

For a successful Simulation Record, save `simulation.json` before the first
work item completes and again after completion. Inspect the exact Target
identity, required suite (`required_suite`), workload fingerprint and ordered
work items in its `checkpoint`. Run `validate_campaign.py selection` with the
expected ordered tests on both copies: they must print the same
`manifest_sha256` and `frozen_sha256`. Run `validate_campaign.py record` on
the final copy.

## Interruption and resume

1. Start the full suite in catalog order. After `quick`'s checkpoint work
   item is `complete` and the `slow` attempt directory exists, terminate the
   owning Booley process and its process tree: TERM, a bounded wait, then
   KILL. Log the termination timeline and prove no simulator survives.
2. Save `simulation.json` and the attempt-directory listing, then resume with
   `booley flow sim --resume-from <...>/targets/sim_campaign/simulation.json`
   only. The `quick` result and its attempt count must not change; `slow` is
   retried and `tail` runs afterward. Run `validate_campaign.py resume
   --before <saved simulation.json> --after <final simulation.json>
   --completed-test quick` with `--completed-attempts-before`,
   `--completed-attempts-after`, `--interrupted-attempts-before` and
   `--interrupted-attempts-after` counted from the saved and final
   attempt-directory listings of `quick` and `slow`.
3. Keep a copy of an interrupted Simulation Record for mismatch checks.
   Change one byte of the copied `campaign_tb.sv` and attempt the exact resume:
   it must exit 2 with a named source mismatch and no new attempt. Restore the
   byte exactly.
4. Append one test to the copied catalog's `sim_campaign` suite and repeat the
   rejection. Restore the catalog exactly and finish the resume successfully.
   Compare the files against a saved copy after every restoration.

## Measurement scope

1. Commit the fixture registration and a `[sim_campaign.sim]` table in the
   Booley Directory's repository, and create a clean linked worktree.
2. A passing `booley flow sim --test quick` makes nothing Measured.
3. `booley measure` runs the whole registered suite (`quick`, `slow`, `tail`)
   in a clean checkout and stores one Measurement Run.
4. A temporarily added failing registered test, committed, makes `tests_failed`
   unmet (exit 1). Restore the catalog and fixture before cleanup.

## Cleanup

Before the first mutation, add to `resources.md` the run-owned fixture copy,
core and catalog entries, report roots, measuring worktree, process groups, and
every
source or catalog file a negative step changes. When a negative step leaves
something broken, record the finding, restore only owned bytes, and still run
the valid control; it does not depend on the negative step passing.

Keep the evidence and reap owned processes. Then remove the measuring
worktree and only the run-owned core and catalog entries and report roots.
Confirm the pinned upstream checkout is byte-for-byte
unchanged, the Project catalog no longer lists `sim_campaign`, and every
`resources.md` row for this fixture is marked released.
