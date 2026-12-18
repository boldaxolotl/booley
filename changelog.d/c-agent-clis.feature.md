- **Claude Code and Codex in every Sandbox.** Every Booley-issued Sandbox ships
  both Agent CLIs; existing Sandboxes recreate on next start while keeping each
  CLI's login ([#7234](https://github.com/boldaxolotl/booley/issues/7234)).
  Specialists without a `[models]` entry use the first signed-in CLI (Claude
  Code before Codex), and `[models]` entries for either signed-in CLI load
  directly ([#7285](https://github.com/boldaxolotl/booley/issues/7285)).
