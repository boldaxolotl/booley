# Measure commits against Target Metrics

Status: accepted

Booley accepts work as a **Measured Commit**. This replaces the acceptance gate
of [ADR 0074](0074-make-the-review-goal-the-whole-review-contract.md); reviews
are [ADR 0091](0091-review-commits-outside-measurement.md).

## Context

Accepting work means measuring a commit. Proving that a changing working tree
still matches its recorded results needs freshness and snapshot machinery.

## Decision

Metrics belong to **Targets**, not to sessions or tasks, and Booley measures
**commits**, never a working tree.

- **Target Metrics** are declared per Target and Booley Flow in
  `config/metrics.toml`. A bounded metric is **enforced**; a **tracked** one is
  reported and never blocks on its value. Bounds are absolute only, with no
  ratchet or tolerance; noise is handled by choosing the bound. Only declared
  Targets and Flows are measured. Adoption is optional.
- **One command.** `booley measure [<sha>]` is the only place a value meets a
  bound; Flows return typed metrics. The commit's own rules apply, so a waiver
  is an ordinary `metrics.toml` edit.
- **A clean checkout.** The commit is exported whole, without `.git`, into
  scratch space outside the live tree, and every Flow reads only that checkout.
  Like a linked worktree's **Snapshot**, it takes inputs from the checkout and
  shares Job admission, records and runs in the **Main Booley Directory**.
- **Runs are keyed by Git tree**, so a same-content rewrite stays Measured. A
  stored run recording a separate rules tree never makes a commit Measured, and
  serves as a **Base** run, marked, only when none under the Base's own rules
  exists. The toolchain is recorded, not keyed.
- **Tree facts are stored, comparison is recomputed:** a run stores values,
  verdicts, effective rules and toolchain; Base deltas, rule changes and
  warnings are derived each time a run is shown.
- **The Base never decides a verdict**; its run is optional, never started
  automatically, and changes neither the exit status nor whether the commit is
  Measured.
- **Fail closed.** Any value that cannot be produced is a blocking error,
  tracked metrics included. A Measured Commit's latest full run for its tree
  met every enforced metric with no error.
- **Changed rules are shown, not refused.** The report lists changed
  configuration and coverage waiver files and marks the header amber for
  `metrics.toml`, `tests.toml` or waiver changes.
- **One parent Job** holds no admission; each Flow is admitted as a child, so
  measurement competes fairly with interactive work.
- **Local results are advisory**, since the Developer Agent can write the store
  and repository. CI re-measurement is the trust boundary.
- **Reviews stay outside** (ADR 0091), so local and CI verdicts agree.

## Considered Options

- **Sign-off with per-task criteria:** keeps up-front approval, and "sign-off"
  already means tape-out sign-off.
- **A working-tree Result Cache:** needs snapshot, overlap and sampled re-run
  machinery to stay correct.
- **`booley ci` as a third entry point:** CI can run `booley measure`.
- **Keying runs by commit sha:** every amend or squash needs a new run.
- **A real `git worktree`:** shares writable Git metadata with the live
  repository and misses submodules at pinned commits.
- **A separate state-directory override:** a second resolution rule for every
  caller. The Snapshot split of [ADR 0082](0082-let-t3-code-own-worktrees.md)
  is reused; a test guards against reading inputs from the live tree.
- **Relative bounds and tolerances:** the verdict would depend on a second run
  and toolchain; a relative goal is given to the Developer Agent in prose.

## Consequences

- A commit must exist before anything is accepted; the inner loop stays plain
  `booley flow`.
- `metrics.toml`, `tests.toml` and `booley.toml` must be committed.
- Files needing a Git filter (LFS included) cannot be exported, and a generator
  or Pre-Sim Command that calls Git fails in the checkout.
- A subprocess can still read the live tree by absolute path locally.
- Drift inside a slack bound goes unremarked without a Base run.
