---
status: accepted
---

# Use `.booley/` as the Booley Directory

The Booley Directory is `.booley/`; its selection variable is `BOOLEY_DIR` and
its Python interface is `booley.runtime.booley_dir`. Project Root retains its
name. Aligning the on-disk name with the shared vocabulary avoids confusing
Project Root with the directory holding Booley inputs and local state (#1361).

This is a hard cut with no alias or dual-read period. Booley 0.4.x's
`booley init` is the migrator from `.booley_project/`. Current releases do not
migrate `.booley_project/` and refuse every Booley 0.3.x leftover with one
message directing the user to upgrade through Booley 0.4.x and run its
`booley init` first:

- `BOOLEY_PROJECT_DIR` set in the environment, even when empty.
- An explicit selection through `.booley_project` (`BOOLEY_DIR` or
  `[project].dir`).
- `.booley_project/` at the Project Root, with or without `.booley/`.
- A leftover 0.4.x migration journal (`directory-migration.json` under Git
  common metadata or the host configuration directory).
- A linked-checkout Git pointer into a missing `.booley_project` path.

`booley init` refuses before writing anything, and `booley doctor` reports the
refusal as a failure. The older `.booley/project` and embedded Booley-source
layouts are also unsupported; positive discovery, protection, and
hook-installation branches for them are removed.

## Why Booley does not carry a migrator

Keeping an in-process migrator requires a journaled move engine, Docker
container inventory, host consumer tracking, and a cross-command layout
admission lock for a one-time transition that Booley 0.4.x already performs.
Dropping the migrator leaves a single read-only refusal boundary and a narrow
per-Project worktree mutation lock for concurrent worktree preparation and
rollback.

This supersedes path spellings in ADR 0057 and ADR 0067 while preserving their
source-checkout separation and immutable-history decisions. Sandbox home
`~/.booley/`, XDG configuration, and caches keep their names.

## In-Sandbox selection

- **Accepted in-Sandbox `BOOLEY_DIR` spellings.** In-Sandbox Doctor accepts
  `BOOLEY_DIR` when it is exactly `/booley`, or when it is the `.booley` entry
  directly under the Project Root that Doctor inspects (for example
  `/workspaces/<project>/.booley` in a Codespace). Either spelling must be
  absolute and resolve to an existing directory; the `.booley` entry may be a
  symlink. Any other spelling, a `.booley` under another directory, or a
  dangling entry fails the Booley Directory identity check. Its remedy is in
  the Sandbox: set `BOOLEY_DIR` to `<Project Root>/.booley`, or open the
  Project through an issued Sandbox.
- **Paths decide, platform variables do not.** The rule ignores `CODESPACES`
  and other ambient platform variables. They are spoofable, and ADR 0077
  rejects inferring Sandbox behavior from them for the same reason.
- **Identity does not gate isolation.** The identity check is reported
  separately from the host-authority checks (Docker sockets, host EDA
  configuration, SSH credentials) and the mounted-Vivado checks, which run
  whatever the identity result.
