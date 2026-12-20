# Memory-budget Job scheduling under real load

Hunt bugs in how Booley admits Jobs against a measured Memory Budget: the
estimates it keeps, who waits and what the queue says, how reservations shrink,
what happens when the kernel kills a Job for memory, how a Simulation Record
admits its items, how Specialists are admitted beside Flows, thread counts,
Seat Caps, and the retired `[jobs]` keys.
These fail under load, which unit tests do not reproduce, so the areas run on
Caliptra, whose Jobs reserve from 0.1 GB to 22 GB each, and on a small
Custom Flow, `mem_hog`, for the cases that need exact control. The
`booley-qa-run` skill runs this mission; skim [RUNBOOK.md](RUNBOOK.md) before
area 1.

## Pins and prerequisites
- Booley: the candidate under test (set by the run skill; not pinned here).
- Upstream RTL (outer repo): https://github.com/chipsalliance/caliptra-rtl @
  `e379800c5467379386f96a9a51a539bd662b608a`, with submodules.
- Demo project: https://github.com/boldaxolotl/booley-prj-caliptra @
  `c78589362750cc02811905b855eb885fd612e750`. Its README's Quick start
  commits its `overlay/` (`.booley/` and the `.core` files) on top of the
  upstream checkout and applies its `patches/`.
- Mission fixtures: the Custom Flow `fixtures/mem_hog.py` and the helper
  `fixtures/history_edit.py`.
- Tools/host: Linux x86-64 with cgroup v2, at least 30 GB of RAM, 16 cores
  and 60 GB of free disk; the `booley-sandbox-riscv` image; Vivado 2025.2 on
  the host for area 10. No agent CLI credentials are needed, except for the
  MCP check in area 3 and for area 8, which are skipped without them.
  Area 3's Dashboard check needs an operator client with the `preview_*`
  tools, and is skipped without them.
- Budget: 8 h for the primary run: 480 area minutes. Area 8 needs agent
  credentials; without them its 20 minutes are contingency.
  Area 12 is an optional follow-up outside this timebox. Areas run in
  priority order; log areas not reached as skipped. Run areas sequentially:
  each one depends on what the Booley Directory holds.

