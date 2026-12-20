---
name: booley-reviewed-commit
description: Produce a Reviewed Commit, or a reviewed and measured commit, through the booley_review MCP tool. Use only when the user asks for a reviewed commit; never start it on your own.
disable-model-invocation: true
---

# Produce a Reviewed Commit

A Reviewed Commit is a commit whose latest Review Run against the default Base,
discovery or verify, ran at least one review, left no finding open at or above
the Declared Reviews' threshold (each Declared Review's `resolve` severity in
`reviews.toml`) and had no failed review; a verify run also needs that no file a
Declared Review covers changed since discovery without being re-checked. A run
in which a changed file lost a Declared Review it had at the Base never counts.
This skill runs the review loop once: discovery, fixes, one verify. Run it only
when the user asks for a reviewed commit or a reviewed and measured commit.

Every review goes through the `booley_review` MCP tool. It returns a `run_id`
at once; poll it with `booley_poll` until the result carries its exit status.
Exit 0: no finding is open. Exit 1: a finding is open (in discovery, one the
commit introduced), or verify found unreviewed changes. Exit 2: a Reviewer
failed or the options were refused: report the error to the user and stop. From
a linked worktree, pass its root as `work_dir`.

## Steps

1. **Commit the work.** A review never sees uncommitted changes.
2. **Run review discovery.** Call `booley_review` with no other option. On
   exit 0 with the state line `Reviewed`, go to step 5. On exit 0 with
   `Not Reviewed: nothing to review`, no Declared Review covers the change:
   tell the user, name the uncovered files the report lists, and stop. On
   `Not Reviewed: review coverage reduced`, name each file and the review it
   lost, as the report lists them, to the user and stop.
3. **Resolve each introduced finding at or above `resolve`.** Fix it in the
   code. When a finding is wrong, do not change the code for it: prepare a
   waiver with its `finding_id` and a justification that says why it is
   wrong. A finding below `resolve` needs nothing; list it in the summary.
4. **Commit the fixes and run verify once.** Keep the fix commits to what the
   findings need. Call `booley_review` with `verify` set and `waive` listing
   each waiver. On `Not Reviewed: fix commits changed files no review read`,
   name those files, and any finding still open, to the user and stop. On
   `Not Reviewed: review coverage reduced`, name each file and the review it
   lost to the user and stop. Never run discovery again on your own. A new
   reviewed-commit loop on the fix commit is the user's call.
5. **Measure, when asked.** When the user also asked for a measured commit,
   run `booley measure` on the final commit (the `booley_measure` MCP tool).
   A commit the measurement forces after verify is not reviewed: say so in
   the report.
6. **Report.** Give the user the Review Report path:
   `common/reviews/<commit>/<run id>.md` in the Main Booley Directory, where
   `<commit>` and `<run id>` are those of the last Review Run (verify, or
   discovery when it was clean); check that the file exists before you
   cite it. Then summarize: waivers first, each with its justification; then
   any Reviewer re-grades with their reasons; then every finding still open;
   then what you fixed, and the measurement verdict when you measured.

## Never

- Never run discovery again after verify. Verify runs once; whatever it
  leaves open goes to the user.
- Never edit the Declared Reviews in `reviews.toml` to make a review pass.
- Never call the commit Reviewed while verify left a finding open at or above
  `resolve`; name the findings that remain.
- Never call the commit Reviewed while verify reports unreviewed changes.
- Never call the commit Reviewed while the report says review coverage reduced.
