# Let T3 Code own worktrees

Status: accepted

## Context

All Developer Agent sessions of a Project run in one Sandbox. Two sessions
editing one checkout overwrite each other, so each needs its own worktree. T3
Code, Booley's user interface (ADR 0093), already owns thread worktrees
(creation, branch naming, and deletion with the last thread). A second owner
beside T3 would conflict on names, location, and removal, so Booley does not
manage worktrees itself.

T3 does not give a worktree its own Booley configuration, run the Project's
post-setup hook, or pass a Codex thread's worktree via cwd (Codex shares one
`codex app-server` process across threads).

## Decision

- **T3 owns the lifecycle.** Booley creates and removes no worktrees, adopts
  any linked worktree of the Project's repository, and keeps T3's branch
  names. Booley's managed T3 policy locks T3's worktree directory to
  `t3-worktrees/` in the Main Booley Directory.
- **Booley prepares the worktrees a person starts and reports the others.** T3
  runs the managed script, `booley worktree prepare`, before the thread starts
  (failure blocks launch), but only for a worktree a person starts: it skips
  one an agent starts below Full access, and the managed policy keeps every
  thread below it. When a call targets an unprepared linked worktree,
  `booley_status` and every other Booley MCP tool tell the agent to run the
  command, and the call runs as usual. Outside a Project the command is a
  no-op; it refuses a Booley Directory outside the checkout. Otherwise it
  creates the worktree's Booley Directory (nothing when Git tracks it in the
  Project repository, otherwise a Snapshot) and runs `post-setup`.
- **Routing.** MCP tool calls without `work_dir` target the caller's linked
  worktree when present, else the server cwd; explicit `work_dir` wins.
  Project-defined endpoints without `work_dir` are refused for routed callers.
  Claude sends the checkout and T3 thread id in MCP headers; Codex passes the
  workspace root in turn metadata (missing metadata refuses with a retry
  message rather than testing the main checkout).
- **Baseline runs use commit exports.** `--baseline` Flow runs export the
  target commit and its submodules to system temp rather than creating a Git
  worktree in the Booley Directory, staying outside T3's lifecycle, and copy a
  Snapshot of the live Booley Directory for the files the commit does not track.

### Common and Checkout Booley State

Every live Booley Directory path is classified in `booley.core.booley_dir_parts`
as **Common Booley State** (one per Project: job coordination and shared
caches) or **Checkout Booley State** (per checkout: the **Booley Config**,
which Snapshots copy, and the **Build Booley State**, never copied). The
common resolver reaches the Main Booley Directory via Git's common dir;
the checkout resolver returns the active checkout's directory.

Booley Config, Common Booley State, and Build Booley State each have their own
folder
([ADR 0111](0111-split-the-booley-directory-into-config-common-and-build.md)
records why and how Projects migrate): Booley Config lives in `config/` of each
checkout, Common Booley State in `common/` of the Main Booley Directory only,
and Build Booley State in `build/` of each checkout. `t3-worktrees/` stays at
the root, where T3's managed policy locks it, and counts as Common. Each of the
unversioned folders (`common/`, `build/`, and `t3-worktrees/`) ignores itself
with its own untracked `.gitignore` of `*`, so none reaches a clone.

Booley 0.6.0 retires `.baseline-wt-*` and pre-0.5 leftover path tables from
classification, Git ignore, Specialist Source Isolation, trackability, and
`booley doctor` (see
[ADR 0092](0092-measure-commits-against-target-metrics.md) for Goal Mode
retirement). Tracked files outside the live table stay ignored by
Snapshots and `booley doctor` without error, and `booley doctor` skips nested
Git checkouts generically during core scanning.

## Rejected alternatives

- **Keep Booley's own worktrees and lifecycle commands.** Two owners disagree,
  and T3 deletes worktrees without Booley's checks.
- **Share one Booley Directory across worktrees.** Config edits could not be
  tested in one worktree alone.
- **Prepare lazily on first routed call.** Delays setup cost to the first MCP
  tool call.
- **Route Codex via a cwd header or session-start hook.** Codex shares one MCP
  connection across threads; a session-start hook keeps retired machinery for a
  rare first-call case.

## Consequences

- Deleting a thread's worktree in T3 force-removes uncommitted edits in its
  Booley Directory and local Flow outputs; committed work survives on its
  branch.
- Terminal-only engineers create worktrees with Git or T3.
- `booley doctor` verifies that no live Common Booley State path sits in a
  Worktree Booley Directory.
