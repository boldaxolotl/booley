- **Booley Directory layout (`.booley/{config,common,build}/`) and `/work/.booley`.**
  `.booley/` is now split into `config/` (tracked config, hooks, `mcp_tools/`,
  `selftest/`, `generators/`, style guides, and `project_data_repository`
  coverage waivers), `common/` (Project-wide `job_logs/`, `measurements/`,
  `reviews/`, `worktrees/`, result cache), and `build/` (per-checkout reports,
  `edalize/`, `pre-sim`). Inside the Sandbox, `/booley` is removed in favor of
  `/work/.booley` (update scripts and start fresh T3 Code threads for old
  `/booley/t3-worktrees/` worktrees). `[project].dir`, external host
  `BOOLEY_DIR` during Sandbox issuance, symlinked `.booley`
  (`--repin-booley-dir`), `.booley/.gitignore` management (`project.gitignore`),
  and pre-0.5 layout shims (upgrade 0.3.x via 0.4.x first) are removed.
  `.booley/docker/` and `.booley/SETUP-PLAN.md` stay untracked in the main
  checkout (`git rm -r --cached .booley/docker .booley/SETUP-PLAN.md` if
  committed).
  - **Action:** Stop the Sandbox, run `booley host doctor`, and follow its
    `project.layout` commands to delete old Build state, move Common state into
    `common/`, stage `git mv` into `.booley/config/`, update relative `.core`
    fileset paths and `$BOOLEY_DIR/{.runtime/pre-sim,job_logs,measurements}`
    paths in scripts/hooks, and rerun `booley init`
    ([#6373](https://github.com/boldaxolotl/booley/issues/6373),
    [#7329](https://github.com/boldaxolotl/booley/issues/7329),
    [#7354](https://github.com/boldaxolotl/booley/issues/7354),
    [#7454](https://github.com/boldaxolotl/booley/issues/7454),
    [#7455](https://github.com/boldaxolotl/booley/issues/7455)).
