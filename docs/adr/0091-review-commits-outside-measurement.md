# Review commits outside measurement

Status: accepted

This replaces the Goal-owned review contract of
[ADR 0074](0074-make-the-review-goal-the-whole-review-contract.md), whose
verification and waiver rules apply to `booley review --verify`, and builds on
[ADR 0092](0092-measure-commits-against-target-metrics.md).

## Context

`booley measure` is purely numeric, so a local verdict and a CI verdict mean
the same thing. Reviews need a home the Developer Agent cannot weaken: an agent
that picks its own review scope and spec can write a lax spec for its own work.

## Decision

Reviews are declared per Target in `config/reviews.toml` and produce a
**Reviewed Commit**. They never take part in `booley measure`.

- **Declared Reviews.** `[<target>.review]` lists focuses per role (`rtl`,
  `tb`), a `spec` path, a `resolve` severity threshold (default `major`) and
  `exclude` globs;
  `[[<target>.review.paths]]` adds focuses for matching files.
  `[defaults.review]` fills in Targets that have a table and never creates one.
  A focus unfit for its role, an unmatched glob, or a `spec` focus without a
  `spec` fails loading.
- A separate file keeps `metrics.toml` no deeper than `[<target>.<flow>]` and
  reserves no Flow name. The Measurement Report lists `reviews.toml` edits and
  never blocks on them; classifying them belongs to the Review Report.
- **`booley review [<sha>]`** uses the same clean checkout and Base as `booley
  measure`, reviews only changed Targets and roles, and merges identical
  reviews. The Reviewer reads changed files and the files that use them. Only
  findings the change introduced need resolving; pre-existing problems are
  non-blocking. Spec and commit message give context.
- **One bounded loop.** Discovery runs once. The Developer Agent fixes or
  waives each introduced finding at or above `resolve`, commits and runs
  `booley review --verify`, which re-checks only those findings and adds none.
  It lists each file changed since the discovery commit; one that is no
  re-checked finding's file was not read. It pairs with a discovery run of the
  same kind of Base, requested or default.
  What remains open is reported to the human.
- **Reviewed Commit:** the commit whose latest Review Run against the default
  Base, discovery or verify, leaves nothing open at or above `resolve` and had
  no failed review. A verify run must also record the files changed since the
  discovery commit and have re-checked each one a Declared Review covers;
  otherwise a new loop on the fix commit is the user's call. A run in which no
  review ran (no Declared Review, or none has a changed file since the Base)
  never makes a Reviewed Commit, because nothing was read; it is stored and
  `booley review` exits 0. Nor does a run in which a changed file lost a
  Declared Review it had at the Base (no longer covered, or only at a laxer
  `resolve`), both resolved as a Review Run resolves them; a Base that cannot be
  resolved covers nothing, and spec text is not judged. An earlier run never
  decides: discovery is not reproducible, so a later open run outweighs an
  earlier clean one. A run with a requested Base (`--base`, or the MCP `base`
  argument) is stored and reported but never decides, since the Base is a scope
  choice; so a commit with no default Base cannot become a Reviewed Commit. It
  records what happened on that sha, never gates CI and is independent of
  Measured Commit.
- **Local and exact.** Each Review Run is stored per commit in Common Booley
  State in the Main Booley Directory of the clone that ran it, shared by its
  linked worktrees; other clones, pull request reviewers and CI cannot check
  it. A rewritten commit (amend, rebase, squash) needs a new review. There is
  no trusted CI form, and the user docs must state these limits when the
  `reviewed-commits` Feature Flag is deleted.
- A verify run links to the discovery run it checked. The report lists waivers
  first, every fix made for a finding, every changed file no Declared Review
  covers and, for a verify run, every file changed since the discovery commit
  with whether a review read it.
- **Readable context.** Category membership comes only from `.core` filesets.
  Every project file outside a Reviewer's opposite category, firmware included
  but not undeclared HDL, is readable; findings outside the review never count.
- **Hand-run reviews stay.** `booley specialist reviewer` takes `--spec` or
  `--spec-text`, fails only with `--fail-on`, keeps no history, has no
  `--verify` and never makes a commit Reviewed.

## Considered Options

- **Reviews as metrics in `booley measure`:** LLM results differ between runs,
  no bound absorbs that noise, and it restores the local-versus-CI gap.
- **Defaults applied only to hand-run reviews:** nothing runs automatically.
- **Capturing the user's request as the spec:** needs hooks in every agent
  client, and in a long chat the request is unclear.
- **Diff-scoped discovery inside verify:** it breaks the one bounded loop.
- **A commit trailer naming the Review Run:** writing it changes the sha.
- **A Git note:** not pushed or fetched by default, so the record stays local.
- **A CI review as the trusted one:** no more reproducible than a local one.

Attaching the Review Report to a pull request is a possible later enhancement.

## Consequences

A Reviewed Commit is advisory: the Developer Agent drives the loop and may
waive findings. The report, waivers first, is the safeguard.
