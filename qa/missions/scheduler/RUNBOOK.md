# Scheduler fixture recipes

This runbook gives the QA agent running the [scheduler mission](MISSION.md)
the staging, configuration fragments, reference numbers and observation
points. The mission says what to exercise; this file says exactly how.
`<asset>` below is `qa/missions/scheduler/` in the Booley checkout under test.

## Staging

1. Follow the booley-prj-caliptra README "Quick start" at the mission's pins
   in a fresh disposable directory under the run directory (add it to
   `resources.md`): clone Caliptra at the RTL pin with submodules, clone the
   demo project pin beside it, commit its `overlay/` on a `booley` branch,
   apply `.booley/patches/*.patch`, and `booley init`. A step the README gets
   wrong is a finding.
   Add a `resources.md` row for the Project registration `booley init`
   creates (its issued Session image tag and agent-state volume), released by
   `booley session down` then `booley projects forget --purge <project>`
   before the staged directory is deleted.
2. Copy `<asset>/fixtures/mem_hog.py` to `.booley/config/mcp_tools/mem_hog.py`
   and commit it in the Project repository.
3. Run every command through `booley session enter -- ...` from the host.
   For several Jobs at once, start each in its own host shell (backgrounded,
   its output in a file under the run directory) and note the start times.
4. Keep a copy of the staged `booley.toml` before area 1's config edits; every
   fragment below is undone by copying it back.

## Fixtures

| Path | Role |
|---|---|
| `<asset>/fixtures/mem_hog.py` | Custom Flow `mem_hog`: allocates and touches `--mb` MiB over `--ramp` seconds, holds it for `--hold` seconds, exits 0. Needs `--target`, as every Custom Flow does; use `--target sim_ecc`, so its history key is `sim_ecc` / `mem_hog` |
| `<asset>/fixtures/history_edit.py` | Shows, rewrites and restores the Resource History rows (`resource_history` table) in `.booley/common/runtime/jobs/slots/admission.db` (`show <db>`, `set <db> --phase P [--target T] [--memory-mb N] [--finished-at RFC3339]`, `restore <db>`). `--memory-mb` sets the peak admission sizes from. Each edit bumps `history_revision`; the first `set` keeps `<db>.qa-bak`. Run with `python3 -I`, only while no Job runs |

## Reference numbers

Peaks and wall times recorded on the maintainer's host (24 cores, 30 GB,
`[sandbox].memory = "28g"`) before this mission was written. They show
the scale, not an oracle: a large difference is worth a note, not a finding.

| Target | Phase | Peak memory | Longest wall time |
|---|---|---|---|
| `lint_ecc` | `lint` | 0.1 GB | 2 s |
| `lint_caliptra` | `lint` | 2.0 GB | 86 s |
| `sim_ecc` | `sim_build` / `sim_run` | 3.1 GB / 3.2 GB | 19 s / 415 s |
| `sim_caliptra` | `sim_build` / `sim_run` | 7.6 GB / 0.3 GB | 158 s / 208 s |
| `synth_ecc_top` | `yosys` / `openroad` | 2.7 GB / 2.1 GB | 59 s / 666 s |
| `synth_ecc_fau` | `yosys` / `openroad` | 5.9 GB / 3.6 GB | 119 s / 833 s |
| `synth_caliptra` | `yosys` / `openroad` | 17.5 GB / 12.0 GB | 1285 s / 1533 s |
| `fpga_ecc_top` | `fpga_impl` | 15.0 GB | 465 s |

An estimate is the largest recorded peak × 1.10 when `[sandbox].swap` is
non-zero (default) and × 1.25 when `[sandbox].swap = "0"`. With `"28g"` and
non-zero swap, the budget is about 28 GB minus the measured agent and server
memory (around 26 GB): `sim_caliptra`'s build (about 8.4 GB) and
`synth_ecc_fau` (about 6.5 GB) fit together, `synth_caliptra` (about 19.3 GB)
fits beside only small Jobs, and `fpga_ecc_top` (about 16.5 GB) leaves room
for small or medium Jobs. With `[sandbox].swap = "0"`, the budget drops by a
quarter of `memory` (about 7 GB at `"28g"`) and the × 1.25 margin raises those
estimates to about 9.5 GB (`sim_caliptra` build), 7.4 GB (`synth_ecc_fau`),
21.9 GB (`synth_caliptra`, fits only alone), and 18.8 GB (`fpga_ecc_top`).

## Record tests

Short `sim_caliptra` tests for area 7, each under three minutes:
`hello_world_iccm`, `smoke_test_sha256`, `smoke_test_sha512`,
`smoke_test_mbox`, `smoke_test_hmac`, `smoke_test_trng`, `smoke_test_kv`,
`iccm_lock`. Pass each with its own `--test`. `sim_ecc` Variants: `keygen`,
`sign`, `verify`, `ecdh`, `otf_reset`, `ECC_normal_test`.