## Mission-specific rules
- The docs are the oracle: `docs/user/CONFIG.md` ("Jobs and concurrency",
  "Job resource history"), `docs/user/SANDBOX.md` ("Project settings
  (`[sandbox]`)"), `docs/user/FLOW-SIM.md`, `docs/user/FLOW-FPGA.md` and
  ADR 0087 (`docs/adr/0087-admit-jobs-against-a-measured-memory-budget.md`).
  When the run and a doc disagree, that is the finding; say which you believe.
- Upstream RTL and the Project pin are immutable inputs. Configuration
  fragments, history edits and forced rebuilds work on the staged copy and
  are undone at the end of their area (RUNBOOK.md says how).
- Copy the claim files and queue lines at the moment you see them; they vanish
  when the Job moves on. A behavior with no evidence is not a finding.
- Time is part of the result: record when each Job was submitted, started and
  finished, and the queue position it reported.
- Watch the host: if host memory pressure threatens the desktop or other
  work, stop the area, record it, and lower `[sandbox].memory`.

## Areas

### 1. setup — Stage Caliptra, baselines, budget warning (~60 min)
Intent: a known Project and a Resource History with real numbers.
Try:
- Stage per RUNBOOK.md "Staging". `booley host doctor`, then
  `booley doctor --deep` in the Sandbox, passes (with `[sandbox].swap` passing
  at up to `min(memory / 4, host swap)` beyond memory); with `[sandbox].memory`
  removed, Doctor warns `sandbox.memory-unset`, says what the budget falls back
  to, and skips `[sandbox].swap` (`no swap limit without a parseable
  [sandbox].memory`). Put it back.
- Baselines, one at a time: `lint_ecc`, `lint_caliptra`, `sim_ecc` (one
  Variant), `sim_caliptra` (one test), `synth_ecc_top`, `fpga_ecc_top`, and
  `mem_hog --mb 300 --hold 5`. Each passes; note its wall time. During the
  baseline `mem_hog` run, record claim `budget_mb` in `admission.db` (`claims`
  table, see RUNBOOK.md "Where to look"), `/sys/fs/cgroup/memory.swap.max`,
  and host `SwapTotal` from `/proc/meminfo`.
- `booley resources`: one entry per Target, phase and Test Run; compare the
  peaks with RUNBOOK.md "Reference numbers" and note big differences.
- `[sandbox].swap` with `swap-over-host` and `swap-zero` (RUNBOOK.md):
  - `swap-over-host`: set `[sandbox].swap` strictly above the Docker host's
    `SwapTotal` (for example, `swap = "999g"`) and run `booley doctor` in the
    Sandbox; confirm it warns `sandbox.swap-unbacked`, naming the configured
    swap, the Docker host's swap, and the fix (`lower [sandbox].swap` and
    `booley session refresh`).
  - `swap-zero`: set `[sandbox].swap = "0"`, run `booley session refresh` on
    the host, then inside the Sandbox confirm `booley doctor` passes
    `[sandbox].swap` (`0g beyond its memory`). Run
    `mem_hog --target sim_ecc --mb 64 --hold 10` and read `budget_mb` in the
    `claims` table while it holds: when the baseline had both `SwapTotal > 0`
    and a readable, positive `/sys/fs/cgroup/memory.swap.max`, confirm
    `/sys/fs/cgroup/memory.swap.max` is now `0` and `budget_mb` is lower than
    baseline by roughly a quarter of `[sandbox].memory` (about 7168 MiB at
    `"28g"`, allowing for small RSS movement in measured Developer Agent and
    service processes); otherwise (`SwapTotal = 0` or
    `/sys/fs/cgroup/memory.swap.max` absent, unreadable, or `0`), record that
    baseline already held the no-swap headroom so the `budget_mb` reduction
    comparison is unavailable on this host.
  - Restore: copy back the saved baseline `booley.toml` (removing
    `[sandbox].swap`), run `booley session refresh` on the host, and confirm
    inside the Sandbox that `booley doctor` passes with no
    `sandbox.swap-unbacked` warning, `/sys/fs/cgroup/memory.swap.max` returns
    to baseline (when swap accounting is on), and a
    `mem_hog --target sim_ecc --mb 64 --hold 10` claim's `budget_mb` returns
    to the baseline Memory Budget.
Look for: a Doctor warning that misstates the fallback, a phase missing from
`booley resources`, a Job not admitted or not recorded, `swap = "0"` leaving
`memory.swap.max` non-zero or not reducing `budget_mb` when baseline had
positive host swap and a readable, positive `memory.swap.max`, an
over-host-swap setting missing `sandbox.swap-unbacked` or misstating the host's
swap or fix, or restoring baseline `booley.toml` failing to restore the Memory
Budget or Doctor status.

### 2. sched-history — Estimates and their fallbacks (~40 min)
Intent: estimates come from recorded peaks, as the docs describe.
Try:
- Compare `booley resources --json` with `history_edit.py show`: per-phase
  records for sim (`sim_prepare`, `sim_build`, `sim_run`), synth (`yosys`,
  `openroad`), the Test Run naming (`tests=...`; seeds of one Variant share an
  entry).
