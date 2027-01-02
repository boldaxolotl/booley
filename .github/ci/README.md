# CI policy

Why the `Tests` workflow (`.github/workflows/test.yml`) runs what it runs. The
job selection itself is code: read `.github/scripts/ci_changes.py` (categories
and `required_jobs`), `ci_flake_stress.py`, `ci_flake_stress_cutoff.py`,
`ci_shard_manifest.py`, `ci_test_shards.py`, `ci_pytest_rerun.py`,
`ci_flake_ledger.py`, and `ci_flaky_quarantine.py` for the mechanics. Local
checks and the path from branch to `main` are in
[CONTRIBUTING.md](../../docs/internals/CONTRIBUTING.md), the merge queue in
[merge-queue.md](../../docs/internals/agents/merge-queue.md), Renovate in
[dependency-updates.md](../../docs/internals/agents/dependency-updates.md),
releases in [RELEASES.md](../../docs/internals/RELEASES.md), and the image
checks in [session-runtime.toml](../contracts/session-runtime.toml).

## Which Python and OS runs which tests

A pull request covers Python 3.11, 3.13, and 3.14 and each OS at least once,
not every combination. That keeps the required gate to many short parallel jobs
instead of a full OS-by-Python matrix:

- Python 3.14 on Windows runs the registered [OS-specific](#os-specific-tests)
  modules in ten duration-balanced shards, skipping
  [Sandbox-only tests](#sandbox-only-tests).
- Python 3.14 on Ubuntu runs the complete suite under branch coverage in
  twenty `coverage-shards` jobs with `worksteal`, using coverage.py's
  `sysmon` core (PEP 669) so one instrumented run replaces a plain run plus a
  coverage run.
- Python 3.11 on Ubuntu runs a focused compatibility suite on pull requests
  (`linux_shard_count=0`, matching Windows 3.11/3.13); nightly scheduled runs
  on `main`, `workflow_call` runs on release tags, and release validation
  dispatches run the complete Python 3.11 suite in eight duration-balanced
  shards with `worksteal` (and nightly `main` runs refresh `pytest-durations`).
- Python 3.11 and 3.13 on Windows run a fixed list of registered OS-specific
  modules (the `Run focused compatibility suite` step).

The Windows legs of `Tests` run only OS-specific modules because Windows jobs
fail from flakes more often than Linux ones, and a test whose result cannot
differ by OS tells us nothing new there. The `flake-stress` Windows leg likewise
repeats only the changed modules that are registered, and is absent when none
is.

The weekly `full-python-matrix.yml` runs the complete suite on Ubuntu for
Python 3.11, 3.13, 3.14, and 3.15, and the registered OS-specific modules on
Windows for Python 3.11, 3.13, and 3.15. Most Booley code runs in the Sandbox,
so a Windows failure outside those modules is rarely a host bug: register a test
that meets the [OS-specific](#os-specific-tests) rule instead of relying on a
Windows run of everything. The Tests workflow already covers Windows Python
3.14. This weekly run is the only CI run on Python 3.15 (Ubuntu and Windows),
the only complete-suite run on Python 3.13, and the only full OS-specific run
on Windows Python 3.11 and 3.13.

Each leg runs as four duration-balanced shards, because one job per leg outgrew
the 30-minute job limit. A `verify` job per leg proves the shards together
selected every collected test once and reported at least the leg's
collection-collapse floor (`min_tests`): 10,000 on Ubuntu, 3,000 on Windows.

Every Linux and weekly complete-suite run uses `-m "not native_bwave"`; the
`bwave-integration` job runs the `native_bwave` tests, which need the compiled
B-Wave binary. The Windows legs of both workflows add `os_specific` to that
expression.

## Main pushes and the nightly run

A push to `main` runs only the jobs in `MAIN_PUSH_JOBS` (`ci_changes.py`, which
says why). The PR suite is not repeated there because the queue candidate
already passed on the same tree; the nightly run covers `main`'s tip, including
the full Python 3.11 shards.

The nightly run (01:47 UTC on `main`) selects every job except `riscv-image`,
which stays path-gated on every event. It catches what the queue cannot: a
classifier that skipped a needed job, a manual incident merge, and drift in
runners, toolchains, or unpinned dependencies. `main` evidence comes from it.
It also refreshes the `main`-scoped pip and Rust caches and produces the
`pytest-durations` artifact that [later runs shard
with](#shard-safety-and-durations). Until that night's run, a pull request's
first run after a dependency merge restores an older pip entry by prefix, purges
it, and reinstalls (see [pip cache](#pip-cache)).

## Sandbox-only tests

Windows runs Booley only as a host, so tests of code that runs only in the
[Sandbox](../../docs/GLOSSARY.md#using-booley) carry the `sandbox_only` marker,
which skips them on Windows. Where a test goes is the rule in
`tests/sandbox_only.py`; `tests/architecture/test_sandbox_only_tests.py` fails
with the module, its tests, and the import path when a host-reachable module is
covered only by Sandbox-only tests. No workflow may mention `sandbox_only`, so
no mark expression can drop these tests on Linux.

The guard has two blind spots. It counts a test as Windows coverage even if a
`skipif` or the `native_bwave` marker keeps it off Windows, and it works per
module, not per function, so a host-reachable function tested only by
Sandbox-only tests passes if another test covers its module. Keep tests of help
text, argument parsing, and config loaders on Windows.

## OS-specific tests

A test runs on Windows only when the code it exercises runs on a Windows host
and the test drives real OS behavior there; a faked platform or a mocked process
does not count (see [principle 16][principle-16]).
Register only such tests in `tests/os_specific.py`, the only place that applies
the `os_specific` marker. Keep them in small modules: when a module mixes them
with other tests, move them into a registered `<module>_host.py` sibling. A test
module of Sandbox-only code that branches on the platform stays registered and
is listed in `tests/sandbox_only.py`, so Windows collects and skips it.
The marker skips nothing; the Windows `test` legs select on it (see
[Which Python and OS runs which tests](#which-python-and-os-runs-which-tests)).

[principle-16]: ../../docs/internals/CODING_PRINCIPLES.md#16-verification-is-deterministic-and-bounded

`tests/architecture/test_os_specific_tests.py` fails on:

- a `test_*.py` module under `tests/` that branches on the platform and is not
  registered;
- a module under `src/booley/` that branches on the platform with no registered
  test covering it and no exemption;
- an exemption whose module no longer branches on the platform, or that has no
  reason;
- a registered path that does not exist, or the marker written outside
  `tests/os_specific.py`.

A test covers a module when it imports it or names it in a string, itself or
through a support module; `conftest.py` and `tests/architecture/` do not count.
A platform branch is a platform check or an import of a listed platform-specific
or OS-inspecting module. `tests/architecture/platform_branches.py` lists what
counts and holds the exemptions, `PLATFORM_EXEMPTIONS`, each with its reason.

The guard has these blind spots:

- Detection is syntactic and names a fixed list. These pass unnoticed: feature
  probes (`hasattr(os, "getuid")`, `getattr(signal, "SIGKILL", None)`), an
  aliased or member-imported `sys`, `os`, or `ctypes` name
  (`from sys import platform`), any other platform flag, and `IS_WINDOWS`
  imported any other way.
- A test that fakes the platform (`monkeypatch.setattr(sys, "platform", ...)`)
  is not detected; register it by its subject.
- Coverage is per module: one registered test of a module satisfies every branch
  in it, and a registered test counts even when it is Sandbox-only and Windows
  skips it.
- A test module's own code is all that is checked; a branch or skip marker it
  takes from a support module, `conftest.py`, or another test module is not
  attributed to it.

## Docker CLI guard

A unit test that starts the host's `docker` is slow, load-sensitive, and depends
on the host. `tests/docker_cli_guard_plugin.py` therefore fails every test
outside `tests/docker/` and `tests/smoke/` that starts a `docker` process: at
once, naming the command line, or at teardown when the failure was swallowed, as
on a worker thread or by `except BaseException`.

A test opts out in one of two ways:

- It carries the `docker_cli` marker, on the test or as a module `pytestmark`,
  because it runs the real CLI or its own `docker` stub.
- It installs a shared fake that puts a `docker` program on `PATH`:
  `install_fake_docker`, or `PathToolFake.install` for `docker`.

The guard watches `subprocess.Popen` in the test process. It does not see a
`docker` started by a child process the test runs, a shell command line
(`shell=True`), `os.system`, `os.posix_spawn`, or `os.exec*`.

## Shard safety and durations

The sharded pytest jobs split with `pytest-split` (`least_duration`: longest
first into the lightest shard). `ci_shard_manifest.py` only records each shard's
eligible tests, its selected tests, and the digest of the durations file it
split with. Each leg's verifier (`ci_test_shards.py`) fails if a test is omitted
or selected twice, a shard is missing, the shards collected different sets, or
they split with different durations.

Durations come from CI runs, not from the repository. `test-verify` in a `main`
run that runs sharded Ubuntu 3.11 legs (the nightly run, or a manual run
dispatched with `linux_shard_count` >= 2) merges the Windows and Ubuntu 3.11
shards' measured times into the `pytest-durations` artifact. Coverage shards
record none: tracing would inflate
them. Each run takes the newest such artifact of this repository's `main` once
(`ci_durations.py`) and stages it for all its shards; `flake-stress` estimates
a changed module's run time from the same files. With no artifact, or for a
test it does not list, `pytest-split` weighs tests equally (an unlisted test
gets the mean of the listed tests it collected), so every collected test still
runs.

`flake-stress` charges a test function the files do not list by its module's
recorded average: per case times the cases in its literal `parametrize` lists,
or per function when a list is not a literal. In a module with no recorded test
it charges one second per case. No unlisted function costs less than one second.

Such an estimate can be far too low, so `flake-stress` starts no test later than
19 minutes into its 25-minute job; the rest is for tests still running and the
uploads. It queues the first repetition of every test before any second one
(`--repeat-scope=session`), so the cutoff costs most tests a few repetitions
instead of costing the last tests all of theirs. `ci_flake_stress_cutoff.py`
then reports in the step summary how many test runs started. A curtailed job
passes only when nothing failed and every test ran at least three times.

## Shard counts and benchmarks

Manual `Tests` runs accept dispatch inputs (declared in
`.github/workflows/test.yml`) that change the shard layout, so a candidate
layout can be measured without a code change; `ci_changes.py` rejects the
Linux shard/scheduler overrides and benchmark flags outside
`workflow_dispatch`. The defaults (ten Windows shards, focused Ubuntu 3.11
compatibility on pull requests with eight shards on nightly and release runs
under `worksteal`, and twenty coverage shards with `worksteal`) target keeping
ordinary pull-request jobs inside three minutes; the CLI options and their
allowed values are in `ci_changes.py`.

## Rerun of failed tests

The merge queue retries nothing, so one rare test failure would eject a PR or
batch. The pytest steps of the `docs-check`, `test`, and `coverage-shards` jobs
therefore run with `-p ci_pytest_rerun --reruns=1 --rerun-show-tracebacks`:
`pytest-rerunfailures` reruns each failed test once, in its own worker right
after the failure, with the same options as the run, and
`.github/scripts/ci_pytest_rerun.py` records the result. Other jobs do not
rerun. The job passes when every failed test passes again, or when only
[quarantined](#quarantine-of-flaky-tests) tests fail again.

- A test that fails once and passes on the rerun is recorded in the step
  summary ("Passed on rerun") and in `junit.xml` as `flakyFailure` or
  `flakyError` inside its `testcase`. A test that fails again keeps its
  failure; the log's "rerun test summary info" shows its first failure. A
  quarantined test's second failure becomes `quarantinedFailure` or
  `quarantinedError`, and the failure counts leave it out.
- A test that fails and then skips on the rerun fails the job ("Skipped on
  rerun" in the step summary), unless it is quarantined.
- A deterministic break fails its rerun as well, whatever the number of failed
  tests. A collection error is never rerun.
- A crashed worker's test is rerun in a replacement worker only under the
  `load` and `worksteal` schedulers (the default for sharded test legs and
  coverage shards). Under `loadscope` (the `docs-check` job and the focused
  compatibility legs) xdist cannot reschedule a test, so a crash fails the test
  without a rerun, and a quarantined test that crashes is not held.
- A coverage shard fails after any crashed worker, even when its test passes
  on the rerun, because that worker's coverage data is lost.
- The rerun's lines count in the worker's own coverage data, so lines only the
  failed attempt ran stay counted.
- `flake-stress` never reruns: its job is to expose flakiness.
- The rerun gets no extra time: it counts against the same step or job
  `timeout-minutes` as the first run.

## Flake ledger

A green rerun or a quarantine hides a flake from the PR that hit it, so
`.github/scripts/ci_flake_ledger.py` collects these hits across runs. The
`.github/actions/publish-pytest-evidence` action uploads a `flaky-<label>`
artifact, a copy of `junit.xml`, only when that report holds a `flakyFailure`,
`flakyError`, `quarantinedFailure`, or `quarantinedError`. The script downloads
only those artifacts, from the completed `Tests` runs created in the window, and
rebuilds the ledger on every call without storing anything.

```bash
PYTHONPATH=src python .github/scripts/ci_flake_ledger.py [--days N] [--json]
```

- Run it from a checkout, with `gh` signed in; the window is 7 days unless
  `--days` says otherwise.
- A hit is one test ID in one workflow run: several jobs or attempts of that run
  count once. A test ID with 2 or more hits in the window is a filing candidate.
- The script also reports which test IDs meet the
  [quarantine bar](#quarantine-of-flaky-tests). It reads the open `flaky` issues
  for this, and only hits inside the window count.
- A test whose module no longer exists in the checkout is listed by its JUnit
  name, `<classname>::<name>`.
- The default output is readable text. `--json` prints only a document with
  `window`, `min_hits`, `runs_read`, `ledger` (each `test_id` with its `hits`:
  run ID and URL, date, branch, jobs, first line of the failure message),
  `candidates`, which add a draft issue `title` and `body`, `quarantine_bar`,
  and `quarantine` (`test_id`, the owner `issue` number or null, `reasons`).
- It exits 1 with no ledger, naming the run or the listing (runs or issues),
  when the API cannot be read in full, a `flaky-*` artifact is expired or
  unreadable, or a job ran its tests but its evidence upload failed or was
  cancelled. A job that published nothing because its pytest step failed or
  timed out counts as having no hit.
- In-progress runs are not read. Runs of a commit without the `flaky-<label>`
  upload carry no marker, so their hits are not counted.
- No workflow here runs the script or files issues. The external issue pipeline
  runs it and files or comments on `flaky` issues as in
  [Flaky-test issues](../../docs/internals/agents/issue-tracker.md#flaky-test-issues).

## Quarantine of flaky tests

A repeat flaky test can be quarantined so that it stops blocking unrelated PRs.
It is not skipped: it runs in every job that selects it, and it stays visible
until its issue is fixed.

- In the jobs that [rerun](#rerun-of-failed-tests), a quarantined test that
  fails again on its rerun, or skips on it, does not fail the job. The log,
  the step summary, and a warning annotation name the test ID and owner issue,
  and `junit.xml` records `quarantinedFailure` or `quarantinedError`, which the
  [flake ledger](#flake-ledger) counts as a hit.
- The job still fails when the test was not rerun (a collection error, or a
  crash under `loadscope`), and a coverage shard still fails after a crashed
  worker.
- `flake-stress` does not apply the quarantine, so a PR that adds or modifies
  the test's module must pass it there.
- The registry is `tests/flaky_quarantine.py`. Each entry is the exact pytest
  node ID, parameter case included, and the number of its owner issue: the open
  [`flaky` issue](../../docs/internals/agents/issue-tracker.md#flaky-test-issues)
  whose title names that ID.
- Add an entry only for a test ID the flake ledger reports as meeting the
  quarantine bar: at least 3 hits within 7 days, or a hit from a run created
  after its open `flaky` issue was opened. Adding one is a reviewed PR; no
  workflow does it.
- The `lint` job runs `.github/scripts/ci_flaky_quarantine.py`. It fails an
  entry with no owner issue, with a test ID pytest does not collect, or listed
  twice, and one whose owner issue is closed, is a PR, lacks the `flaky` label,
  or has a title that does not name the test ID. The PR that fixes the test must
  remove its entry, or later `lint` runs fail once the issue closes.

## Test time budgets

A test waits on real time in two ways, and both come from
`tests/time_budget.py`:

- A deadline the test asserts on names its own base budget and scales it:
  for example `scaled(5)`.
- A wait that only stops a hang uses the hang guard, `hang_guard_s()`: 30 s
  times the factor, rounded up to whole seconds. `SUBPROCESS_TIMEOUT_S` in
  `tests/subprocess_budget.py` is that value.

The factor is `BOOLEY_TEST_TIME_SCALE`. Unset means 1; a value that is not a
positive finite number fails the pytest session at startup. The Windows legs
of every pytest job (the test job, flake-stress, and the weekly full matrix)
set 2 and run `--timeout=120`. Measured on 2026-11-16, when the Windows timing
model still covered the whole suite, the Windows to Linux time ratio across the
161 tests both models contained had median 1.06, 90th percentile 1.55, and 95th
percentile 2.12, so a factor of 2 covers the usual Windows tail. Ubuntu legs
keep factor 1 and `--timeout=60`.

The Windows legs also pass `--timeout-headroom-warn=0.5`: a passing test that
uses more than half its per-test timeout is reported in the step log, as a
warning annotation, and in `junit.xml`, and still passes. It only warns so that
runner noise does not fail unrelated pull requests; the per-test timeout is the
hard limit.

The per-test limit must stay at least twice the hang guard, and at least 60 s:
after a guard expires the helper still kills the process tree and drains its
pipes, which takes up to about 32 s more on Windows, so the rule is sized for
the Windows factor 2. `tests/conftest.py`
refuses a session whose `--timeout` is positive and below that minimum, and
raises the default limit (120 s) to the minimum when a factor above 2 would
otherwise push the minimum past it. The check does not cover
`@pytest.mark.timeout(N)` markers, which size one test explicitly.

The step limit of `Run duration-balanced shard` is 15 minutes, 1.3 times the
slowest Ubuntu 3.11 shard step rounded up to a whole minute. Under the Linux
timing model built on 2026-12-01, that step took 11.2 minutes (673 s) at worst
in `Tests` runs 46577123543 and 46578790064 (2026-12-01). Their slowest Windows
shard step, which shares the limit, took 9.9 minutes (595 s). The limit equals
the coverage shards' limit. The 12-minute limit of the focused compatibility
step stays: it is not a shard, and its slowest run among the 47 latest `Tests`
runs of 2026-11-15 to 2026-11-16 took 1.15 minutes. To re-derive, take recent
nightly or dispatched sharded `Tests` runs, read each job's step times from
`gh api 'repos/{owner}/{repo}/actions/runs/<id>/jobs?per_page=100'`, and take
1.3 times the largest Ubuntu `completed_at - started_at` of
`Run duration-balanced shard`, rounded up to a whole minute. The Windows shard
legs share the limit: use that value for both only when it is also at least 1.3
times their slowest step in the same runs. Otherwise set it for Linux alone with
a `runner.os` expression and keep the Windows value.

## Performance telemetry

The `ci-metrics` job runs after `ci-required` and records queue time, runner
time, and elapsed time to the job summary and a JSON artifact. A performance
claim about CI needs at least 20 ordinary code-changing runs and includes queue
time, not job runtime alone, because hosted runners are shared and a single
run's timing varies widely.

## RISC-V image lane

The `riscv-image` job builds and checks the RISC-V
[Sandbox Image](../../docs/GLOSSARY.md#using-booley). It is selected only by its
own inputs (`.github/scripts/picorv32_ci_inputs.py`, any Dockerfile or image
data change). A `main` push never selects it, because its queue candidate
already ran it.

The toolchain lives in a `riscv-tooling` stage published by
`riscv-tooling-publish.yml` and reused by key
([ADR 0070](../../docs/adr/0070-reuse-riscv-tooling-from-a-published-tooling-stage.md);
mechanics in `.github/scripts/riscv_tooling.py`). The key hashes the stage's
exact text, so any edit inside the stage, a comment included, mints a new key.
Repeated `local-compat-fallback` records for one key mean the published image
has drifted from the runtime base: republish it by editing the stage.

## nextpnr parity corpus

`tests/ecp5_corpus/` holds open-source ECP5 and iCE40 projects, their Booley
Targets and their native builds (`native.sh`) with the stored nextpnr reports.
The weekly `Scheduled deep tests` workflow builds each project in the Sandbox
Image with this checkout's `fpga` Flow (`.github/scripts/ecp5_corpus.py`) and
compares the two reports. `corpus.toml` records each project's device family and
each source's commit and license.

A native build differs from the upstream commands in two ways that make it
comparable. It passes `--seed 1`, the seed Booley fixes (ADR 0115), and it
names sources by the relative paths the Flow uses, because Yosys mapping
depends on those paths.

An `exact` project's report must equal its golden. A `band` project, whose
native build passes Yosys options Booley does not pass, may differ by 2 % in
each resource count and 10 % in each clock's Fmax: changing only the placer
seed moves the Fmax of the `servant` project by up to 9.7 %. In both, the tool
versions must equal the golden's.

A mismatch prints a diff of the tool versions, resource counts and clocks; when
a build fails, the diff ends in `no report` and the build's last output lines
follow. The job's `ecp5-corpus-evidence` artifact holds the reports and, as
`report.diff`, the diff of the whole reports. After a Yosys or nextpnr update,
or a renamed Target or core, refresh the goldens with an image of this checkout
and commit them. Add project names after the options to refresh only those:

```console
python3 .github/scripts/ecp5_corpus.py --image booley-sandbox:latest --refresh
```

## Security scans

The `Security scans` workflow (`security-scans.yml`) runs weekly and on
`workflow_dispatch`. It holds the checks whose result changes with no repository
change, each scan in its own jobs. A job that runs a scanner holds no write
token, and only the upload jobs have `security-events: write`.

The Sandbox Image scan resolves the `latest` tag of each published
[Sandbox Image](../../docs/GLOSSARY.md#using-booley) flavor to a digest and
scans that digest with Trivy for known vulnerabilities. Read the results in two
places:

- The run's job summary counts findings by severity for each flavor. It names no
  vulnerability, because run pages are public.
- Security → Code scanning lists the findings to people with write access:
  filter by tool `Trivy`. The API for an alert's instances gives each one's
  `category`, `sandbox-image-standard` or `sandbox-image-riscv`. The SARIF (the
  result file that feeds code scanning) passes between jobs as a public artifact
  kept for one day.

Of the findings, only a High or Critical one with a fix fails its flavor.
Unfixed findings are uploaded but do not fail it. An image that cannot be
resolved or scanned also fails the run, and the error names it.

To accept a finding, add it to `.github/ci/trivyignore` with a reason and an
expiry date, in the format that file's header shows. Until that date the scan
leaves that ID out of the counts, the verdict, and the upload, for every package
of both images, so the reason must hold for all of them. The file is public, so
give public facts only. Report an exploitable finding privately, as
[SECURITY.md](../../SECURITY.md) describes, never in an issue or pull request.

Renovate updates the Trivy pin in its `ci-tooling` group, and
`pin_checksums.py` rewrites the download's checksum.

The `rust-advisories` job runs `cargo-deny check advisories` on both B-Wave
lockfiles against `.github/ci/deny.toml`. A vulnerability, or an unmaintained,
unsound, or yanked crate, that the file does not ignore fails the run, as does
a check that cannot finish. The job summary counts findings by kind and names no
advisory or crate, because run pages are public. To see them, run the [local
command](#rust-dependency-policy) with `advisories`. No merge waits for this
job. Renovate updates the cargo-deny pin, in
`.github/actions/install-cargo-deny`, the same way as the Trivy pin.

The `workflow-audit` job runs zizmor over the workflows and composite actions
with its online audits, which the
[offline check in `lint`](#workflow-lint-zizmor) skips. It is advisory: findings
do not fail the run. They appear in Security → Code scanning under tool
`zizmor`, category `zizmor`. The job runs only on `main`.
Its SARIF passes to the upload job as a public artifact kept for one day.

## Workflow lint (zizmor)

The `lint` job in `test.yml` runs zizmor offline over `.github/workflows` and
`.github/actions`. Any unsuppressed finding fails `lint`, and so `ci-required`.
To run the same check, use the release pinned in
`.github/actions/install-zizmor`, from the repository root:

```bash
zizmor --offline --no-config --strict-collection .github/workflows .github/actions
```

Fix a finding by following the audit's link in the output, and keep the
workflow's behavior. To accept one instead, put this comment on the line zizmor
reports:

```yaml
# zizmor: ignore[<rule>] <reason>
```

- Name one rule and give a reason. The file is public, so give public facts
  only.
- For `template-injection` in a `run` block, put the comment on the `run:` line,
  after `|` or `>-`. Inside a folded block it would comment out the rest of the
  command.
- That comment covers the whole block, so check it again when you edit the step.
- `lint` passes `--no-config`: a zizmor configuration file has no effect.

Report an exploitable finding privately, as
[SECURITY.md](../../SECURITY.md) describes, never in an issue or pull request.

A new zizmor release can flag code already on `main`, and the output of `lint`
is public. So Renovate opens a zizmor update only after approval on the
Dependency Dashboard. Before you approve it, run the new release over `main`
locally and report any exploitable finding privately. `pin_checksums.py`
rewrites the download's checksum.

## Rust dependency policy

The `cargo-deny` job in `test.yml` checks the bans, licenses, and sources of
`crates/bwave/Cargo.lock` and `crates/bwave/fuzz/Cargo.lock` against
`.github/ci/deny.toml`. It runs when the Rust tests run or the policy file
changes, and `ci-required` fails with it. Duplicate versions of a crate only
warn.

Change the policy in `.github/ci/deny.toml`:

- **License:** add the SPDX ID to `licenses.allow` with a comment saying why it
  is compatible with Apache-2.0. For a license that one crate needs, add a
  `licenses.exceptions` entry with the reason in a comment above it.
- **Source:** only crates.io is allowed. Add a registry to
  `sources.allow-registry`, or a Git repository to `sources.allow-git`, with the
  reason in a comment.
- **Advisory ignore:** add `{ id = "RUSTSEC-YYYY-NNNN", reason = "..." }` to
  `advisories.ignore`. For a yanked crate, which has no advisory ID, add
  `{ crate = "name@version", reason = "..." }`. The file is public, so give
  public facts only. Report an exploitable finding privately, as
  [SECURITY.md](../../SECURITY.md) describes, never in an issue or pull request.

To run a check locally with cargo-deny installed, from the repository root:

```bash
cargo-deny --locked --manifest-path crates/bwave/Cargo.toml \
  --config .github/ci/deny.toml check bans licenses sources
```

Use `crates/bwave/fuzz/Cargo.toml` for the fuzz lockfile.

## Dependency constraints

`.github/ci/constraints.txt` pins every package the project and its extras can
install; regenerate it with the command in its header, and see
`.github/scripts/ci_constraints.py` for what the check catches. These installs
stay outside `constraints.txt` on purpose: pip, `uv` itself (pinned in
`.github/ci/requirements-uv.txt`; project installs run through `uv` still pass
`-c .github/ci/constraints.txt`), built-wheel installs (`publish.yml`,
`docker-publish.yml`, `isolated_host_install_smoke.py`), and image Dockerfile
installs. They verify what users get.

Builds of Booley's distributions take their tools only from hashes:
`.github/ci/requirements-build.lock` locks build, twine, and the setuptools
build backend with every dependency and its hashes, so a wrong cache or index
entry fails the install. The `packaging-tools` action
(`.github/actions/packaging-tools`) downloads it into a wheelhouse and installs
build and twine into their own environment; each `python -m build` and sdist
`pip wheel` runs with `PIP_NO_INDEX=1` and `PIP_FIND_LINKS` set to that
wheelhouse, so the isolated build environment installs only verified wheels.
Edit `requirements-build.txt`, then regenerate the lock with the command in its
header. A security fix in a dependency only the lock pins gets no Renovate PR:
add `--upgrade-package <name>` to that command. Editable and checkout installs
and `build.sh` still build with a setuptools fetched by pip; they produce no
release artifact.

## pip cache

Every `actions/setup-python` step with `cache: pip` has `id: setup-python` and
is followed by a `Drop pip cache restored from an older dependency set` step.
On a miss, setup-python restores the newest entry for the same OS and Python
patch version by key prefix, and pip never prunes, so without the purge each new
entry would carry every older wheel forward. Windows Python 3.11 is frozen at
3.11.9, so its prefix never resets: unpurged, its entries reached 2 GB each
against about 180 MB fresh and pushed other caches out of the repository's 50 GB
limit. `test_pip_caches_start_empty_after_a_prefix_restore` in
`tests/ci/test_ci_requirements.py` requires the step. Jobs that install with
`uv` place `UV_CACHE_DIR` in a `uv/` subfolder inside pip's cache directory so
`actions/setup-python` caches both together, and remove `UV_CACHE_DIR` on a
cache miss alongside the pip purge.

## Release jobs restore no cache

Jobs in `publish.yml` and `docker-publish.yml` build and push release
artifacts, so they restore no Actions cache: no setup-python `cache:`, no
`rust-cache`, no `actions/cache`, and no Docker `cache-from`. A tag run can
restore entries that another run saved, and these jobs would build from them
unchecked. Each build starts cold instead; BWave and the image's small
substrate and wheel layers rebuild in minutes. The one exception is the
candidate stable-base build in `docker-publish.yml`, which runs only on a
dispatch and is never promoted. `tests/ci/test_release_cache_isolation.py`
enforces this.
