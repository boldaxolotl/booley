# Coverage Simulation Record recovery fixture

This runbook gives the QA agent running the coverage mission the exact steps
for four Simulation Record recovery cases in area 6, `cov-retention`
([MISSION.md](../../../missions/coverage/MISSION.md)): resuming an interrupted
per-Test-Run coverage run, resuming an interrupted merge, rejecting a corrupt
terminal Result with complete-record resume control, and refusing a changed
pinned build. Fixture setup, the `boundary.so` fault library and
`filesystem.py` live in the [shared coverage runbook](../RUNBOOK.md). The
validator here is an independent cross-check over saved evidence; only a real
run against the candidate tests the product.

## Paths

`<asset>` is `qa/shared/coverage/` in the Booley checkout under test. A
coverage run writes, under `<reports>/sim/<N>/targets/sim_toggle/`:

| Path | What it is |
|---|---|
| `simulation.json` | The Simulation Record's checkpoint; the `--resume-from` input |
| `record/build-variants/<digest>/attempts/<attempt>/` | Build documents and hashes of the pinned instrumented build |
| `record/work-items/<item>/attempts/<attempt>/coverage-test-run/` | One `coverage_test_run` attempt's `kept-run.json` and raw `.dat` file |
| `record/work-items/<item>/attempts/<attempt>/coverage-record/` | One `coverage_merge` attempt's merged nested Coverage Record |

A coverage Simulation Record for `N` selected Test Runs plans `N`
`coverage_test_run` work items followed by one trailing `coverage_merge` work
item in `simulation.json` (`checkpoint.work_items[]` for the frozen plan,
`checkpoint.work_item_states[]` for `state`, `attempt_count`, `active_attempt`
while running, and terminal `result`).

The validator functions are Python callables, not CLIs. Call them like this,
with the arguments listed in each case below:

```bash
PYTHONPATH=<asset>/simulation-record python3 -c \
  'import sys, validate_recovery as v; from pathlib import Path; v.validate_coverage_resume(*map(Path, sys.argv[1:]))' \
  <args...>
```

## Per-Test-Run interruption and resume

