# Rebuild the issued Sandbox spec and keep a short deny list

Status: accepted (2026-12-08). Decided in
[#3641](https://github.com/boldaxolotl/booley/issues/3641).

## Context

Sandbox Issuance seals one exact Sandbox spec: the host stores it in its
private store with its digest, and the Sandbox cannot write either. A digest
match proves the spec is the one the host sealed for this Project. Booley
checks the spec again before a Sandbox starts. A check that repeats the
whole spec shape field by field, apart from the code that builds the spec,
writes every Sandbox feature twice.

Project configuration that the Developer Agent can edit inside the Sandbox,
such as `[sandbox]` mask paths, host skill mounts, and memory limits, feeds
the generator. A generator bug that turns such input into extra authority
would be sealed and would match its digest.

## Decision

After the stored spec matches its digest, Booley checks it in three parts
before admitting a Sandbox. Any failure refuses the start.

1. **Current host authority.** The image identity, the EDA grants, the
   Booley Directory source, and the host's egress mode still hold. Every
   bind source is owned and placed as issuance requires, and every writable
   bind is physically separate from the private issuance store and from the
   host's T3 Code policy directory. The mounted T3 Code policy matches the
   policy narrowed for the allowed Agent CLIs.
2. **Rebuild and compare.** Booley rebuilds the spec with the current
   generator from the current host and Project configuration. A difference
   means the generator or its inputs changed since issuance. The start is
   refused and names the host command that issues the spec again. This
   replaces the field-by-field checks of environment, labels, lifecycle
   commands, and credential forwarding.
3. **A short deny list.** A few invariants hold for every Sandbox, whatever
   the configuration. They are checked on their own, so a generator bug that
   the issued and the rebuilt spec share is still refused:
   - the fixed hardening: all capabilities dropped, no new privileges, an
     init process, the process limit, and the `agent` user;
   - the primary network matches the host's egress mode, and the only other
     network is the private license-relay network the current grant needs;
   - every host bind has an authorized source and target, and only the
     workspace and Booley Directory binds are writable;
   - credential seed mounts and persistent state volumes belong to the
     current Project and its allowed Agent CLI policies;
   - no Host MCP endpoint, and no forwarded environment key beyond the
     credential keys the Agent CLI policies allow.

An invariant joins the deny list only when a Project setting the Developer
Agent can edit could break it through a generator bug. Checks run at
admission: a running Sandbox keeps the issuance it started with.

## Rejected alternatives

- **Keep the independent field-by-field validator** as a second opinion on
  the generator. It doubles the cost of every Sandbox feature. Independent
  checks belong where a generator bug could widen authority; rebuild and
  compare covers the rest of the shape.
- **Trust the digest alone.** A generator bug reachable from agent-editable
  Project configuration would pass unchecked.
- **Re-issue automatically on drift.** The Developer Agent could widen its
  next Sandbox with no bug at all, for example by removing a mask path or
  turning on host skill mounts. Re-issuing stays a host action the user
  takes.

## Consequences

- A new Sandbox feature changes the generator only, unless it adds an
  invariant to the deny list.
- Validation needs the generator's inputs, so it reads current Project
  configuration. A Project configuration change or a Booley upgrade that
  changes the spec takes effect only after the user issues it again.
