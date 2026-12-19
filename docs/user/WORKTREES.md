# Worktrees

A **worktree** is a second checkout of your Project where a separate Developer
Agent can work without touching your files, for example one for each task you
run in parallel; see [Several agents at once](USAGE.md#several-agents-at-once).
A Booley UI thread started on a new worktree gets one in `t3-worktrees/` in the
Main Booley Directory (`.booley/t3-worktrees/` by default). Booley creates it,
names its branch, prepares it, and deletes it with the last thread that uses
it. Read this page to see what Booley gives a worktree, prepare one made with
Git, or remove one. Run the commands in a container
terminal.

## Preparing a worktree

A new worktree has no Booley Directory of its own and uses the main checkout's
configuration until it is prepared. Booley prepares each worktree created from
Booley UI before the thread's first turn; if that fails, the thread does not
start. For one made with `git worktree add`, run this in it:

```bash
booley worktree prepare [PATH]
```

`PATH` is any folder in the worktree (default: the current directory). The
worktree gets the Booley Directory (the `.booley/` folder): nothing when Git
tracks it, otherwise a **Snapshot**, a copy of the Booley Directory's
configuration (`config/`: settings, `cores/`, and hooks).

Then the Project's `post-setup` hook (`.booley/config/hooks/post-setup.sh`,
`.py`, or no suffix), if it has one, runs in the worktree. Its output is shown
and saved to `common/worktrees/.logs/<folder>.log` in the Main Booley Directory
(`.booley/common/worktrees/.logs/<folder>.log` in the main checkout), where
`<folder>` is the worktree's folder name. If the hook fails, Booley removes
what the run created and exits nonzero. After the hook, Prepare links the
worktree's root `AGENTS.md` and `CLAUDE.md` to the guidance file in the
worktree's own Booley Directory, if it has one. Running the command again keeps
what exists, repairs those links, and runs the hook again. Git submodules are
not filled in.

Outside a Booley Project the command does nothing and exits 0. It refuses the
main checkout.

## Removing a worktree

Deleting the last thread that uses a worktree in Booley UI deletes the
worktree. To remove one made with Git, run `git worktree remove <worktree>`
from the main checkout or another worktree.

Nothing copies anything out first. Deleting a worktree deletes the Flow reports
and build trees kept in it, and uncommitted edits in its Booley Directory. Its
commits stay on its branch, but commits made on a detached HEAD belong to no
branch: create a branch for them first. Copy out a report you still need before
you delete the worktree.
