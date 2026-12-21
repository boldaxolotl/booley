# Mutation Flow on a fixture with known counts

Hunt Mutation Flow bugs end to end: which Mutants the generator plants, how it
picks them, how it scores them, and how it reports hangs, Mutants that do not build,
rejected input, and removed surface. The areas run on a small fixture Project
whose every Mutant site is listed by hand, so each mismatch is a finding
rather than a judgment call. The `booley-qa-run` skill runs this mission;
skim `../../shared/mutation/RUNBOOK.md` before area 1.

## Pins and prerequisites
- Booley: the candidate under test (set by the run skill; not pinned here).
- Fixture Project: `../../shared/mutation/project/` in this repository, with
  the hand-written oracle beside it in `../../shared/mutation/expected.json`.
- Tools/host needs: the issued Sandbox with Icarus, Verilator and cocotb; no
  agent CLI credentials are needed. The Flow uses no model.
- Budget: 8 h total: 420 area minutes plus 60 contingency. Areas run in
  priority order; log areas not reached as skipped. Run areas sequentially.
  Rerun on Windows only when asked.

## Staging the fixture
Follow RUNBOOK.md "Staging": a fresh disposable Project (add it to
`resources.md`), initialized through the public route, `config/tests.toml`
installed in the resolved Booley Directory, fixture and initialized files
committed. Run all four baselines first; a failing baseline is a finding, and
the closest manual state replaces the skipped area.

## Mission-specific rules
- Fixture bytes, the registry and `expected.json` are fixed. A mismatch
  between a run and the oracle is a finding, or a `qa-bug` when the oracle's
  derivation (its `rule`) is wrong. Never edit the oracle to match a run.
- Identify Mutants by `file:line:site->replacement`; IDs are hashes. Read
  them from `mutation-specs.md` and the manifest.
- Every fault works on a run-owned copy; save the failed output, then restore
  from RUNBOOK.md "Fault files".
- Run `sim_icarus` by default. Run the one exhaustive `sim_cocotb` run in area
  2 and the `kinds_verilator` runs in area 3; other areas use `sim_icarus` or a
  `--scope` subset on `sim_cocotb`, because each Verilator Mutant builds and
  costs far more.
- Follow the doc, not the code. When the report and `docs/user/FLOW-MUTATION.md`
  disagree, that is the finding; say which one you believe.

## Areas

### 1. mut-determinism — Same inputs, same Mutants (~55 min)
Intent: the RTL, scope, `--count` and `--seed` alone decide the Mutants.
Try:
- Repeat `booley flow mutation --target sim_icarus --count 10 --seed 1 --dry-run`
  twice and compare the repeated dry-run recipes with each other. Then repeat
  the real run twice (without `--dry-run`) and compare Mutants,
  `mutation-specs.md`, and the manifest identity (scope hashes, generator and
  pyslang versions, seed, count) between the repeated real runs.
- Same seed on `sim_cocotb`: the Mutants equal the `sim_icarus` ones (same
  scope). Another `--seed` changes the pick; `--seed` rejects a negative or
  non-integer value.
- Add a comment line in `rtl/counter.sv`: other files keep their IDs and
  relative pick order. Add a comment line above `alu` in `rtl/alu.sv`: the
  IDs of `alu_shift`'s Mutants, in the same file, stay.
Look for: IDs that move with unrelated edits, a seed that does nothing,
identity fields missing from the manifest.

### 2. mut-sites — Every site, no decoy (~70 min)
Intent: an exhaustive run plants exactly the oracle's candidates.
Try:
- `--target sim_icarus --count 43`; compare `mutation-specs.md` with
  `operators` in `expected.json`: per operator, the same file, line, site and
  replacement, nothing missing, nothing extra. The `self_check.sv` candidates do
  not build and are replaced, so `mutation-specs.md` lists the 43 candidates
  minus `outcomes.does_not_build` (40; none is left to replace them). Run
  `--target sim_cocotb --count 43` once and compare the same way, accounting
  for Verilator's `duplicate_dropped` deduplication (on Verilator 5.054,
  `rtl/counter.sv:12:q <= q + 4'd1;->begin end` duplicates
  `rtl/counter.sv:12:en->1'b0`, so `sim_cocotb` scores 39 instead of 40).
