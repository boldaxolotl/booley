---
status: accepted
---

# Use `.booley/` as the Booley Directory

The Booley Directory is `.booley/`, with Booley Config under `.booley/config/`
(`.booley/config/booley.toml`; see
[ADR 0111](0111-split-the-booley-directory-into-config-common-and-build.md)).
Its selection variable is `BOOLEY_DIR` and its Python interface is
`booley.core.booley_dir`. Project Root retains its name. Aligning the on-disk
name with the shared vocabulary avoids confusing Project Root with the
directory holding Booley inputs and local state (#1361).

## Decision

- **Fixed checkout location.** A checkout's Booley Directory is always
  `<Project Root>/.booley`. `.booley` must be a real directory; a symlinked
  `.booley` entry at the Project Root is refused on both the host and inside
  the Sandbox (discovery, `booley init`, Flows, and Sandbox Issuance), naming
  the link, its target, and host conversion steps, and any other non-directory
  `.booley` entry is refused as an unsafe Booley Directory. `booley doctor`
  reports a symlinked `.booley` as a single `FAIL` under
  `project.booley-dir-link` and stops before running later checks.
- **One repository.** `.booley/` is an ordinary directory of the Project's Git
  repository. Commit exports (measurements, Reviews and `--baseline` runs)
  refuse a checkout whose `.booley/` has its own `.git`, because the files in
  use could then differ from the commit. Booley does not delete that `.git`;
  `booley doctor` reports it with the steps to keep its history and commit
  `.booley/`.
- **Refuse `[project].dir` in `booley.toml`.** Project-authored configuration
  must not relocate the Booley Directory across discovery, Git hooks, and
  Sandbox Issuance. Any `booley.toml` setting `[project].dir` (at the Project
  Root, in `.booley/config/`, or in `$BOOLEY_DIR/config/`) is refused with the
  file path and the fix: move the Booley Directory to `.booley` at the Project
  Root and delete the key.
- **Refuse embedded source checkouts.** A Booley source checkout at `.booley`
  is refused rather than discovered or initialized. ADR 0057's source-checkout
  separation stands; Sandbox home `~/.booley/`, XDG configuration, and caches
  keep their names.
- **Sandboxes refuse an external host `BOOLEY_DIR`.** Issuing or refreshing a
  Sandbox (including `booley init --seed`) refuses any host `BOOLEY_DIR`
  outside the Project Root before any Docker or image work, naming the fix to
  move the Booley Directory to `.booley` and unset `BOOLEY_DIR`. Host commands
  that do not issue or refresh a Sandbox (such as `booley auth --status` and
  CI runs) continue to honor an external `BOOLEY_DIR` pointing to a real
  directory.
- **One in-Sandbox spelling.** Inside every issued Sandbox the Booley Directory
  is `/work/.booley`, mounted once there, and `BOOLEY_DIR` names it. Booley has
  no other in-Sandbox spelling, inspects no image for one, and rewrites no path
  a user passes. `booley doctor` accepts `BOOLEY_DIR` only as
  `<Project Root>/.booley` (a real directory, not a symlink). Paths decide;
  ambient platform variables such as `CODESPACES` are ignored (ADR 0077). The
  identity check does not gate isolation checks.
- **No pre-0.5 migration shims (0.6.0 retirement).** Booley 0.6.0 retires the
  pre-0.5 layout refusal shims (`.booley_project`, `BOOLEY_PROJECT_DIR`,
  `directory-migration.json`, and `.booley/project`). Current releases carry no
  layout migrator or pre-0.5 refusal code, keeping only the narrow per-Project
  worktree mutation lock under `layout_metadata`.
