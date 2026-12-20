# Developer Agent child rules

The operator applies these rules in every mission area that starts a
Developer Agent child: a Developer Agent the operator starts in the Sandbox,
either an Interactive child or one asked for a Measured Commit. Each mission
links this file from its rules, and each area names the child's checkout:
the main checkout (`/work`) or a new worktree and its local base branch.

## Where a child runs

A child runs in a T3 Code thread, the way users run Developer Agents. Every
agent-driven area then also exercises pairing, thread worktrees and
approvals in the chat, which the agent CLI route skips.

- **T3 Code thread (default).** After `booley session up` in the mission's
  Project, pair a browser tab of your own (below) and start a thread on the
  area's checkout as step 5 of the [T3 Code GUI QA runbook](t3/RUNBOOK.md)
  says. For a new worktree, choose the area's local base branch, never the
  upstream tip.
- **Agent CLI in the Sandbox (fallback).** From the checkout's directory on
  the host, run `booley session enter -- codex` (or `claude`); a linked
  worktree's directory starts it in that worktree. For a new worktree, make
  it in the Sandbox with `git worktree add` and run `booley worktree prepare`
  in it ([Worktrees](../../docs/user/USAGE.md#preparing-a-worktree)).
  Use this route only when the operator's client has no `preview_*` tools, or
  when T3 Code fails after the failure is recorded as a finding. Record the
  route and its reason in `log.md`.

Never start a child as a `claude` or `codex` process on the host itself: it
would run outside the Sandbox. To stop a child, stop its turn or end its
session; a restarted child is a new thread or session.

Add a `resources.md` row before starting a thread or making a worktree, and
fill in its identity (thread title, worktree path, branch) once it exists.
From the host, run container commands as `booley session enter -- booley
...`; a Sandbox command written without that prefix is meant for the child's
terminal inside the container.

## Your browser tab

These runbook rules apply to every paired tab: the pairing link is a secret,
never use the clipboard, use only your own tab, and leave the host's T3 Code
alone (runbook Hard rules); click, read and wait as runbook step 6 says; name
evidence as runbook step 9 says. Mission evidence stays in the run
directory. A preview panel that shows "Browser connection was refused." is a
finding.

**Pairing in the QA Host** follows runbook step 4.

**Pairing on the host.** A mission that runs the candidate on the host pairs
its Sandbox's T3 Code directly: the relay listens on host `127.0.0.1:<port>`,
so no port changes. Every `session up`, the first and each restart, prints a
pairing link, so capture both output streams in a private file and show only
the rest:

```sh
mkdir -p <run-dir>/scratch/<area>
(umask 077; booley session up > <run-dir>/scratch/<area>/session-up.txt 2>&1)
grep -v 'pair a browser' <run-dir>/scratch/<area>/session-up.txt
rm <run-dir>/scratch/<area>/session-up.txt
(umask 077; booley session pair > <run-dir>/scratch/<area>/pair.txt)
```

Never use the link `session up` printed. Read `pair.txt` with the Read tool:
the link is the text after `: ` on its one line. Open it at once with
`preview_open` (`reuseExistingTab: false`), then delete the file. Apply the
same rule to any host-run child transcript that may invoke `booley session up`
(such as `/booley-setup new`): capture it to a `umask 077` scratch file, filter
out pairing lines (`grep -v 'pair a browser'`), and redact any `pair#token=`
URLs before saving it to `evidence/` or leaving it in `scratch/`. The rest of
runbook step 4 applies: resize, check the token left the URL, pair once per
run, and after a restart navigate the tab back instead of pairing again.

Booley names each Project's T3 Code session cookie after that Project, so a
host-paired mission can run beside another one and beside a QA Host run.

## Measured Commits

These rules apply when an area asks a child for a Measured Commit.

- Before the request, commit the area's Target Metrics: merge the named
  `metrics.toml` fixture into the Booley Directory's `config/metrics.toml` and
  commit it in the Project repository (`git add .booley/config/metrics.toml`,
  `git commit`), then run `booley measure --validate`: no error.
- Give the child a new worktree for the area, and note its path and its
  branch. Send the area's prompt verbatim; it ends with "give me a Measured
  Commit". The operator never does the child's design work.
- The child follows the measuring rules (`booley cheat --metrics`). The
  operator is the deciding human for disposable QA work: a request to add a
  table or change `metrics.toml` or `tests.toml` gets an approval or a
  rejection with a reason in the chat; a change to a merged deliverable needs
  the live maintainer; silence never approves.
- Note the child's `measure` Job before you run anything that measures:
  the Dashboard lists it with the thread as owner, and its Job record carries
  its `run_id`. Your own `booley measure` below is a separate Job owned by
  `you`.
- Check the result yourself. In the child's worktree,
  `booley measure --base <commit the worktree started from> <reported sha>`
  prints the stored Measurement Run against that Base, starts no Flow and
  exits 0. The header is green when nothing changed in `metrics.toml`,
  `tests.toml`, or coverage waivers; amber with "metrics.toml changed",
  "tests.toml changed", or "coverage waivers changed" is allowed only when
  each reported change has recorded approval (unapproved changes are a
  finding). Name the Base explicitly: the default Base is the merge-base with
  `origin/HEAD` or local `main`, which on a run-owned branch of an upstream
  clone predates the QA rules, and a commit on the default branch's own history
  has none. Save the Markdown and JSON Measurement Report paths, and the stored
  run ID it names.
- Check the GUI against that result. In the child's worktree's Dashboard
  (runbook step 5), take screenshots of the child's `measure` Job and the
  report it links. Compare them with the runbook's step 8 oracle for a
  `measure` Job, looked up by the stored run ID, and with the reported commit
  and Base. A mismatch is a finding. The check comes out of the area's
  budget: stop after 10 minutes and one retry, and log what is missing. Skip
  it on the agent CLI fallback and log the skip.
- Integration: merge the worktree's branch into its run-owned destination,
  then remove the worktree: delete its T3 Code thread, or run `git worktree
  remove` for one made with Git. Commits stay on the branches. Leave every
  participating destination clean before the next worktree.