- No `decoys` entry is mutated, including the `ifdef` branch, the string, the
  attribute, widths, parameter defaults, and the boundary selects.
- Every Mutant applies: `campaign/variants/` holds each one; lint each deletion
  variant with the Target's simulator in the Sandbox (still parses).
Look for: a missing or extra site, a decoy mutated, a Mutant that does not
match the report text, deletion text that no longer parses.

### 3. mut-kinds — Every Mutant kind, and Verilator drops (~45 min)
Intent: each kind in the doc's operator table plants its documented Mutant, and
a Verilator Target drops exactly the Mutants whose C++ equals the baseline's or
a kept Mutant's.
Try:
- `--target kinds_icarus --count 34`; compare `mutation-specs.md` with
  `kinds.operators` as in area 2: unary removal, reduction swaps, operand
  drops, the `>>>` exchange, the sign cast, enum members with wrap-around, the
  concatenation swap, the initializer literal, and the `~k` port connection.
  No `kinds.decoys` entry is mutated. The tally equals
  `kinds.totals.icarus_exhaustive`: the `MASK` drop is the one survivor, and
  the equivalent-Mutant note appears.
- `--target kinds_verilator --count 34`: the run's `report.json` lists the
  `MASK` drop under `equivalent_dropped` and one Mutant of each
  `duplicate_pairs` entry under `duplicate_dropped`, naming the other as the
  one it duplicates (map IDs to sites with the `kinds_icarus` run's
  `mutation-specs.md`: same scope, same IDs). The report lists none of the
  three, states that 31 were scored, and has no survivor; the tally equals
  `kinds.totals.verilator_exhaustive`. Record the Verilator version from the
  manifest.
- Compare that version with the one RUNBOOK.md names. If the drops differ,
  rebuild the Mutants by hand and diff their generated C++ before you call it
  a bug.
Look for: a kind missing or extra, a decoy mutated, a drop on an Icarus
Target, a dropped Mutant listed in the report or scored, a short count the
report does not explain.

### 4. mut-selection — Picking and `--count auto` (~35 min)
Intent: selection follows the documented round-robin and sizing.
Try:
- `--count 6` takes one Mutant per operator in `operator_order`; `--count 7`
  adds a second `relational`; `--count 18` and `--count 22` match
  `picks_per_operator` unless a `rtl/self_check.sv` Mutant is picked: it does not
  build and is replaced by the next pick, which shifts the operator mix by up to
  the number in `invalid_dropped`. Which candidate is seed-dependent and not checked.
- `--count auto --dry-run` at the default timeout and with `--timeout 10m`,
  `1m`, `1h`: compare with the `auto` cases, and check that the dry run
  explains the count it chose.
- `--count 50`: 40 are scored on `sim_icarus` (the 3 that do not build are
  replaced, and no candidate is left), the shortfall line is `only 40 Mutants
  could be scored (50 requested)`, and the default threshold is 32.
Look for: a wrong operator order, an `auto` count off the oracle, a silent
shortfall.

### 5. mut-scoring — Tally, threshold and verdict (~50 min)
Intent: the verdict follows detected counts and the threshold rule.
Try:
- Exhaustive `sim_icarus` run: the tally equals `totals.exhaustive`,
  survivors are listed as "not detected" with file, line and code, and equal
  `outcomes.survivors`. The default threshold is `ceil(0.8 x Mutants scored)`,
  which is `ceil(0.8 x count)` while the run keeps `--count` Mutants; compare
  `default_threshold_by_count` for other counts. The exhaustive run scores 40,
  so its threshold is 32.
- `--min-detected 35` passes and `--min-detected 36` fails (`totals.boundary`);
  exit codes 0, 1, 2.
- The equivalent-Mutant note appears only when survivors exist: `--scope
  rtl/counter.sv` shows it, `--scope rtl/alu.sv --count 16` shows none.
