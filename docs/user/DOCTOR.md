# Doctor

Doctor checks that Booley's setup works in your Project: the
configuration, Targets and `.core` files, the Sandbox and its image, the
EDA tools, and the agent's access to its model provider. Run it after setup,
after updating Booley, and whenever a Flow or the agent stops working.

Doctor checks the machinery, not your design. A simulation that runs and
reports a failing test is healthy machinery; the Flows judge the design.

## Run Doctor

Doctor has one command for each side of the Sandbox:

- **`booley host doctor`** in a host terminal; see
  [Check the host only](#check-the-host-only).
- **`booley doctor`** in a [container terminal](USAGE.md#read-this-first) (a
  Booley UI thread's terminal, or `booley session enter -- booley doctor` on
  the host): the configuration, the tools, the MCP server, Booley UI, the
  [Dashboard](USAGE.md#the-dashboard), and agent setup inside
  the Sandbox. Typed in a host terminal, `booley doctor` stops and prints the
  `booley session enter -- booley doctor` form instead. It fails when no Agent
  CLI is usable or a `[models]` entry's CLI is not, and warns for the rest; see
  [Pinning what bills](CONFIG.md#pinning-what-bills-agent-auth).

Run plain `booley doctor` in the Sandbox for everyday checks. It checks
configuration and prepares each Flow without running a simulation, lint, or
synthesis.

Run `booley doctor --deep` in the Sandbox, on the main checkout, when Doctor
says deep validation is due (see [Deep checks](#deep-checks)). It runs real
short simulations, lints, and syntheses and, when the Project uses the FPGA
Flow, an FPGA implementation. It can take minutes or tens of minutes, and longer
with an FPGA implementation.

Only a run in the Project's main checkout (your Project folder) updates the
saved health records. A run in a linked worktree, such as a Booley UI thread's,
prints its findings but doesn't update them.

| Option | Effect |
|---|---|
| `--concise` | Hide passed checks |
| `--verbose`, `-v` | Show extra detail, including waivers that matched no warning |
| `--deep` | Also run the real EDA checks described under [Deep checks](#deep-checks) |
| `--skip-agent-checks` | With `--deep`, skip the agent credential check and the model-provider probes |
| `-C PATH`, `--project PATH` | Check the Project at `PATH` instead of the one containing the current directory |

### Check the host only

Run `booley host doctor` in a host terminal, inside your Project, to check the
host without changing anything: the Booley install, Docker, the Project
configuration, the Sandbox Image, the Sandbox's setup, the credential setup of
each Agent CLI, and Booley UI's relay. The credential checks flag a stored
credential others can read, a missing API key, and `[agent] auth` set to
`visitor`. They note `BOOLEY_GATEWAY_MODEL` or
`BOOLEY_GATEWAY_EFFORT` set on the host, where neither applies. It
never starts the Sandbox and saves no health record. It also runs before
`booley bootstrap` and reports a missing or mismatched install.

Results, [waivers](#doctor-waivers-doctor-waiverstoml), and the exit code work
as [below](#read-the-result). It takes `--concise`, `--verbose`, and `-C PATH`,
and has no `--deep`.

## Read the result

Each line starts with a glyph:

| Glyph | Meaning |
|---|---|
| `✓` | Passed |
| `!` | Warning: something is wrong or at risk; fix it or [waive it](#doctor-waivers-doctor-waiverstoml) |
| `✗` | Failure: that part of Booley won't work until it is fixed |
| `~` | Waived warning, shown with the reason from your waiver |
| `·` | Note or skipped check; read it, usually no action needed |

A problem line is followed by a `→` line with the suggested fix. Warnings
also print an ID such as `flow.fail-path-unvalidated:lint`; you need it only to
write a waiver. The **Summary** at the end lists every open failure and warning.

The exit code is 1 when anything failed and 0 otherwise, so a run with only
warnings still exits 0. Setup is clean only when there are no `✗` and no `!`
lines.

## Fix problems

Type `/booley-heal` in a Claude Code or Codex chat. The agent reads the Doctor
output, fixes what it can inside the Sandbox, and re-runs Doctor until it is
clean. Steps only you can take, such as installing something on the host or
renewing a license, it hands to you with exact instructions. It asks before it
waives a warning, and it doesn't change your RTL or testbench unless you ask it
to.

To fix a problem yourself, follow the `→` hint under it.

### Symlinked `.booley` directory

| Check ID | Level | Meaning and fix |
|---|---|---|
| `project.booley-dir-link` | `✗` | `.booley` at the Project Root is a symlink, so Doctor stops immediately. On the host, remove the link, move its target to `.booley` at the Project Root, rerun `booley init`, then recreate a running Sandbox. |

### Sandbox egress

In a Sandbox that reaches the network through an egress proxy, Doctor
connects to the proxy and tries a few public addresses directly. Neither
`sandbox.egress-proxy` nor `sandbox.direct-egress` can be waived.

| Check ID | Level | Meaning and fix |
|---|---|---|
| `sandbox.egress-proxy` | `✗` | The proxy doesn't answer, so the agent can't reach its model provider. Start the proxy; for a Booley-issued Sandbox, run `booley bootstrap` on the host. |
| `sandbox.direct-egress` | `✗` | A direct connection to a public address got out or was not shown to be blocked, so the Sandbox may bypass the proxy. Make the Sandbox drop direct egress, or opt out of the proxy with `booley bootstrap --egress unproxied` (see [Host configuration](SANDBOX.md#host-configuration-configtoml)); a hand-written spec declares `BOOLEY_EGRESS=unproxied` instead. |
| `sandbox.unproxied` | `!` | The Sandbox declares `BOOLEY_EGRESS=unproxied`, so Booley's proxy doesn't mediate its egress (an Unproxied Sandbox). Waive it when that is intended; see the example under [Doctor waivers](#doctor-waivers-doctor-waiverstoml). |

## Automatic checks

Booley runs plain Doctor in the background when the Sandbox starts, if the
last result is older than 7 days (1 day if it found problems) or older than a
change to the Project's configuration or the Booley version.

It never blocks work. New problems show up in the output of
`booley session up` and at the top of the next Flow result the agent
receives. The full output of the last saved run is in
`.booley/common/runtime/doctor/last.log`.

## Deep checks

`booley doctor --deep` adds checks that run real tools:

- one short, paid call on the first usable Agent CLI offered by the Sandbox
  (Claude Code before Codex) and one on each model a Specialist runs on, which
  proves the credentials work in this Sandbox. A model the provider refuses
  fails Doctor and names the `[models]` entry to change, instead of failing a
  run later. `--skip-agent-checks` skips these calls;
- a short simulation, lint, and ASIC synthesis, and an FPGA implementation when
  the Project uses the FPGA Flow, on each Target marked for Doctor (see
  [Marking Targets for Doctor](TARGETS.md#marking-targets-for-doctor)). An FPGA
  implementation runs for as long as the [FPGA Flow](FLOW-FPGA.md)'s time limit
  allows;
- the simulation and lint [self-tests](#self-test-fixtures).

### When deep checks are due

Plain Doctor and `booley session up` each print one line about deep checks:

- **current**: the last recorded deep run qualified, on this Booley version and
  this Sandbox Image. It doesn't expire with time, and editing configuration,
  RTL, or tests doesn't change it; plain Doctor and your Flow runs cover those.
- **due**: the last recorded deep run didn't qualify, or Booley was updated or
  the Sandbox Image replaced since. The line says why.

A deep run qualifies when it runs in the Sandbox, in the Project's main
checkout, without `--skip-agent-checks`, every check that applies actually ran,
and it reports no failures and no warnings except `upgrade.review-pending`. A
waived warning doesn't count as a check that ran.

Doctor never starts deep checks on its own, and a due status doesn't count as a
warning.

## Self-test fixtures

A check that never fails proves nothing. With self-test fixtures,
`booley doctor --deep` runs simulation and lint on a known-bad input as well as
a good one, and fails if the bad input passes. Without them, Doctor warns
`flow.fail-path-unvalidated`.

Ask the agent to add them; Project Setup normally does. They put deliberately
broken files under `.booley/config/selftest/` and in a lint Target that
`booley targets` hides. Only deep Doctor uses them.

For simulation, every file under `.booley/config/selftest/sim/bad-overlay/`
must replace an existing staged file in the Target's FuseSoC build tree; an
unmatched overlay path fails staging and names the unmatched path.

- A `.core` file entry with `copyto` (such as the greenfield scaffold's
  `copyto: <top>.sv`, or `copyto` firmware and vectors) lives at that `copyto`
  relative path (for example, `<top>.sv`).
- A `.core` file entry without `copyto` (typical for non-scaffold cores) lives
  at `src/<sanitized_core>/<path>`, where `<path>` is relative to the `.core`
  file's directory and FuseSoC normalizes `name:` to
  `vendor:library:name:version` (defaulting an omitted version to `0`) before
  stripping leading colons and replacing remaining colons with `_` (preserving
  interior empty components): `acme:ip:demo:1.0` maps to
  `src/acme_ip_demo_1.0/rtl/top.sv`, `acme:ip:demo` maps to
  `src/acme_ip_demo_0/rtl/top.sv`, `acme::demo:1.0` maps to
  `src/acme__demo_1.0/rtl/top.sv`, and `::my_ip:0` maps to
  `src/my_ip_0/rtl/top.sv`.

Without them, deep checks can't become current, even if you waive the warning.

## Upgrade review

After a Booley update, Doctor warns `upgrade.review-pending` until someone
checks what the new release changes for this Project. Type `/booley-heal` in a
Claude Code or Codex chat. The agent reads the release notes since your last
reviewed version, applies the changes the Project needs, verifies them with
Doctor, and marks the review done. It asks you to run any step it can't reach.

## Doctor waivers (`doctor-waivers.toml`)

Some warnings describe a deliberate choice, such as a Flow with no known-bad
self-test fixture yet. Record that choice in
`.booley/config/doctor-waivers.toml`. Waived warnings still show, marked `~`
with your reason, but don't count as problems. Failures can't be waived.

Copy the `check` and `subject` from the warning's ID: in
`flow.fail-path-unvalidated:lint`, the check is `flow.fail-path-unvalidated`
and the subject is `lint`.

```toml
version = 1

[[waiver]]
check = "flow.fail-path-unvalidated"
subject = "lint"
reason = "The lint fail path was proven by hand; the self-test fixture lands next sprint."
expires = 2026-12-01

[[waiver]]
check = "sandbox.unproxied"
reason = "This Sandbox runs on a network that has no Booley egress proxy."
permanent = true
```

| Key | Rule |
|---|---|
| `version` | Must be the integer `1` |
| `check` | Required; the part of the ID before the colon |
| `subject` | Optional; must match exactly. Leave it out to waive the check for every subject |
| `reason` | Required; shown next to the waived warning |
| `expires` | A date (`YYYY-MM-DD`); the waiver applies through that day |
| `permanent` | `true` for a waiver that never expires |

Each waiver needs exactly one of `expires` or `permanent = true`. Prefer
`expires` for temporary limits. An expired waiver stops matching and Doctor
notes it. `booley doctor --verbose` notes waivers that matched no warning, so
you can delete them.

If the file has a typo, an unknown key, or two waivers for the same check and
subject, Doctor fails instead of guessing what you meant.

If Doctor gets something wrong, report it with the `booley-feedback` skill; see
[Troubleshooting](TROUBLESHOOTING.md).