## Forcing a rebuild

A repeat run reuses its Verilator build. To make a step build again, append
one comment line (`// qa-rebuild <n>`, a new `<n>` each time) to the Target's
testbench top in the staged checkout: `src/integration/tb/caliptra_top_tb.sv`
for `sim_caliptra`, `src/ecc/tb/ecc_top_tb.sv` for `sim_ecc`. The result says
why the build was or was not reused; check it rebuilt. Revert with
`git checkout -- <file>` when the area ends.

## Configuration fragments

Add each fragment to the staged `.booley/config/booley.toml`, and remove it
when its step ends.

| Name | Fragment | Use |
|---|---|---|
| `small-budget` | `[sandbox]` `memory = "<size>"`: the wanted budget plus the reserve (the measured memory of the agents and Booley's services, and without swap a quarter of the limit); restart the Session as `docs/user/SANDBOX.md` says, read the resulting `budget_mb` in a claim file, and set it back afterwards | Fit one Job and not two, or a set number of Record items |
| `serial-items` | `[flows.sim]` `run_cwd = ".booley/runs/sim/{target}"` (a template without `{attempt}` or `{test}`, so attempts share one directory; the staged relative literal `run_cwd` already isolates attempts in per-attempt Run Views per `docs/user/FLOW-SIM.md`) | Force Record items to run one at a time |
| `retired` | `[jobs]` `max_heavy = 2`, `heavy_memory = "22g"`, `max_light = 4`, `queue_max = 8` and `memory_budget = "20g"`; for the one-key-at-a-time step, one of them | Retired keys, refused with a fix hint |
| `seats` | Remove `[jobs.seats]`; then `vivado = 0`, `vivado = "x"`, `unknown_tool = 1` under `[jobs.seats]`, and `[jobs] seats = 1` | Seat Cap values, good and bad |
| `sandbox-oom` | `[sandbox]` `memory = "12g"`; restart the Session as `docs/user/SANDBOX.md` says, and set it back to `"28g"` after area 6 | Real OOM kills without squeezing the host |
| `swap-zero` | `[sandbox]` `swap = "0"` (keeping `memory = "28g"`); run `booley session refresh` on the host, check `memory.swap.max` and a Job's `budget_mb`, then restore `booley.toml` and run `booley session refresh` | Disable swap and lower the Memory Budget by a quarter of `memory` when the host has positive swap and a readable, positive baseline `memory.swap.max` |
| `swap-over-host` | `[sandbox]` `swap = "999g"` (or any size above `/proc/meminfo` `SwapTotal`, keeping `memory = "28g"`); run `booley doctor` in the Sandbox, then restore `booley.toml` | Trigger Doctor's `sandbox.swap-unbacked` warning |

## Where to look

| What | Where |
|---|---|
| Resource History | `booley resources` and `booley resources --json`; the `resource_history` table in `.booley/common/runtime/jobs/slots/admission.db` (`history_edit.py show`) |
| Memory claims, holders and waiters | `.booley/common/runtime/jobs/slots/admission.db` (`claims` table: `state` `'holding'`/`'waiting'`, `budget_mb`, `reservation_mb`, `run_alone`, `seats_json`). An ordinary waiter's reason is on the CLI `[admission]` line and in `booley_poll`. Query or snapshot the `claims` table while a Job waits or runs to catch shrinks |
| Queue text on the CLI | stderr of the waiting `booley flow` run: a `[admission]` line about every 30 seconds |
| OOM score | `cat /proc/<pid>/oom_score_adj` in the Sandbox: static `500` on EDA subprocesses and `0` on coordinators, Developer Agents, the MCP server, and `t3 serve` |
| OOM kills | `/sys/fs/cgroup/memory.events` in the Sandbox (`oom_kill` counter); the Flow's result, led by the kill line |
| Verilator parallelism | The build log, or `ps` during the build: the `make` command line's `-j<N>` |
| Cores | `nproc` in the Sandbox, and `/sys/fs/cgroup/cpu.max` |
| Host health | `free -g` and `vmstat 5` on the host during areas 3, 6 and 12 |
| Swap limits and host swap | `/sys/fs/cgroup/memory.swap.max` in the Sandbox (`0` under `swap = "0"`, up to `min(memory / 4, host swap)` by default; absent when swap accounting is off) and `SwapTotal` in `/proc/meminfo` (the Docker host's swap) |

Record times in UTC and keep every copied claim file and log under the run
directory's `evidence/`.

## Exact contention with `mem_hog`

- **No history, so a Job runs alone:** two `mem_hog` runs on an empty
  `mem_hog` history never overlap; the second waits to run alone.
- **Over-limit OOM:** under `sandbox-oom`, `mem_hog --mb 14000` exceeds the
  container limit, so the one run is killed and fails with the kill line.
