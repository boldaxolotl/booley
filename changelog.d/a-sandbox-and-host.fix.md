- **Sandbox and host lifecycle.** Fixed Dashboard Jobs stopping when
  `booley session enter` exits or triggering idle shutdown, silent exit on
  Sandbox loss in `session enter`, and false issuance-mismatch refusals when an
  already-injected API key is not exported on the host. Fixed
  `BOOLEY_CONTAINER=0/1` handling, rootless Docker socket mounting in the idle
  reaper (refusing TCP/SSH endpoints), Sandbox IANA timezone detection,
  `ANTHROPIC_WORKSPACE_ID` support
  ([#5965](https://github.com/boldaxolotl/booley/issues/5965)), root
  `AGENTS.md`/`CLAUDE.md` linking in `booley worktree prepare`
  ([#5915](https://github.com/boldaxolotl/Booley/issues/5915)), T3 Code
  remote-base refusal hints, early `pythonX.Y-venv` checks in `booley
  bootstrap`, and Docker free-space thresholds (10 GiB rebuild, 35 GiB initial
  bootstrap). Replaced remaining VS Code hints with `booley session up` and T3
  Code.
