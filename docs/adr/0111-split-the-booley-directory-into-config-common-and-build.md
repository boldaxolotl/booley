# Split the Booley Directory into `config/`, `common/` and `build/`

Status: accepted (2026-12-10).

## Context

[ADR 0082](0082-let-t3-code-own-worktrees.md) classifies Booley Directory
paths only in a table; on disk the classes mix and config sits beside state.
`.booley/.gitignore` needs a pattern list that already misses Common paths,
users cannot tell what to commit, and about 50 call sites build paths inline.

## Decision

- **Three folders, one class each.** `config/` holds the **Booley Config**.
  `common/` holds the **Common Booley State**, only in the Main Booley
  Directory. `build/` holds the **Build Booley State**, per checkout and never
  copied. The Booley Directory itself, and `BOOLEY_DIR`, still name the
  `.booley/` root. ADR 0082's Common/Checkout split and Snapshot semantics
  stand; only where the classes live changes.
- **`t3-worktrees/` stays at the root.** T3's managed policy locks
  `/booley/t3-worktrees`, and Git and T3 record worktree paths under it.
- **Each unversioned folder ignores itself** with an untracked `.gitignore`
  of `*`, so it never reaches a clone. Whatever creates `common/`, `build/` or
  `t3-worktrees/` writes that file before the first state write. The pattern
  list, its `init` backfill and Doctor's `project.gitignore` check go away.
- **One helper per path**, landed first on today's layout with the
  misclassified writers fixed. Behavior keyed on physical location, such as
  Specialist Source Isolation's disposable copies, moves with its paths.
- **Ships in 0.6.0 without a Feature Flag**, as ADR 0095 allows while a
  minor release is being prepared; a flag would live in `booley.toml`.

## Migration

- **Layout detection precedes config loading.** Booley classifies the
  selected Booley Directory as old, new or half-moved by its markers, at the
  home directory too, before reading config.
- **Live Projects move by hand, guided by Doctor.** Booley keeps one old→new
  path map. On an old layout every command except `booley doctor` refuses;
  Doctor reports one `project.layout` FAIL whose fix lists the map as steps,
  and `booley-heal` follows them. Preconditions: no Jobs running, and no
  registered Git worktree under a moving path (`worktrees/`); those are
  removed or relocated with Git first. Tracked config moves with `git mv`,
  staged, not committed; Common state moves whole; Build Booley State is
  deleted. A half-moved layout gets its own FAIL naming what is left.
- **Path references are the user's to fix.** Moving `cores/` changes what
  `.core` fileset paths relative to the core mean; Booley does not rewrite
  them. Doctor's steps tell the user to rebase them, along with hook or tool
  scripts that find the Project Root by counting parent directories instead
  of reading `BOOLEY_PROJECT_ROOT`. Booley-Directory-relative config keys,
  such as coverage waiver directories, resolve under `config/`.
- **History is read through one lookup.** Code that reads an old commit from
  Git (measurement keys, evidence) asks one function where that commit keeps
  its config, which knows both layouts. Live checkouts read only the new one.
- **Exports are normalized before anything is overlaid.** A `--baseline` or
  measurement export of an old commit applies the map first, then the
  Snapshot overlay, so the commit's own config wins. An old commit with
  `cores/` in the Booley Directory is refused as a baseline or measurement
  target; evidence already recorded for it stays readable.
- **Linked worktrees rebase.** On a pre-move branch the refusal says to
  rebase onto the migrated `main`: migrating on two branches causes
  rename/rename conflicts.

## Rejected alternatives

- **Untangle the mixed folders, or keep config at the root.** Either still
  migrates, and config would still sit beside state.
- **Common state in Git's common dir or XDG.** It would need writable Sandbox
  access outside the existing `/booley` state mount.
- **An automatic migrate command.** Committed files and live Job state move
  more safely as reviewed steps.
- **Read both layouts in live checkouts.** A second reader doubles every path
  lookup for as long as old Projects exist.
- **Keep `cores/` at the root, or rewrite `.core` paths.** The first breaks
  "config lives in `config/`"; the second edits users' committed YAML in
  every export and misses globs and computed paths.
