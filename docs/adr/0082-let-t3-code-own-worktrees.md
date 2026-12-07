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
- **Booley prepares each new worktree.** The managed T3 script runs `booley
  worktree prepare` before the thread starts (failure blocks launch). Outside a
  Project it is a no-op; it refuses a Booley Directory outside the checkout.
  Otherwise it creates the worktree's Booley Directory (nothing if tracked in
  the RTL repository, a Paired Checkout for a Versioned Booley Directory on a
  branch named after the worktree folder, or a Snapshot otherwise), runs
  `post-setup`, and prunes deleted Paired Checkout registrations.
- **Routing.** MCP tool calls without `work_dir` target the caller's linked
  worktree when present, else the server cwd; explicit `work_dir` wins.
  Project-defined endpoints without `work_dir` are refused for routed callers.
  Claude sends the checkout and T3 thread id in MCP headers; Codex passes the
  workspace root in turn metadata (missing metadata refuses with a retry
  message rather than testing the main checkout).
- **Baseline runs use commit exports.** `--baseline` Flow runs export the
  target commit and its submodules to system temp rather than creating a Git
  worktree in the Booley Directory, staying outside T3's lifecycle.

### Common and Checkout Booley State

Every live Booley Directory path is classified in `booley.core.booley_dir_parts`
as **Common Booley State** (one per Project in the Main Booley Directory: job
coordination and shared caches) or **Checkout Booley State** (per checkout:
versioned config copied by Snapshots, or source-tied outputs never copied).
The common resolver reaches the Main Booley Directory via Git's common dir;
the checkout resolver returns the active checkout's directory.

Booley 0.6.0 retires `.baseline-wt-*` and pre-0.5 leftover path tables from
classification, Git ignore, Specialist Source Isolation, trackability, and
Doctor (see [ADR 0092](0092-measure-commits-against-target-metrics.md) for Goal
Mode retirement). Tracked files outside the live table stay ignored by
Snapshots and Doctor without error, and Doctor skips nested Git checkouts
generically during core scanning.

## Rejected alternatives

- **Keep Booley's own worktrees and lifecycle commands.** Two owners disagree,
  and T3 deletes worktrees without Booley's checks.
- **Share one Booley Directory across worktrees.** Config edits could not be
  tested in one worktree alone.
- **Prepare lazily on first routed call.** Adds a prepared marker and delays
  setup cost to the first MCP tool call.
- **Route Codex via a cwd header or session-start hook.** Codex shares one MCP
  connection across threads; a session-start hook keeps retired machinery for a
  rare first-call case.

## Consequences

- Deleting a thread's worktree in T3 force-removes uncommitted Paired Checkout
  edits and local Flow outputs; committed work survives on its branch.
- Terminal-only engineers create worktrees with Git or T3.
- Doctor verifies that no live Common Booley State path sits in a Worktree
  Booley Directory.