- The result detail matches the report.
Look for: a threshold on the wrong base, an `invalid` count or status in the
report or the result detail, a Mutant that does not build scored,
the equivalent note on a run without survivors, an exit code off the verdict
table.

### 6. mut-timeouts — The hanging Mutant (~40 min)
Intent: a Mutant that never finishes counts as detected and says why.
Try:
- `--scope rtl/handshake.sv --count 1` on `sim_icarus` and `sim_cocotb`: the
  Mutant is `detected (timeout)`, counted apart from ordinary detections and
  included in detected.
- Read the limit from the baseline durations: `min(300, max(30, ceil(10 x
  baseline)))` per test; the 30 s floor applies. A limit that no log records
  is an observability finding. Check the 300 s cap by reading unless time
  allows a full wait.
Look for: a hang that stalls the whole run, a timeout counted as not detected
or as an error, a limit that ignores the baseline.

### 7. mut-scope — What `--scope` accepts (~35 min)
Intent: the default scope is the Target's own RTL and `--scope` only narrows it.
Try:
- The default scope equals `default_scope`: no testbench, vendored or generated
  file; `--scope` narrows it.
- Reject before any build: `tb/mutation_tb.sv`, a missing path, a `../` path, a
  non-HDL file (`tb/test_mutation.py`). Check each exit code against the doc's
  verdict table: an unusable `--scope` entry is `ERROR`, exit 2.
- An explicit `rtl/vendor/sync2.sv` is part of the Target's RTL: the doc says
  only the default scope skips vendored files, so it is accepted. Record what
  happens as a doc question, not a bug.
Look for: a rejected entry that still builds, a wrong exit code, a vendored or
generated file in the default scope.

### 8. mut-failures — Baselines and bad input (~50 min)
Intent: no verdict is invented when the run cannot give one.
Try:
- `faults/tests-baseline-fail.toml`: `ERROR`, exit 2, no Mutant run.
- `faults/unelaborated.sv`: baseline does not elaborate, `ERROR`, exit 2.
- `faults/syntax_error.sv`: the run names the file and the parser diagnostic,
  exit 2.
- The `self_check.sv` Mutants (`--scope rtl/self_check.sv --count 3`) do not
  build, so every one is dropped, and the run ends with `ERROR` (exit 2, no
  Mutant selected to score) with the 3 IDs in `invalid_dropped`. Do this on both
  Targets.
- A run with no agent CLI credentials in the Sandbox works.
Look for: one inconclusive Mutant (a cocotb run with no result line, a compile
failure outside the build step) turning a whole run into `ERROR`, a Mutant
that fails to build counted as detected.

### 9. mut-removed — Retired names fail with a fix hint (~25 min)
Intent: retired names fail clearly and leave nothing behind.
Try:
- `booley flow mutation --steer x` and `--regen-lock` are rejected by the
  argument parser.
- `booley specialist mutation_tester` is refused with `Use booley flow mutation.`.
- `[models] mutation_tester` and `[specialists.mutation_tester]` in the
  Project config are each reported with their fix hint.
- A leftover lock file and a `mutation_tester` scratch directory in the
  Booley Directory are ignored and left untouched by a real (non-dry) run.
Look for: a retired flag that is silently accepted, a hint that names a surface
that does not exist.

### 10. cleanup — Mutation cleanup (~15 min)
Reap simulators, restore fault files and the registry, and release the fixture
Project and its resources in `resources.md`.

## Known traps
- Mutant IDs are hashes; compare by file, line, operator, site and replacement.
- A hanging Mutant costs at least 30 s per test; a full exhaustive Verilator
  run is slow, so run it once.
- cocotb runs the suite in batches, so one bad test can touch its neighbours.
- Plain `booley flow sim` reports a failed Icarus build as `ERROR` but a failed
  Verilator build as `FAIL`; the Mutation Flow drops and replaces both.
- Parallel sub-agents share the host Sandbox cap (`[sandbox] max_sessions`,
  default 4); new Sandbox starts are refused at capacity.
