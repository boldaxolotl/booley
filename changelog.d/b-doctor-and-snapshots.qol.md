- **Doctor and Snapshots.** Doctor fails only when no Agent CLI is usable or a
  `[models]` entry needs an unsigned-in CLI
  ([#7236](https://github.com/boldaxolotl/booley/issues/7236)), reports
  `server:port-taken` on MCP port conflicts, scopes
  `sandbox.git-credential-helper` waivers per helper, flags unclassified
  untracked paths in `.booley/` (`project-data.unclassified-path`), points host
  checks to `booley host doctor`
  ([#7130](https://github.com/boldaxolotl/booley/issues/7130)), names the main
  checkout from linked worktrees, and drops unused legacy FuseSoC target
  warnings. Snapshots copy `reviews.toml` and stop listing runtime logs and
  Review Runs as skipped.
