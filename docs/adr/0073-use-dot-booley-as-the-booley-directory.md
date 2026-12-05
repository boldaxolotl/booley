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
- An explicit selection through `.booley_project` (`BOOLEY_DIR`).
- `.booley_project/` at the Project Root, with or without `.booley/`.
- A leftover 0.4.x migration journal (`directory-migration.json` under Git
  common metadata or the host configuration directory).
- A linked-checkout Git pointer into a missing `.booley_project` path.

`booley init` refuses before writing anything, and `booley doctor` reports the
refusal as a failure. The older `.booley/project` and embedded Booley-source
layouts are also unsupported and refused rather than discovered or initialized.

## Why Booley does not carry a migrator

Keeping an in-process migrator requires a journaled move engine, Docker
container inventory, host consumer tracking, and a cross-command layout
admission lock for a one-time transition that Booley 0.4.x already performs.
Dropping the migrator leaves a single read-only refusal boundary and a narrow
per-Project worktree mutation lock for concurrent worktree preparation and
rollback.

ADR 0057's source-checkout separation still stands. Sandbox home `~/.booley/`,
XDG configuration, and caches keep their names.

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

## Amendments (2026-12-04)

Recorded while implementing
[#6369](https://github.com/boldaxolotl/booley/issues/6369).

- **Refuse `[project].dir` in `booley.toml`.** Project-authored configuration
  must not relocate the Booley Directory across discovery, Git hooks, and
  Sandbox Issuance, and silent fallback to `.booley` would hide a Project's
  old layout. Any `booley.toml` that sets `[project].dir` (at the Project Root,
  in `.booley`, or in `BOOLEY_DIR`) is refused by discovery, Doctor,
  `booley init`, Sandbox Issuance, and the commit-policy Git hooks. The refusal
  names `[project].dir`, the `booley.toml` file path, and the fix: move the
  Booley Directory to `.booley` at the Project Root and delete the key.
- **Fixed checkout location.** Without `[project].dir`, a checkout's Booley
  Directory is always `<Project Root>/.booley`. No production code reads
  `[project].dir` except to refuse it; the checkout-local helpers temporarily
  keep their signatures and return that constant location until `#6370`. Host
  `BOOLEY_DIR` selection still works once `[project].dir` is deleted and does
  not bypass the refusal.

Recorded while implementing
[#6373](https://github.com/boldaxolotl/booley/issues/6373).

- **`.booley` must be a real directory.** A symlinked `.booley` entry at the
  Project Root is refused on both the host and inside the Sandbox, including
  at discovery, `booley init`, Flows, and Sandbox Issuance. The refusal names
  the link, its target, and the host conversion steps (remove the link, move
  its target to `.booley` or clone it as a Versioned Booley Directory, rerun
  `booley init`, and recreate a running Sandbox).
- **Doctor FAILs and stops.** `booley doctor` reports a symlinked `.booley` at
  the Project Root as a single `FAIL` under `project.booley-dir-link` and
  stops before running later checks.
- **In-Sandbox identity refuses a symlinked `.booley`.** The 2026-10-29
  amendment above is revised: `<Project Root>/.booley` must be a real
  directory, not a symlink. The `/booley` fixed alias remains accepted.
- **Host pins removed.** Booley Directory pins, `booley init
  --repin-booley-dir`, and `project.booley-dir-pin` are removed. Pin files
  left from older releases are ignored. Host `BOOLEY_DIR` selections pointing
  to a real directory remain supported.

## Amendments (2026-12-05)

Recorded while implementing
[#6371](https://github.com/boldaxolotl/booley/issues/6371) (part of
[#6288](https://github.com/boldaxolotl/booley/issues/6288)).

- **Sandboxes refuse an external host `BOOLEY_DIR`.** Mounting a Booley
  Directory outside the Project Root into a Sandbox previously required
  building and verifying a derived Sandbox Image whose `/booley` was a real
  directory instead of the `/booley -> /work/.booley` symlink alias. Requiring
  a checkout-local `.booley` removes that extra image layer and keeps Sandbox
  mount layout uniform. Issuing or refreshing a Sandbox (including
  `booley init --seed`) refuses any host `BOOLEY_DIR` outside the Project Root
  before any Docker or image work, naming `BOOLEY_DIR`, its value, and the fix:
  move the Booley Directory to `.booley` at the Project Root and unset
  `BOOLEY_DIR`.
- **No derived layout image.** Booley builds, verifies, and selects no derived
  layout image to rewrite `/booley`. Any pre-existing Docker image carrying the
  retired `` `project-data-layout` `` artifact role label is refused if
  configured and left untouched by normal image lifecycle.
- **Preserved host and Sandbox paths.** Host commands that do not issue,
  reseed, or refresh a Sandbox (such as `booley auth --status`, `booley
  doctor`, and CI runs) continue to honor an external `BOOLEY_DIR`. The default
  `.booley` and images whose `/booley` is a real directory (`legacy` layout)
  remain supported for Sandboxes.