- Reservation = largest recorded peak × 1.10 when `[sandbox].swap` is non-zero
  (default) and × 1.25 when `[sandbox].swap = "0"`: read `reservation_mb` in
  the claim of a running `sim_caliptra` under default swap and under
  `swap-zero` (or check a `mem_hog` claim during area 1's `swap-zero` step),
  and verify both against history.
- Fallback: a `sim_ecc` Variant never run before borrows the Target's
  estimate; a `mem_hog` run with `--target sim_caliptra` borrows the
  Project's. Only a phase
  never measured runs alone. CONFIG.md describes this since #4026; check the
  wording against what happens.
- Retention: 21 quick `mem_hog --mb 32 --hold 0 --ramp 0` runs keep 20
  records for the key. Age one key's `finished_at` past 90 days with
  `history_edit.py`; the next recording Job deletes that key only.
- `booley doctor --deep` adds no records. A corrupt Resource History row does
  not stop a Job: after a `history_edit.py set` (which saves the backup), make
  one `resource_history` row's `record_json` invalid in the admission
  database, run a Job (it still starts, sized as unknown: the whole history
  reads as empty until the restore), then run `history_edit.py restore`.
Look for: an estimate below a recorded peak, an OOM or timeout run that lowers
an estimate, a key that outlives retention, a Doctor run that records.

### 3. sched-admission — Waiting and what the queue says (~60 min)
Intent: a Job that does not fit waits, says why, and starts when it fits.
Try:
- Real mix, no fragment: start `synth_ecc_fau`, `sim_caliptra` (one test),
  `synth_ecc_top`, `lint_caliptra` and `sim_ecc` a few seconds apart. Sum the
  estimates against the budget; exactly the Jobs that do not fit wait. Each
  waiter reports memory needed, memory free of the budget, its position, and
  the largest holders by run, Flow, Target and MiB. The CLI repeats a
  `[admission]` line about every 30 seconds.
- `small-budget` below `sim_caliptra`'s estimate: it runs alone with the
  "exceeds the Memory Budget" warning in its result.
- A long queue: submit more blocked Jobs than the old queue limit of 8; every
  one waits with its position and none is refused. Nothing is left in the
  `memory/` directory afterwards.
- Dashboard: pair a tab on the host
  ([DEVELOPER-CHILD.md](../../shared/DEVELOPER-CHILD.md), "Your browser
  tab") and open the main checkout's (`/work`) Dashboard as step 5 of the
  [T3 Code GUI QA runbook](../../shared/t3/RUNBOOK.md) says, before
  submitting the real mix. While Jobs wait, take a screenshot and save the
  CLI's `[admission]` lines and the snapshot JSON for `/work` (runbook step
  8) together: every waiter shows with the CLI's queue position. This needs
  no agent credentials. Without the `preview_*` tools, log the skip and go
  on.
- With agent credentials: submit `lint_caliptra` over MCP while the budget is
  full; `booley_poll` shows `QUEUED (position N)` with the same reasons, and
  the Dashboard shows it in the same position.
Look for: a waiter with no reason, "free" that does not match budget minus
holders, a Job that starts while it does not fit, a stale claim file, a
budget change ignored by later Jobs.

### 4. sched-fifo — A later Job waits its turn (~45 min)
Intent: queue order is strict priority FIFO. The first Job that cannot start
holds back every Job behind it in that order, however small or short; no Job
jumps ahead.
Try:
- Holder `synth_ecc_fau` (about 16 min); front waiter a `mem_hog` whose
  recorded estimate, set with `history_edit.py`, is above the free budget yet
  leaves room beside it for `lint_ecc` and the `sim_ecc` below; then
  `lint_ecc` (seconds, own history), which fits now. `lint_ecc` stays queued
  behind the `mem_hog` and starts only after it starts, when `synth_ecc_fau`
  ends.
- Behind the same front and `lint_ecc`, a new `sim_ecc` Variant (borrowed
  estimate) that also fits now: it starts only after both, in submission
  order.
Look for: any later Job starting while an earlier one of the same priority
waits, a holder displaced or stopped to make room.

### 5. sched-shrink — Reservations shrink as phases end (~40 min)
Intent: a running Job gives memory back as its phases finish, and never takes
more.
Try:
- `small-budget` that fits `sim_caliptra`'s build but not the build plus
  `synth_ecc_top`. Start `sim_caliptra` with a forced rebuild, then
  `synth_ecc_top`. Poll the holder's `reservation_mb`: it drops after the
  build, and `synth_ecc_top` starts at that moment.
- `synth_ecc_fau`: its reservation drops from the Yosys estimate to the
  OpenROAD one when Yosys ends.
- A `sim_ecc --coverage` run and a `mem_hog` run (a Custom Flow): their claim
  stays constant to the end, as ADR 0087 says.
Look for: a reservation that grows, a shrink that never lets a waiter in, a
shrink on a Flow that should hold.

### 6. sched-oom — Kernel OOM kills (~60 min)
Intent: an OOM-killed Job runs once and fails with a result led by the kill.
Try:
- `sandbox-oom` (RUNBOOK.md): restart the Session with a 12 GB limit. Lower
  the `sim_build` estimates of `sim_caliptra` and `sim_ecc` with
  `history_edit.py` so both fit, then start both with forced rebuilds. While
  they build, read `oom_score_adj`: EDA subprocesses have `500`, while
  coordinators, the MCP server, `t3 serve`, and any Developer Agent stay at `0`.
- The kernel kills whichever EDA subprocess uses the most memory. That Job's
  result leads with a line naming the kill and the Sandbox's limit, and the
  Job fails; it is not run again. The other Job continues untouched. History
  records `oom_kill`, which raises the next run's estimate.
- Exactly controlled: `mem_hog --mb` above the container limit is killed
  once and fails with that out-of-memory line; it runs once.
- Compare with `docs/user/CONFIG.md` "Jobs and concurrency".
Look for: EDA subprocesses without `500`, coordinators, Developer Agents,
the MCP server, or `t3 serve` raised above `0`, a Developer Agent or the MCP
server killed while it used less than half (`50%`) of the limit more than an
EDA process, a second run after the kill, a compiler kill reported as a
compile error, a result that does not lead with the kill, a kill not recorded
in history.

### 7. sched-records — Each Simulation Record item is admitted (~50 min)
Intent: a Simulation Record runs its items in parallel only while their
reservations fit.
Try:
- `sim_caliptra` with eight tests from RUNBOOK.md "Record tests" using the
  staged relative literal `run_cwd`: per `FLOW-SIM.md`, each attempt runs in
  its own Run View, so after the shared build items overlap up to the core
  count while their reservations fit. In `admission.db` (`claims`), the Flow's
  own claim drops to zero once the build is settled, then each item holds its
  own.
- `sim_caliptra` again under `serial-items` (a shared-directory template
  without `{attempt}` or `{test}`): as `FLOW-SIM.md` says, items run one at a
  time.
- `sim_ecc` with all six Variants (with `serial-items` removed so the staged
  relative literal `run_cwd` is active again) and `small-budget` fitting two
  runs: never more than two at once; results come back in manifest order.
- `synth_ecc_top` started during the `sim_caliptra` Record waits for budget
  between items, not for the whole Record.
Look for: items running under the Flow's claim after the build, more items in
parallel than fit, a Record that stalls with free budget.

### 8. sched-specialists — Specialists admitted by fixed memory (~20 min)
Intent: a Specialist reserves a fixed per-call amount as an ordinary claim,
participates in ordinary queue ordering, and stays out of Resource History,
as ADR 0087 says. Skip this area when no Agent CLI credentials are available.
Try:
- With the budget free: `booley specialist reviewer --category rtl --focus
  bugs --scope src/ecc/rtl/ecc_adder.sv` (do not pass a `--timeout` below 10
  minutes; the Specialists section of
  `docs/user/FLOW_REFERENCE.md` enforces a 10-minute minimum per model call,
  raising smaller values to `10m`). Its claim reserves `512 MiB` per
  concurrent guide call (`1024 MiB` for a two-guide review) as an ordinary
  claim; `booley resources` lists only Target rows and no Target's figures
  change.
- `small-budget` that fits `sim_caliptra`'s build and little else: start
  `sim_caliptra` with a forced rebuild, then the Specialist. It waits with a
  queue reason and starts when the build's reservation shrinks or ends.
- A run-alone Job (a `mem_hog` with its history deleted) submitted while the
  Specialist holds waits until the Specialist releases; a Specialist whose
  fixed reservation exceeds the budget runs alone with a warning.
Look for: a Specialist that starts over the budget, a Specialist reading or
writing Resource History, or a run-alone Job bypassing a holding Specialist.

### 9. sched-threads — Build threads follow cores and running Jobs (~25 min)
Intent: Verilator's build parallelism is the Job's share of the cores.
Try:
- Alone: the `sim_caliptra` build uses `-j<cores>`; compare with `nproc` and
  the CPU quota. The history record's `threads` matches.
- With one other memory holder (`mem_hog --hold 600`), the next forced
  `sim_ecc` build uses about half; with three holders, a quarter (the build
  and the three holders share the cores).
- A `make_options` with its own `-j`, added on the staged copy, is kept.
Look for: a thread count above the cores, one that ignores other Jobs, a
Project `-j` overridden.

### 10. sched-seats — Seat Caps for Vivado (~35 min)
Intent: Vivado needs a Seat Cap, and a capped Job waits for a seat.
Try:
- Two `fpga_ecc_top` runs with `vivado = 1`: the second waits for the seat
  and its queue text says so, even when memory is free. Its real estimate
  (about 16.5 GB with swap, or 19 GB without) also blocks on memory, so first
  lower the `fpga_impl` history to 4000 MiB with `history_edit.py`. It starts
  when the first ends.
- Remove `[jobs.seats]`: the Flow is refused before it queues and Doctor
  FAILs, both naming the fix. Each bad value in RUNBOOK.md "seats" fails
  with the key named. Restore `vivado = 1`: Doctor passes with the cap shown.
Look for: a refusal after queueing, a bad value accepted, a seat wait with no
seat in its reason, a second Vivado run beside the first.

### 11. sched-cutover — Retired `[jobs]` keys (~25 min)
Intent: the retired keys are refused everywhere with one clear fix.
Try:
- `retired`: `booley flow sim`, `booley resources` and a Project command over
  MCP are refused, naming each key and line with the fix; `booley doctor` and
  `booley upgrade` still run and Doctor FAILs with the same fix.
- Follow the fix hint literally (delete the lines, or run booley-heal); the
  Project runs again.
- Each of the five keys alone gives its own reason: `max_heavy` and
  `heavy_memory` (memory admission), `max_light` (Specialists admitted by
  memory), `queue_max` (no queue limit) and `memory_budget` (set
  `[sandbox].memory`).
- Search help, `booley cheat` and the user docs for Job Slots, `max_heavy`,
  `heavy_memory`, `max_light`, `queue_max`, `memory_budget`, a light Job
  Class, a queue limit or slot counts described as current behavior.
Look for: a command that runs with retired keys, a hint naming a surface that
does not exist, docs still describing Job Slots.

### 12. sched-fullchip — Full-chip synthesis against everything else (~60 min, optional follow-up)
Intent: the largest Job behaves under a real mix.
Try:
- `synth_caliptra` (Yosys about 17.5 GB) with `sim_caliptra` Records and
  `lint_caliptra` submitted behind it: the queue text, the shrink to the
  OpenROAD estimate and who starts then; host memory stays healthy.
Look for: a Job admitted over the budget, a stalled queue, host swap or OOM
outside the Sandbox.

### 13. cleanup — Scheduler cleanup (~20 min)
Stop every Flow and `mem_hog`, confirm `common/runtime/jobs/slots/memory/`
is empty, restore `booley.toml`, the Resource History
(`history_edit.py restore`), forced-rebuild edits and `[sandbox].memory`,
restart the Session if its limit changed, and release the staged Project and
its resources in `resources.md`: `booley session down`, then
`booley projects forget --purge <project>`, then delete the staged directory.

## Known traps
- There is no `booley jobs` command and `booley_status` shows no queue: read
  the CLI's `[admission]` lines, `booley_poll`, the Dashboard and the claim
  files.
- "Free" in the queue text is the budget minus reservations, not free host
  memory; it is 0 while a Job runs alone.
- Each claim keeps the budget it was created with; a `booley.toml` change only
  affects later claims.
- A repeat sim run reuses its build: force a rebuild (RUNBOOK.md) whenever a
  step depends on the build phase.
- Every run records new peaks: lower or restore the history before each step
  that depends on a given estimate.
- Until booley#4048 is fixed, a plain `fpga` run stalls after Vivado's
  "Synthesis finished" with `[vivado] <defunct>` processes under the
  execution supervisor. Check whether the candidate still does this once;
  then run every `fpga` step as
  `booley session enter -- /sbin/docker-init -s -- booley flow fpga ...`.
- Until booley#4534 is fixed, every `sim_caliptra` Record item reserves the
  whole build estimate (the Project has Pre-Sim Commands), and the first item
  runs under the Flow's claim. Do not file either again.
- Parallel sub-agents share the host Sandbox cap (`[sandbox] max_sessions`,
  default 4); new Sandbox starts are refused at capacity.
