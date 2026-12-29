- **Sign-in.** **Sign in to Claude** in Booley UI no longer opens the built-in
  browser, which cannot sign in; click the link in the terminal instead. Claude
  and Codex are ready as soon as you sign in, and Codex no longer shows as signed
  out after the Sandbox starts. Doctor, `booley init` and `booley auth` now say
  where to sign in.
- **Doctor and worktrees.** `booley doctor --deep` no longer probes Claude models
  when only Codex is signed in. The advice for removing a worktree now includes
  `chmod -R u+w <worktree>`, which a worktree with a kept simulation build needs
  on Linux and macOS.
- **Cost estimates.** Fixed live and interrupted-call cost estimates for Claude
  Opus 5.6, Sonnet 5.6, Fable 5.2 and other recent Claude point releases, which
  used the higher rates of the original Claude 5 models
  ([#8519](https://github.com/boldaxolotl/booley/issues/8519)).
