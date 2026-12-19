# Booley

Booley is an agentic development environment (ADE) for RTL design and verification,
written in Python: engineers direct sandboxed Developer Agents through
simulation, synthesis, linting, and measurement workflows.

## Repository Rules

- Before modifying Booley code in a new chat, fast-forward local `main` to
  `origin/main` (`git pull --ff-only` in the main checkout), then create a
  worktree and new branch from `main`.
- Keep the main checkout on `main` and clean: make every edit in a worktree,
  and leave no modified or untracked files in the main checkout. Clean up only
  paths you created in this session; report any other untracked path to the
  user and leave it in place (it may hold another workflow's evidence).
- Before creating that worktree, run the Agent Readiness Check's `prepare`
  phase with the intended new branch name:

  ```console
  python3 .github/scripts/agent_readiness.py --phase prepare --branch <branch>
  py -3 .github/scripts/agent_readiness.py --phase prepare --branch <branch>
  ```

  The first spelling is POSIX, the second Windows. Any name Git accepts
  works; a short one such as `feat/<slug>` or `fix/<slug>` is the convention.
  After creating it and before modifying files, run `develop` from the
  intended worktree:
  `python3 .github/scripts/agent_readiness.py` on POSIX or
  `py -3 .github/scripts/agent_readiness.py` on Windows. Treat its reported
  paths, statuses, escalation requirements, and blockers as authoritative.
  Exit zero is not permission to proceed when the aggregate status is
  `escalation-required`; resolve that escalation first. Run remediation only
  for failed checks and verification commands at their reported lifecycle
  point.
- Never run `git stash`: all worktrees share one stash, so concurrent agents
  pop each other's changes. To check a version without your changes, use a
  detached worktree (`git worktree add --detach <path> HEAD`) or a throwaway
  commit.
- Keep worktree branches local. Push a branch or create/update a pull request
  only on explicit request. A request to create/update a PR authorizes its
  required branch push; an implement, edit, or commit request does not.
- For every agent-authored PR creation, title/body edit, comment, or review,
  draft the public text in local files and submit it through
  `python3 .github/scripts/confidential_content_guard.py --repo . publish-pr`.
  It scans and sends the same bytes; see
  `docs/internals/agents/confidential-content.md` for each action.
- For every agent-authored issue creation, title/body edit, comment, or close
  comment, draft the public text in local files. Scan each draft with
  `python3 .github/scripts/confidential_content_guard.py --repo . pr-text --file <draft>`
  before submitting that same text with `gh`. Review PR and issue links and
  attachments for confidential facts the vocabulary cannot match.
- Scan every commit message file together with the staged diff before
  committing it:

  ```console
  python3 .github/scripts/confidential_content_guard.py --repo . commit-msg <message-file>
  ```

  `<message-file>` is the file a `git commit --file` or a hook hands over.
- `main` is protected. Queue or merge a PR only when the user asks to merge it.
  Use the Mergify queue and read `docs/internals/agents/merge-queue.md` before
  queueing, dequeueing, retrying, monitoring, or cleaning up that PR. After
  Mergify reports an authorized merge, delete its local branch and worktree
  and its GitHub branch.
- Read `docs/internals/CODING_PRINCIPLES.md` before writing Python code.
- Gate a major feature or a breaking change behind a Feature Flag, so a patch
  release never carries it. See "Feature Flags and releases" in
  `docs/internals/CONTRIBUTING.md` and
  `docs/adr/0095-gate-major-features-behind-feature-flags.md`.
- Read `docs/internals/DOCS_PRINCIPLES.md` before writing, editing, or
  reviewing docs. For a user doc or the cheatsheet, also read
  `docs/internals/USER_DOCS_PRINCIPLES.md`; its Scope lists those files.
- Ruff findings are repository work: during Python work, fix every finding
  reported across the repository, including pre-existing or unrelated findings.
  Before committing, run the complete Ruff lint command reported by Agent
  Readiness (`ruff.ci-check`) and make it pass; a changed-files-only check is
  insufficient.
- Keep project-specific content in the directory resolved by `booley.core.booley_dir`;
  framework code must not hardcode project paths or names.
- Keep implementation plans under `docs/plans/`. Plans are local-only artifacts
  and must not be committed to version control.

## Documentation Map

- **Architecture:** `docs/internals/ARCHITECTURE.md`
- **Glossaries:** `GLOSSARY-MAP.md` and `docs/GLOSSARY.md`
- **Coding principles:** `docs/internals/CODING_PRINCIPLES.md`
- **Documentation principles:** `docs/internals/DOCS_PRINCIPLES.md` and
  `docs/internals/USER_DOCS_PRINCIPLES.md`
- **ADRs:** `docs/adr/` (rules in `docs/adr/README.md`)
- **Contributing and CI policy:** `docs/internals/CONTRIBUTING.md` and
  `.github/ci/README.md`

## Agent skills

- **Confidential vocabulary:** When changing banned terms or their CI
  configuration, follow `docs/internals/agents/confidential-vocabulary.md`.
- **Issue tracker:** GitHub Issues stores issues and specs. See
  `docs/internals/agents/issue-tracker.md`.
- **Triage labels:** state labels (including `tracker`) and category labels
  (`bug`, `enhancement`, `documentation`). See the Triage labels section of
  `docs/internals/agents/issue-tracker.md`.
- **Agent Briefs:** `ready-for-agent` issues need one. See
  `docs/internals/agents/agent-brief.md`.
- **Domain docs:** Read `GLOSSARY-MAP.md`, then the glossary for each context the
  work touches and the ADRs under `docs/adr/` that cover the area. Name
  concepts as the owning glossary does and leave out each entry's `_Avoid_`
  words; report a missing term instead of coining one. Name any ADR the work
  contradicts. ADR rules: `docs/adr/README.md`.
- **Dependency updates:** Renovate opens update and security PRs. See
  `docs/internals/agents/dependency-updates.md`.
