- **Resumable coverage runs.** `booley flow sim --coverage` plans one work item
  per Test Run plus a merge step, so `booley flow sim --resume-from
  <simulation.json>` continues interrupted coverage runs without repeating
  `--coverage`, reusing finished Test Runs and the verified instrumented build
  ([Resuming a coverage run](https://github.com/boldaxolotl/Booley/blob/main/docs/user/COVERAGE.md#resuming-a-coverage-run),
  [#7043](https://github.com/boldaxolotl/Booley/issues/7043)).
