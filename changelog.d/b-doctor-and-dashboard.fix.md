- **Doctor, Dashboard, and projects.** Fixed non-boolean
  `[flows.<name>].enabled` values leaving Flows enabled, linked-worktree
  `booley doctor` overwriting main-checkout health records
  ([#5959](https://github.com/boldaxolotl/booley/issues/5959)), leftover
  `configs.toml` interfering with Doctor, false "predates its base
  `booley-sandbox`" warnings, credential masking in
  `sandbox.git-credential-helper` and `interactive.devcontainer-drift`, missing
  Dashboard Report links for `measure` and MCP `review` Jobs, and `booley
  projects` aborting instead of marking old-layout Projects `migration-needed`
  per row ([#7647](https://github.com/boldaxolotl/booley/issues/7647)).
