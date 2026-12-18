- **Simulation, coverage, and measurement.** Traced and coverage runs no longer
  write temporary `*.booleytrace*.core` or dump files beside Target cores
  (retained Verilator builds rebuild once). Coverage runs launch and format
  failures like plain runs, report `COV_INFRASTRUCTURE_ERROR` on unauthenticated
  or contradictory outcomes, and normalize exported Project header Coverage
  Point IDs to Project-relative paths. `booley measure` shares one coverage run
  for Targets with both `sim` and `coverage` tables
  ([#5973](https://github.com/boldaxolotl/Booley/issues/5973)).
  `booley flow sim --resume-from` lists changed areas with a rerun command on
  mismatch (`mismatch_summary` and `derived_fingerprint_count` removed) and
  supports `--dry-run`
  ([#5739](https://github.com/boldaxolotl/Booley/issues/5739)). Verilator skips
  build reuse when a listed source matches Booley output names (`.a-*`,
  `.booley-adapter-*`, `run.log`, `.booley-runtime-inputs/`).
