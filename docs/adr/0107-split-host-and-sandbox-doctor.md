# Give host readiness its own read-only Doctor command

Status: accepted (2026-12-09)

Decided in [#7129](https://github.com/boldaxolotl/booley/issues/7129), part of
[#6761](https://github.com/boldaxolotl/booley/issues/6761).

`booley doctor` ran on both sides of the container boundary. On the host it
also started the Sandbox and recorded health results. Host-only commands other
than `booley bootstrap` refuse to run from an installation that is not the
canonical one, and `booley bootstrap --check-only` covers only Host Bootstrap,
not a Project or its Sandbox setup. Diagnosing those needs a command that
changes nothing.

## Decision

- **`booley host doctor` owns host readiness.** It runs only on the host (a
  container that declares itself a Booley host counts) and refuses in a
  Sandbox.
- **It reports what other commands refuse on.** It skips the
  canonical-installation check and reports the installation as a finding, and it
  has Doctor's exemptions for an unsupported layout, retired configuration and
  an invalid `[features]` table. No other host-only command gains these.
- **It is read-only.** It starts no Sandbox, builds, pulls or removes no
  image, and records no Doctor stamp or deep result. The only containers it
  runs are short-lived probes of a Sandbox Image that is already present. It
  may query Booley UI inside a Sandbox that is already running.
- **No deep checks.** They run Booley Flows, which run only in the Sandbox.
- **One report policy.** Both commands share the reporter, output modes,
  counts, exit code and waiver IDs. Each command composes its own check list
  from shared producers, and the host command does not import `booley doctor`'s
  module.
- **`booley doctor` runs only in the Sandbox.** On the host, including a
  container that declares itself a Booley host, it refuses before any check
  runs and names `booley session enter -- booley doctor`.

## Considered Options

- **A `--host` flag on `booley doctor`.** Rejected: where the command may run
  and whether it passes the installation check would hinge on a flag.
- **Keep one command for both sides.** Rejected: it cannot be read-only and
  still start the Sandbox for its Flow dry-runs.

## Consequences

- Release host validation runs `booley host doctor`.
- A check added to host Doctor must leave no host, Docker or Project state
  behind.