1. Use the shared fixture's `sim_toggle` Target with `--test half --test
   upper`. Interrupt `upper`'s result-commit rename before it replaces
   `simulation.json` (`--after-completed 2` lets `half` commit and `upper`'s
   `running` checkpoint land, leaving `half` complete and `upper` uncommitted
   on disk):

   ```bash
   python3 <asset>/faults/filesystem.py --owned <owned> --control <ctrl-1> \
     --library <owned>/boundary.so --operation rename --suffix /simulation.json \
     --gate interrupt --after-completed 2 -- \
     booley flow sim --target sim_toggle --test half --test upper --coverage \
     --report-dir <owned>
   ```

2. Confirm `simulation.json` holds `complete: false`, two `coverage_test_run`
   items (`half` complete with terminal `result`, `upper` running with an
   active attempt directory), and one pending `coverage_merge` item. Save a
   byte-exact copy of the interrupted `simulation.json` and record the attempt
   inventories for completed and unfinished items.
3. Run `booley flow sim --resume-from <...>/targets/sim_toggle/simulation.json
   --dry-run`. It must exit 0, launch no simulator builds, Test Runs, or
   `verilator_coverage` merges (only the read-only `verilator --version`
   collector probe runs when work remains), leave `simulation.json`
   byte-identical, and print `mismatches: 0` with `upper@1` listed as
   interrupted.
4. Confirm `booley flow sim --resume-from
   <...>/targets/sim_toggle/simulation.json --coverage` exits 2 without
   launching EDA (`simulation.json` restores the frozen coverage and waiver
   policy).
5. Resume in place with `booley flow sim --resume-from
   <...>/targets/sim_toggle/simulation.json --report-dir <owned>`. It must exit
   0, reuse the pinned instrumented build without rebuilding, skip
   `half`, finish `upper` and `coverage_merge`, and record the shared
   `bundle_id` across all three work-item results (with `producer_invocation_id`
   showing the original invocation on `half` and the resumed invocation on
   `upper`).
6. Write a resume evidence JSON with `dry_run_exit_code`,
   `dry_run_eda_launches` (builds, Test Runs, and merges; excludes the
   read-only `verilator --version` probe), `dry_run_sha256`, `dry_run_output`,
   `resume_exit_code`, `builds_on_resume`, `completed_attempts_before`,
   `completed_attempts_after`, `unfinished_attempts_before`, and
   `unfinished_attempts_after`. Call
   `validate_recovery.validate_coverage_resume(interrupted_simulation,
   resumed_simulation, resume_evidence)` with the interrupted `record/` attempt
   directories beside `interrupted_simulation`.
7. Verify the published nested Coverage Record matches `expected.json` case
   `union` (8/8):

   ```bash
   python3 <asset>/evaluator/measurements.py <nested>/coverage.json \
     --expected <asset>/expected.json --case union \
     --native run:001:half@1=<nested>/native/raw/001-half@1.dat \
     --native run:002:upper@1=<nested>/native/raw/002-upper@1.dat
   ```

## Merge-only resume

1. Start a fresh run of `sim_toggle --test half --test upper --coverage` and
   interrupt `coverage_merge` publication before the nested manifest links:

   ```bash
   python3 <asset>/faults/filesystem.py --owned <owned> --control <ctrl-2> \
     --library <owned>/boundary.so --operation link \
     --suffix /coverage-record/coverage.json --gate interrupt -- \
     booley flow sim --target sim_toggle --test half --test upper --coverage \
     --report-dir <owned>
   ```

2. Confirm `half` and `upper` are `complete` in `simulation.json` while
   `coverage_merge` is `running` with an active attempt directory. Save the
   interrupted `simulation.json` copy, run `--resume-from ... --dry-run` (rc 0,
   no simulator builds, Test Runs, or merges, `mismatches: 0`), then resume with
   `booley flow sim --resume-from <...>/targets/sim_toggle/simulation.json
   --report-dir <owned>`.
3. Confirm resume exits 0, completes the merge from kept Test Runs without
   rebuilding or rerunning `half` or `upper`, passes
   `validate_recovery.validate_coverage_resume(...)`, and passes
   `measurements.py --case union`.

## Corrupt terminal rejection and complete-record resume

1. Archive the byte-exact `simulation.json` of a finished per-Test-Run coverage
   run. In the live copy, change the grade of a work item's terminal result in
   `checkpoint.work_item_states[]` (`"pass"` → `"Pass"`). Save the valid and
   corrupt digests, the attempt inventory, and a timestamped process sample.
2. Resume with `booley flow sim --resume-from
   <...>/targets/sim_toggle/simulation.json --report-dir <owned>`. It must exit
   2 with an unchanged attempt inventory and no EDA process launch. Save the
   diagnostic and the rejected corrupt bytes.
3. Restore only the archived `simulation.json` bytes, verify their digest, and
   resume again from the same `simulation.json` with `--report-dir <owned>`. It
   must exit 0 without launching EDA, without rerunning any Test Run or merge,
   and with an unchanged attempt inventory.
4. Build the rejection record from captured exit codes, diagnostic, process
   samples, inventories, and digests: `exit_code`, `diagnostic`,
   `attempts_before`, `attempts_after`, `attempts_after_restore`,
   `eda_processes_started` (a list), `control_exit_code`,
   `control_eda_processes_started` (a list), `valid_sha256`, `corrupt_sha256`,
   and `restored_sha256`.
5. Call `validate_recovery.validate_corrupt_terminal(archived_simulation,
   restored_simulation, rejection_record)`.

## Changed pinned build refusal

1. Copy an interrupted invocation directory into an owned working root while
   keeping the `sim/<N>/targets/sim_toggle/simulation.json` layout.
2. On a disposable checkout, read `build_generation.generation` from the
   `build-result.json` under `record/build-variants/`. The pinned build lives
   at `<checkout>/.booley/build/edalize/sim/<slot>/g/<generation>/`. Set mode
   `0600` on the simulator executable in that generation and alter its bytes.
3. Run `booley flow sim --resume-from <copy>/targets/sim_toggle/simulation.json
   --report-dir <owned>` and the same command with `--dry-run`. Each must exit
   2 before any EDA launch, print a fresh `booley flow sim ... --coverage`
   command, and leave `simulation.json` and the attempt inventory unchanged.

## Resources and cleanup

Before the first mutation, list in `resources.md` every run-owned report root,
nested Coverage Record, fault control directory, corrupt copy, process group,
and fixture registration. Recovery always saves the observed failure first,
restores only owned bytes or paths, then runs the valid control in the same
run, whether or not the negative case behaved as expected.

After capture, reap all owned producers, and remove only run-owned report and
runtime state, injection environment, control directories, corrupt working
copies, and copied fixture registration. Keep the interrupted, failed, corrupt,
and restored evidence copies for findings. Confirm the shared fixture and
pinned sources are unchanged and mark each `resources.md` row released. If time
runs out, log any remaining cases as skipped.
