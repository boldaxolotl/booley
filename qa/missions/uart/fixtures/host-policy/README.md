# Host policy inputs

Recipes for the uart mission's `host-policy` area: how to apply each TOML
fixture in this directory and what to observe. Parser and adapter tests
validate these fixtures, but only real CLI evidence counts for the mission.

## Isolation

Use only a disposable native QA user and a dedicated Docker daemon: host policy
applies to every Project on that daemon. Never replace the Human Maintainer's
real policy. For each case, copy the named TOML bytes to a new case directory's
`xdg/booley/config.toml`, then run the installed `booley session up` from the
declared disposable Project with `XDG_CONFIG_HOME` pointing at that case's
`xdg` directory. For the defaults case, leave the file absent and capture its
absence before and after.

List the case directories and sessions in `resources.md`. Stop the run-owned
sessions and reconcile the Docker inventory before deleting case directories.
Keep failed attempts and restoration artifacts separately under `evidence/`.

## Single-field cases

- `idle.toml` sets a 30-second idle limit; save the Sandbox identity and its
  actual expiry.
- `cap.toml` allows one Sandbox; open a second declared Project on the same
  isolated daemon and verify the global cap.
- `egress.toml` permits one additional named host. Serve a controlled endpoint
  under that exact name in the run's DNS fixture, and use a second, unlisted
  name for the same endpoint for the deny check. The reserved example hostname
  is a fixture identity, not an Internet service.

A parser-only check cannot establish Sandbox, session-cap or egress behavior.

## Invalid files and recovery

For each `invalid-*.toml`, save a copy of the file, the Docker inventory and
the Project manifest, then run the public Bootstrap command. Require the named
policy rejection, identical file bytes and no Bootstrap mutation. Copy
`recovery.toml` over the case-owned file, repeat the same command and require
fresh success.

## Migration cases

Run `legacy.toml` and `both-tables.toml` as separate case users. From an
initialized disposable Project, run `booley init --check-only` and
`booley host doctor --concise` with the case's `XDG_CONFIG_HOME`.
Capture the actual output and exit codes, and compare the host config bytes
before and after both commands.

- `legacy.toml`: both commands show the deprecation warning and the exact
  `[sandbox]` replacement, preserving 600 seconds, two Sandboxes and the named
  egress host. Replace the case-owned legacy table with the printed
  replacement; repeat both commands and require the host-table warning to
  disappear.
- `both-tables.toml`: both commands say `[interactive]` is ignored. The
  effective cap is one, the timeout is the default 7200 seconds, and there is
  no additional egress hostname: legacy fields are not merged. Verify the cap
  and the denied extra egress with the same runtime checks as the single-field
  cases.
- Put `max_sessions = 2` under the Project's `booley.toml [sandbox]`, keeping
  its valid image and memory settings. Init must reject it before changing the
  Project; Doctor must name the host config as the destination. Restore the
  Project fixture and repeat successfully. Save the unchanged Project bytes and
  inventory evidence.

## Unproxied Sandbox

Run these steps on the disposable `XDG_CONFIG_HOME` and dedicated Docker daemon:

1. **Conflict via CLI switch:** copy `egress.toml` (non-empty
   `egress_allowlist`) to the case `config.toml`. Run
   `booley bootstrap --egress unproxied --check-only` and
   `booley bootstrap --egress unproxied`. Require exit 2 naming the
   `egress_allowlist` conflict, identical `config.toml` bytes, and no Bootstrap
   mutation.
2. **Preview and switch to `unproxied`:** in a clean case directory with no
   Sandbox running on the dedicated daemon (so retiring container `booley-proxy`
   and network `booley-egress-v2` converges cleanly), run
   `booley bootstrap --egress unproxied --check-only`. Require exit 1, pending
   output naming `egress = "unproxied"`, and no file created or modified. Then
   run `booley bootstrap --egress unproxied` and require exit 0,
   `[sandbox] egress = "unproxied"` written to `config.toml`, container
   `booley-proxy` and network `booley-egress-v2` absent in the Docker inventory
   while `booley-reaper` remains, and a repeat
   `booley bootstrap --egress unproxied --check-only` reporting current
   (exit 0).
3. **In-Sandbox `sandbox.unproxied` WARN and waiver:** start or refresh the
   disposable Project's Sandbox (`booley session refresh` if already seeded
   under `proxy`, or `booley init` and `booley session up`). Confirm it runs on
   `booley-unproxied-v1` with `BOOLEY_EGRESS=unproxied` and no Booley-forced
   proxy variables, then run `booley session enter -- booley doctor`. Require
   the waivable WARN `sandbox.unproxied` (`!`). Add
   `.booley/config/doctor-waivers.toml` with top-level `version = 1` and a
   `[[waiver]]` entry (`check = "sandbox.unproxied"`, `reason`, and either a
   TOML date `expires` or `permanent = true`), rerun
   `booley session enter -- booley doctor`, and confirm `sandbox.unproxied` is
   waived (`~`) with the reason shown and no unwaived `sandbox.unproxied`
   warning remains. Remove the temporary `.booley/config/doctor-waivers.toml`
   afterwards.
4. **Switch back to `proxy` and `booley host doctor` mode-mismatch warning:**
   with that Unproxied Sandbox still running, run
   `booley bootstrap --egress proxy --check-only` (require exit 1, pending
   preview, unchanged `config.toml` bytes), then run
   `booley bootstrap --egress proxy` (require exit 0, `egress = "proxy"`
   recorded, container `booley-proxy` and network `booley-egress-v2` restored in
   the Docker inventory, and a warning naming the still-running `unproxied`
   Sandbox with its recreate command). Before recreating it, run
   `booley host doctor` in the disposable Project and require WARN
   `host.sandbox-egress-mismatch` naming the running Sandbox and its recreate
   command. Run `booley session refresh`, confirm `booley host doctor` clears
   `host.sandbox-egress-mismatch`, and confirm
   `booley session enter -- booley doctor` reports `proxy` egress with no
   `sandbox.unproxied` warning. Stop the Sandbox (`booley session down`) before
   case cleanup.
