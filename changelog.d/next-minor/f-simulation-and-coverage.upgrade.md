- **Simulation, Coverage, and `metrics.toml` breaking changes.**
  - **Parallel Run Views:** Remove `"sim-run-view"` from `[features].enable`.
    Unset `run_cwd` writes to per-attempt paths listed in the report. Delete any
    leftover `*.booleytrace*.core` or `booley_vcd_dump.booleytrace.sv` from
    older cancelled runs.
  - **Pre-Sim Commands:** Delete refused `[flows.sim].pre_sim_build_access =
    "legacy-per-test"`, move compile-input steps to FuseSoC `generators:`, and
    write Pre-Sim output under `$BOOLEY_DIR/build/pre-sim`
    ([#7393](https://github.com/boldaxolotl/Booley/issues/7393)).
  - **Coverage formats and `metrics.toml`:** Run `booley coverage
    convert-waivers` for refused `v1` waivers; delete or recollect older
    gzip-only Coverage Records (now `coverage.sqlite`,
    `booley.coverage-sqlite/v1`); move `tests_failed`/`tests_total` out of
    coverage tables into `[<target>.sim]`/`[defaults.sim]` (deleting
    `[defaults.coverage] tests_failed_max`) and remove
    `"coverage-test-metrics-removal"` from `[features].enable`
    ([Write `metrics.toml`](https://github.com/boldaxolotl/Booley/blob/main/docs/user/METRIC-DRIVEN-DEVELOPMENT.md#write-metricstoml),
    [#7377](https://github.com/boldaxolotl/Booley/issues/7377)).
  - **Simulation schema and `--verbose`:** `simulation.json` is now
    `booley.simulation-projection/v5` (old `record/manifest.json`,
    `record/summary.json`, `work-items/*/result.json`, and
    `attempts/*/attempt.json` are removed; 0.5 runs cannot resume,
    [#6973](https://github.com/boldaxolotl/booley/issues/6973)). `booley flow
    sim --verbose` and MCP `sim` `verbose` are removed (remove
    `"sim-verbose-removal"` from `[features].enable`,
    [#7376](https://github.com/boldaxolotl/Booley/issues/7376)).
