# Keep Booley in the Project repository

Status: accepted (2026-12-09). Decided in
[#6960](https://github.com/boldaxolotl/booley/issues/6960).

## Context

Stealth Mode kept Booley out of the RTL repository: `.booley/` was ignored and
versioned in its own nested Git repository (a Versioned Booley Directory), a
commit-message hook scrubbed protected words, and authored cores lived under
`.booley/cores/`. Each piece made every other part special. Commit and push
hooks had to be installed and kept healthy. FuseSoC needed a registry that
knew about hidden cores. Worktrees needed a Paired Checkout of the nested
repository, and every baseline, measurement and Snapshot had two repositories
to agree on. Each of those code paths needed its own tests and docs.

## Decision

- **No Stealth Mode, history scrub, or Booley-managed Git hooks.** `.booley/`
  is an ordinary tracked directory of the Project's one Git repository, as
  [ADR 0073](0073-use-dot-booley-as-the-booley-directory.md) states. User docs,
  the setup skill and QA describe only that layout.
- **Teams that must keep AI or Booley traces out of a shared remote filter
  history at push time** with an external tool. Booley does not build that
  filter: the policy differs per team and belongs to the remote.
- **Booley refuses `[stealth]` and diagnoses leftovers.** Doctor names a
  leftover `[stealth]` table, nested `.booley/.git`, `/.booley` exclusion and
  hook shim, and the fix for each. Booley never deletes `.booley/.git`: runs
  measured against its commits cannot be read without it, so the user archives
  it and removes it by hand. Persisted evidence from that era stays readable.

## Alternatives rejected

- **Keep Stealth Mode behind a Feature Flag.** The flag would keep every
  special case, its tests and its docs, for a mode outside the default layout.
- **Build a push-time history filter into Booley.** It would rewrite a user's
  history on their behalf, and a mistake there loses work.
