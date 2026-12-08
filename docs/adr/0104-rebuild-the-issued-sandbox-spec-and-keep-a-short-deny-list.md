# Rebuild the issued Sandbox spec and keep a short deny list

Status: accepted (2026-12-08). Decided in
[#3641](https://github.com/boldaxolotl/booley/issues/3641).

## Context

Sandbox Issuance seals one exact Sandbox spec: the host stores it in its
private store with its digest, and the Sandbox cannot write either. Before a
Sandbox starts, Booley checks the stored spec again. A check that repeats the
whole spec shape field by field, apart from the code that builds the spec,
writes every Sandbox feature twice, and the two copies must change together.

A spec whose digest matches the stored one was built by the generator of this
Booley build. A shape check on it can only catch a generator bug. Such a bug
matters because the Developer Agent can trigger it: Project configuration that
the agent can edit inside the Sandbox, such as `[sandbox]` mask paths, host
skill mounts, and memory limits, feeds the generator. A generator bug that
turns such input into extra authority survives the digest match.

## Decision

After the stored spec matches its digest, Booley validates it in three parts.

1. **Current host authority.** The spec still agrees with the host as it is
   now: the image identity, the EDA grants, the bind sources (ownership,
   symlinks, overlap, and physical separation of the host's private store
   from every writable bind), the Booley Directory source, and the host's
   egress mode.
2. **Rebuild and compare.** Booley rebuilds the spec with the same generator
   from the current host and Project configuration and compares the result
   with the stored spec. A difference means the Project configuration
   changed since issuance, so the host issues the rebuilt spec in place of
   the stored one and starts the Sandbox from it. This replaces the
   field-by-field checks of environment, labels, lifecycle commands, and
   credential forwarding.
3. **A short deny list.** A few invariants hold for every Sandbox, whatever
   the configuration. They are checked on their own, so a generator bug that
   both the issued and the rebuilt spec share is still refused:
   - the fixed hardening: all capabilities dropped, no new privileges, an
     init process, the process limit, the `agent` user, and only the egress
     or the unproxied network;
   - forbidden mount targets, and the rule that protected binds are read-only;
   - no Host MCP endpoint and no forwarded environment key beyond the
     credential keys the Agent CLI policies allow.

The deny list stays short: an invariant joins it only when a Project setting
the Developer Agent can edit could break it through a generator bug.

## Rejected alternatives

- **Keep the independent field-by-field validator** as a second opinion on
  the generator. It doubled the cost of every Sandbox feature. It is also not
  the weakest part of the boundary: `docs/user/SANDBOX.md` documents an open
  escape through shared Git metadata
  ([#1529](https://github.com/boldaxolotl/booley/issues/1529)).
- **Trust the digest alone.** A generator bug reachable from agent-editable
  Project configuration would pass unchecked.

## Consequences

- A new Sandbox feature changes the generator only, unless it adds an
  invariant to the deny list.
- The rebuild needs the generator's inputs at validation time, so the
  validation path reads current Project configuration.
- A Project configuration change, such as a new memory limit or mask path,
  takes effect at the next Sandbox start without a manual re-issue. The
  re-issued spec passes the same host checks and deny list as any other, so
  re-issuing from agent-editable configuration grants nothing that a first
  issuance from the same configuration would not.
- The tests for the removed shape checks are deleted with them. Deny-list
  tests feed agent-editable configuration that would break an invariant.
