# Weekly release and recovery

How Booley's automated weekly release runs, how maintainers approve or hold it,
and how to recover each reported stage. This guide is for maintainers and
contributors operating releases; changelog fragment rules live in
[changelog.d/README.md](../../changelog.d/README.md), Feature Flag and minor
release policy in
[CONTRIBUTING.md](CONTRIBUTING.md#feature-flags-and-releases) and
[ADR 0095](../adr/0095-gate-major-features-behind-feature-flags.md), merge queue
mechanics in [merge-queue.md](agents/merge-queue.md), doc post-review classes in
[doc-change-classes.md](agents/doc-change-classes.md), and CI test policy in
[.github/ci/README.md](../../.github/ci/README.md).

## Schedule, dispatch, and dry run

The `Release` workflow (`.github/workflows/release.yml`) runs every Monday at
06:00 UTC (`0 6 * * 1`) and on manual `workflow_dispatch`. Its concurrency group
is `release` with `cancel-in-progress: false`, so a newer run cancels an
already-waiting pending run (GitHub keeps one pending run per group) without
interrupting an active run. Every job that needs a release credential
(including `readiness`, which needs push access so GitHub lists draft releases)
runs only on `refs/heads/main` in the `release` Environment using short-lived
`booley-release` GitHub App tokens (`RELEASE_APP_ID`,
`RELEASE_APP_PRIVATE_KEY`), keeping pull request code away from release
credentials.

`workflow_dispatch` accepts two inputs:

- `version` (string, default empty): empty selects the next patch release
  `X.Y.(Z+1)` above `VERSION`. An explicit `X.Y.Z` must be strictly greater than
  `VERSION`.
- `dry_run` (boolean, default `false`): `readiness-dry-run` writes the decision
  and evidence JSON to the run summary using a read-only token (draft GitHub
  Releases are not checked), and `prepare-dry-run` runs
  `release.py prepare --target <v> --dry-run` on a scratch copy whenever at
  least one fragment is selected (even if `readiness-dry-run` returned `hold`,
  `skip-for-cause`, or `fail`). Every `release`-Environment job is skipped and
  no notification issue is filed.

## Approval and changing release notes

When `readiness` returns `proceed`, `prepare` commits `chore: release <v>` as
`booley-release[bot]` on `release/<v>` and `open-release-pr` opens a
`release`-labeled pull request targeting `main`. The PR body starts
byte-for-byte with the generated changelog entry, followed by
`## Docs post-review`, so the reviewer approves the exact release notes.

Submitting an approving review wakes `Release PR review signal`
(`.github/workflows/release-review-relay.yml`), which triggers `approval-gate`
in `Release guard` (`.github/workflows/release-guard.yml`; also triggered by PR
lifecycle events and completed `Release`, `Tests`, or `Confidential content`
runs). `publish-approval` sets `booley-release/approval=success` on the
candidate commit only when every condition holds:

- the PR is open, non-draft, labeled `release`, authored by
  `booley-release[bot]` from same-repo `release/<v>`, with one candidate commit;
- the latest deciding review by `RELEASE_MAINTAINER` (`OWNER`, `MEMBER`, or
  `COLLABORATOR`) is `APPROVED` on that exact candidate commit;
- `booley-release/candidate`, `ci-required`, and `confidential-content` are
  `success`;
- no foreign commit or branch tampering exists and `booley-release/branch-guard`
  is not `failure`.

Once `booley-release/approval` is `success`, `.mergify.yml` auto-queues the PR
at ordinary (`medium`) priority (dismissing approvals on `synchronize`).

To change release notes, never push to `release/<v>` (which trips
`foreign-commits` and invalidates the candidate). Close the pull request (so
`cleanup-branch` deletes `release/<v>`), fix the fragments in `changelog.d/` on
`main`, wait for `main` to be green, and dispatch `Release` again.

## Holding automated releases

Open an issue in `boldaxolotl/booley` labeled `release-blocker` to pause every
automated release. Pull requests carrying `release-blocker` are ignored. An open
release pull request (labeled `release` or head branch `release/<X.Y.Z>` /
`release/v<X.Y.Z>`) also holds new runs. Both produce `readiness`
`outcome=hold` (first precedence, summary only, no issue). Close every open
`release-blocker` issue (or remove the label) to resume. Tag push failures or
uncertainty and publication failures or timeouts open `release-blocker` issues
automatically so later runs wait until the incident is resolved.

## Cutting a minor release

Dispatch `Release` on `main` with `version` set to `X.Y.0` (strictly greater
than `VERSION`). Run once with `dry_run: true` first to preview the diff and
notes. Because `patch == 0`, `release_changelog.py` includes fragments under
`changelog.d/next-minor/` (including `major` and `upgrade` kinds) alongside
top-level `changelog.d/` fragments; patch releases leave `next-minor/` in place.
Open a `release-blocker` issue while landing minor-only or
[Feature Flag](../GLOSSARY.md#configuration) removal pull requests if Monday
patch runs should pause, and close it before dispatching.

## Docs post-review section

`release.py open-release-pr` appends `## Docs post-review` via
`release_docs_postreview.py`, anchored to the UTC RFC 3339 `cutoff` recorded by
`readiness`. It reads the previous cut-off from the newest merged trusted
`release` PR (or newest `docs-postreview-digest` issue if none exists), lists
every merged `docs-postreview` PR to `main` in `(previous, cutoff]` oldest
first with its changed doc paths and matched rules from
`.github/scripts/doc_change_rules.toml`, and computes cumulative per-kind edit
rates from settled records (closed digest issues and merged release PRs; closed
unmerged release PRs are excluded).

During review, tick `reviewed` and (when needed) `needed edits` in the PR body
(and in any `booley-release[bot]` continuation comments posted when the
combined body would exceed GitHub's 65,536-character limit), file follow-up
tickets for needed edits, and amend documentation principles on repeats. Leave
the hidden HTML comment markers intact. Editing the PR body or continuation
comments does not trigger `foreign-commits`, and the GitHub Release body uses
only the changelog entry extracted by `release_changelog.py extract`.

## Notifications and stage recovery

`release.py notify` opens an issue titled `Release <v>: <stage> <status>` (or
`Release: <stage> <status>` when version is unset), assigned to
`RELEASE_MAINTAINER`, labeled `release` (or `release-blocker` when `--blocker`
is set, which also appends `Published surfaces:`). If a matching open issue
with the same title and label exists, `notify` comments on the lowest-numbered
one instead of opening a duplicate. No stage retries automatically.

### Hold (`readiness`, summary only)

`outcome=hold` writes only to the run summary. Either an open `release-blocker`
issue or an open release PR is present. Resolve and close the blocker issue or
finish/close the open release PR, then dispatch `Release` (or wait for Monday).

### Quiet skip (`readiness`, summary only)

`outcome=quiet-skip` writes only to the run summary. No changelog fragment is
selected for the target version. Nothing is broken; the next run after a
fragment lands proceeds normally.

### Skip for cause (`readiness`)

Opens `Release <v>: readiness skipped for cause` (label `release`). `main` is
not proven green: the latest scheduled `Tests` run is missing, unsuccessful,
older than 26 hours, or not contained in the release base, or the `Tests` push
run or `Confidential content` run on the release base is missing or
unsuccessful. Inspect the run summary's evidence JSON, fix `main` or wait for
the required runs on `main` to succeed, and dispatch `Release` again.

### Version collision and readiness failure (`readiness`)

- **Version collision** (`outcome=fail`, `Release <v>: readiness failed`, label
  `release`): `<v>` already exists on one or more release surfaces (git tag,
  GitHub Release, PyPI, or GHCR
  [Sandbox Image](../GLOSSARY.md#using-booley)). Never move a tag or reuse a
  published version. Inspect the colliding surface(s) in the run summary: for
  any published surface, dispatch `Release` with `version` explicitly set to
  the next unused version above the colliding one so `VERSION` advances past it
  (re-running without `version` repeats the collision while `VERSION` stays
  below it). If the sole collision is an unpublished stray draft GitHub
  Release, delete that draft and re-run `Release`.
- **Job failure or cancellation** (`Release: readiness failed` or
  `Release <v>: readiness failed`, label `release`): inspect the `readiness`
  log. For a `"not release base"` error (`main` moved during checkout) or a
  transient API failure before `prepare` opens `release/<v>`, re-run all jobs.

### Prepare (`prepare`)

Opens `Release <v>: prepare failed` (label `release`). Causes include a
`prepare` step failure, confidential-content refusal, an existing `release/<v>`
branch refused by empty force-with-lease, a Docs post-review marker parse error
on a historical merged release PR or digest issue, or a `gh pr create` failure
after the branch was pushed.

Inspect the `prepare` log. If a PR opened, close it so `cleanup-branch` deletes
`release/<v>`; if the branch was pushed without a PR, delete `release/<v>` on
`origin`. Fix the root cause where it lives (on `main`, by repairing corrupted
Docs post-review markers in the named PR or issue body on GitHub, or by
deleting a stale `release/<v>` branch), then dispatch `Release` again. Never
re-run `prepare` alone: it reuses the old readiness decision.

### Candidate validation (`validation`)

Opens `Release <v>: validation failed` (label `release`). `dispatch-validation`
dispatches `Tests` (`test.yml`), `Confidential content`
(`confidential-content.yml`), and `Publish Docker image` (`docker-publish.yml`,
building candidate images and running `PicoRV32 demo flows` without `promote`)
on `release/<v>`. `wait-validation` polls up to 13,800 s (230 min; job timeout
240 min), and `candidate-status` decides (`decide-candidate-validation`) and
sets `booley-release/candidate`.

Inspect the three dispatched runs; never push fixes to `release/<v>`:

- **Real defect:** close the release PR (`cleanup-branch` deletes
  `release/<v>`), fix the defect on `main`, and dispatch `Release` again.
- **`Release` job failure or 240-min cancellation:** if `dispatch-validation`,
  `wait-validation`, or `candidate-status` ended `failure` or `cancelled`, use
  **Re-run failed jobs** on that `Release` run. Never use **Re-run all jobs**
  while the release PR is open: `readiness` will return `outcome=hold`.
- **230-min poll timeout (`status=timed_out`) or flaked dispatched run
  (`outcome=fail`):** `wait-validation`, `candidate-status`, and `notify` all
  exit 0 (`result=success`), so **Re-run failed jobs** has nothing to run.
  Either close the PR and dispatch a fresh `Release` run, or re-run the failed
  job(s) in the dispatched workflow run (keeping its run ID) and then re-run
  only `wait-validation` (if it timed out, so it outputs `status=completed` and
  triggers `candidate-status`) or `candidate-status`
  (`gh run rerun <run-id> --job <job-id>`) to set
  `booley-release/candidate=success` (its completion triggers `approval-gate`).

A dispatched `Confidential content` run on `release/<v>` publishes no
`confidential-content` commit status, so the PR-level `ci-required` and
`confidential-content` checks must also pass on the candidate commit for
`approval-gate` and Mergify.

### Foreign commit (`foreign-commits`)

Opens `Release <v>: foreign-commits failed` (or versionless
`Release: foreign-commits failed` on a `foreign-commits` job failure or
timeout, label `release`). `release-guard.yml` detects any commit other than
the single `booley-release[bot]` candidate that is not verified by
`mergify[bot]`, or any non-Mergify branch event (`head_ref_force_pushed`,
`head_ref_deleted`, `head_ref_restored`, `base_ref_changed`).

Every `fail-release` run (including a transient `foreign-commits` job failure
or cancellation) calls `invalidate-release`, permanently setting
`booley-release/branch-guard` and `booley-release/approval` to `failure` on the
candidate and event commits. Never try to repair or force-push the PR: close it
(`cleanup-branch` deletes `release/<v>` when the PR still targets `main`; if
the PR no longer targets `main` when closed, `cleanup-branch` does not fire so
delete `release/<v>` manually), investigate why the event or guard failure
occurred, apply any needed changes on `main`, and dispatch `Release` again.

### Tag refusal, pre-push failure, and tag push failure (`tag`)

In all three cases the release PR is already merged into `main`, so `VERSION`
is `X.Y.Z` and the selected `changelog.d/` fragments have been deleted. Never
move an existing tag.

- **Tag refusal** (`Release <v>: tag refused`, label `release`, `push`
  skipped): inspect the `decide-tag` refusal reason (approval,
  `booley-release/candidate`, foreign commits, ancestry in `main`, or version
  collision). For a version collision, land at least one changelog fragment in
  `changelog.d/` on `main` first (otherwise `readiness` returns `quiet-skip`
  and `prepare` refuses) and cut `X.Y.(Z+1)`. For an unpublished valid
  candidate, resolve the precondition and finish manually (`prepare-tag` and
  `push-tag`, followed by `wait-publication`, `gather-publication-evidence`,
  `verify-publication`, and on `pass` manual demo repin as in
  [Demo repin](#demo-repin-repin), because manual tagging triggers
  `publish.yml` and `docker-publish.yml` but never triggers
  `Release post-merge` (`.github/workflows/release-post-merge.yml`)), or
  revert/fix on `main` if the merged commit must not ship.
- **Pre-push `tag` job failure** (`Release <v>: tag failed` or versionless
  `Release: tag failed` when `tag` failed in or before `decide`/`prepare-tag`,
  label `release`, `push` skipped): nothing was pushed. Inspect the `tag` log,
  fix the underlying error, and use **Re-run failed jobs** on
  `Release post-merge` (which runs `tag`, `verify`, and `repin` automatically;
  `cleanup-branch` is idempotent and `tag` does not need `release/<v>`).
- **Tag push failure or uncertain tag** (`Release <v>: tag failed`, label
  `release-blocker`, when `push` ran and did not confirm `tagged=true` even
  after `reconcile` ran `push-tag --reconcile-only`): inspect remote state with
  `git ls-remote origin refs/tags/v<v> 'refs/tags/v<v>^{}'`. If absent and
  nothing is published, push once (`prepare-tag` and `push-tag`) and complete
  `wait-publication`, `gather-publication-evidence`, `verify-publication`, and
  manual demo repin ([Demo repin](#demo-repin-repin)). If already on the exact
  candidate commit, verify publication (`wait-publication`,
  `gather-publication-evidence`, `verify-publication`) and complete manual demo
  repin. If on another commit, leave it in place, land at least one changelog
  fragment in `changelog.d/` on `main`, and cut `X.Y.(Z+1)`. Close the
  `release-blocker` issue once resolved.

### Publication failure and timeout (`publication`)

Opens `Release <v>: publication failed` or `Release <v>: publication timed out`
with label `release-blocker` and a `Published surfaces:` summary. `verify`
waits up to 13,200 s (220 min; job timeout 240 min) for the tag-triggered
`publish.yml` and `docker-publish.yml` runs on `v<v>`, then runs
`gather-publication-evidence` and `verify-publication` checking both runs,
`PicoRV32 demo flows`, PyPI `booley-rtl <v>`, published GitHub Release `v<v>`
(body matching `CHANGELOG.md` and five assets: wheel, sdist,
`bwave-v<v>-linux-x86_64.tar.gz` matching `SHA256SUMS` and reporting
`bwave <v>`, `SHA256SUMS`, and `THIRD_PARTY_NOTICES.md`), and both GHCR
Sandbox Images (`booley-sandbox:<v>`, `booley-sandbox-riscv:<v>`).

**Publication is never retried and a tag is never moved.**

Check the live `publish.yml` and `docker-publish.yml` runs plus the issue's
`Reason:` and `Published surfaces:` before assuming a publish failed:

- `Release <v>: publication failed` fires on failed or partial publication, on
  still-running workflows after the 220-min wait (`verify` still runs and
  returns `verdict=fail` with `has not finished`, bypassing the
  `VERDICT != "fail"` timeout branch), on a 240-min `verify` cancellation, and
  when `tag` failed after `reconcile` confirmed `tagged=true`.
- `Release <v>: publication timed out` fires only when `wait_status=timed_out`
  and `verdict != fail`.

If publication workflows are still running, wait for them to finish and run
`gather-publication-evidence` and `verify-publication`. When `verdict=pass`:

- If `tag` succeeded (`needs.tag.result == 'success'`, `tagged=true`) and only
  `verify` timed out or failed transiently (`repin` skipped because `verify`
  did not end with `verdict=pass` and `wait_status=completed`), re-running
  `verify` (not `tag` or `repin` alone) runs `repin` automatically as
  `booley-release[bot]`, then close the `release-blocker` issue.
- If `tag` failed after `reconcile` confirmed `tagged=true`, `needs.tag.result`
  stays `failure` so `repin` skips and re-running `tag` collides and refuses.
  Never re-run `tag`, `repin`, or all jobs on `Release post-merge`; complete
  demo repin manually ([Demo repin](#demo-repin-repin)) and close the
  `release-blocker` issue.

On a genuine partial or failed publication, inspect `Published surfaces:`, fix
the root cause on `main` (ensuring at least one changelog fragment lands in
`changelog.d/` on `main`, since `X.Y.Z` deleted the previous fragments and
`readiness` otherwise returns `quiet-skip`), close the `release-blocker` issue
when ready, and cut `X.Y.(Z+1)`.

### Demo repin (`repin`)

Opens `Release <v>: repin failed` (label `release`, not `release-blocker`,
because `v<v>` is already published and verified). `repin` runs
`repin-demo --push` (`booley-prj-picorv32` `fly/Dockerfile` on
`repin/booley-<v>`), `wait-and-merge-demo-pr` (up to 1,800 s / 30 min),
`update-demo-pins` (`.github/contracts/picorv32-demo.toml` and
`qa/missions/picorv32/MISSION.md` on `demo-pins/booley-<v>`),
`open-demo-pins-pr` (auto-queued by `.mergify.yml` only when
`author = booley-release[bot]`), and `cleanup-demo-branch`
(`delete-branch --allow-open` on `booley-prj-picorv32`, which removes
`repin/booley-<v>` and closes the demo PR on `merge-demo` failure unless the
job was cancelled or `repin` failed before outputting the PR).

Inspect which step failed:

- **Demo PR not merged:** check whether `repin/booley-<v>` still exists in
  `booley-prj-picorv32` (delete it if left behind after a timeout or early
  failure), fix any demo CI failure, and re-run `repin`. To finish locally with
  a personal `GH_TOKEN`, run `repin-demo --push`, wait for demo checks, merge
  the demo PR, and delete `repin/booley-<v>` directly via GitHub or `gh`
  (`wait-and-merge-demo-pr` and `delete-branch` reject PRs not authored by
  `booley-release[bot]`), then continue with the demo-pins steps below.
- **Demo PR already merged, Booley demo-pins PR failed:** do not re-run
  `repin-demo` (it refuses an already-pinned Dockerfile). Take the demo merge
  commit SHA, delete any unreferenced `demo-pins/booley-<v>` branch, switch to
  a new `demo-pins/booley-<v>` branch from `main`, run
  `update-demo-pins --commit <demo_merge_commit>`, commit it
  (`open-demo-pins-pr` pushes `HEAD`), run `open-demo-pins-pr`, and queue the
  PR manually through Mergify (human-authored PRs do not auto-queue).

## Manual release

A manual release runs the same deterministic commands in
`.github/scripts/release.py` and `.github/scripts/release_changelog.py` that
the workflows call. Pass `--help` to any subcommand for exact flags.

| Phase | Script commands |
|---|---|
| Readiness | `release.py gather-readiness-evidence`, `release.py decide-readiness` |
| Preparation | `release.py prepare`, `release.py set-version`, `release.py check-sync`, `release.py open-release-pr`, `release_changelog.py cut`, `release_changelog.py validate`, `release_changelog.py extract` |
| Validation and guard | `release.py dispatch-candidate-validation`, `release.py wait-candidate-validation`, `release.py gather-candidate-evidence`, `release.py decide-candidate-validation`, `release.py set-candidate-status`, `release.py gather-guard-evidence`, `release.py check-foreign-commits`, `release.py decide-foreign-commits`, `release.py invalidate-release`, `release.py decide-approval`, `release.py publish-approval` |
| Tagging and publication | `release.py gather-tag-evidence`, `release.py decide-tag`, `release.py prepare-tag`, `release.py push-tag`, `release.py wait-publication`, `release.py gather-publication-evidence`, `release.py verify-publication` |
| Demo repin, cleanup, and reporting | `release.py repin-demo`, `release.py wait-and-merge-demo-pr`, `release.py update-demo-pins`, `release.py open-demo-pins-pr`, `release.py delete-branch`, `release.py notify` |

Local prerequisites and bot-identity constraints:

- `gather-readiness-evidence` and `gather-tag-evidence` require a `ghs_`,
  `ghp_`, or `gho_` token in `GH_TOKEN` or `GITHUB_TOKEN` with push access (and
  `repo` or `public_repo` scope for `ghp_` / `gho_`). Fine-grained
  `github_pat_` tokens are rejected so draft releases cannot be silently missed.
- `gather-publication-evidence` needs only a read-only token and runs
  `bwave --version` on Linux x86-64 to verify the
  [B-Wave](../../crates/bwave/GLOSSARY.md) archive.
- Pull request and issue write commands require `BOOLEY_LEAK_GUARD_KEY_B64` or
  `BOOLEY_LEAK_GUARD_KEY_DIR` for confidential-content scanning.
- `repin-demo` requires `docker` on `PATH` and, when the git commit identity is
  outside the sealed allowlist, `BOOLEY_LEAK_GUARD_ALLOWED_AUTHORS`.
- **Bot-only vs. personal-token commands:** `open-release-pr`,
  `decide-approval`, `publish-approval`, `decide-tag`,
  `wait-and-merge-demo-pr`, and `delete-branch` assume the `booley-release` App
  identity (`booley-release[bot]`). Opening a `release`-labeled PR on
  `release/<v>` with a personal token creates a PR that `.mergify.yml` refuses
  to queue, `Release guard` and `Release post-merge` ignore, `decide-approval`
  and `decide-tag` refuse, and `release_docs_postreview.py` excludes from
  trusted cut-off records (`gather-guard-evidence` and `gather-tag-evidence`
  also ignore `booley-release/*` statuses not posted by `booley-release[bot]`).
  With a personal token, run `release.py prepare` (or `set-version` /
  `check-sync` / `release_changelog.py`) on an ordinary branch and PR (not
  `release/*` and without the `release` label) to merge through Mergify, then
  run `prepare-tag` and `push-tag`, verify publication with `wait-publication`,
  `gather-publication-evidence`, and `verify-publication`, and finish demo
  repin manually (`repin-demo --push`, merge and delete `repin/booley-<v>` via
  GitHub or `gh`, then `update-demo-pins` and `open-demo-pins-pr` queued
  manually). A non-bot release PR does not advance the trusted Docs post-review
  cut-off.
