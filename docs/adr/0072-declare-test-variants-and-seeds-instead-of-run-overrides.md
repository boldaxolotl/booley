# Declare Test Variants and seeds instead of run-time overrides

Status: accepted

## Context

A pass only means something for the exact configuration that ran, so Booley
offers no free-form run-time overrides. A Project declares each extra
configuration as a **Test Variant** in `tests.toml`, and every **Test Run** has
an explicit, recorded seed where the Target can apply one.

## Decision

### Identity

- A **Test** is a name in a Target's `tests.toml` that the testbench
  recognizes. A **Test Variant** belongs to one Test and adds fixed run-time
  arguments plus environment variables. A Cocotb Variant may carry run-time
  plusargs (`+...`) only on Verilator; elsewhere it carries environment only. A
  Test with Variants must name a default. An empty argument list lets a Test
  gain Variants and keep its old behavior.
- A Test Run is written `test+variant@seed`; a Test without Variants has no
  Variant part. The bare Test name means its default Variant, and running a
  Test or a Target runs only default Variants; others run only when named. Test
  and Variant names cannot contain `+` or `@`, and `default` is reserved.

### What a Variant may do

- Arguments stay run-time: they follow Target plusargs and (on HDL Targets) the
  `select` argument, and add no build input, so a Variant or seed never forces
  a new Simulator Bundle. A Variant cannot repeat the `select` or seed option,
  pass Booley's seed, trace or coverage-file plusargs, pass `-` switches on
  Cocotb with Verilator, or override a plusarg the Target declares: the Target
  owns its parameter values. Variant environment cannot set variables Booley or
  the simulator integration owns.
- Test Runs that differ in arguments, environment or seed never share a
  simulator process; a cocotb batch holds only Test Runs that match in all
  three.
- Pre-Sim Commands receive the resolved Test Run names to stage per-Variant
  inputs; the bare-name variables keep meaning the Test, since hooks index
  inputs by Test.

### Seeds

- Booley never relies on a simulator's default seed. An unseeded Test Run uses
  the **Default Seed**, a Booley-wide constant a Target may override in
  `tests.toml`. Changing the constant changes every unseeded resolved Test Run,
  so it needs a release note.
- Booley uses the simulator's native seed option where one exists. Cocotb on
  Verilator passes the seed to both cocotb and Verilator, so randomized
  initialization replays per seed. Other simulators, and self-seeding
  testbenches, use a `seed` argument template. A Target with neither has
  unseeded Test Runs: no `@seed`, no recorded seed, and any seed is refused.
  `tests.toml` has no seed lists. Xcelium's native option waits for an Xcelium
  launch path.
- `test@xN` draws N distinct random seeds when the request resolves. A metric
  must name one Test Run, not `@xN`.
- `--seed random` picks a concrete seed before the Simulation Record manifest
  is published and makes it part of the work item's identity, so resume reuses
  it. `--seed` together with an `@` selector is refused, by CLI and MCP tool
  alike. A request resolving to more than 1000 Test Runs of a Target is refused
  before planning, so a request is one Simulation Record per Target.
- A failure prints the command that reruns the Test Run with the same seed.

## Rejected alternatives

- **Free-form `--plusarg`:** an undeclared argument can redefine what a Test
  checks (`+disable_scoreboard`), letting agents invent a passing
  configuration. A one-off `+verbose` needs a declared Variant too.
- **`--param`, `--define`:** the Target owns its parameter values; overriding
  them changes the build.
- **Test entries naming their testbench test:** they change what a Test means
  for every Project. A Variant is additive.
- **Seed lists in `tests.toml`:** the seed is part of the Test Run a caller or
  metric names, not of the Test.

## Consequences

- The Developer Agent can read the seeds a metric names and special-case them in
  the testbench. This is not prevented mechanically; testbench changes show in
  review.
