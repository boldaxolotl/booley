# Run FuseSoC through Booley's launcher

Status: accepted (2026-12-02)

Decided in [#6322](https://github.com/boldaxolotl/booley/issues/6322), the
first step of [#6321](https://github.com/boldaxolotl/booley/issues/6321).

## Context

FuseSoC resolves a local core's fileset paths against the directory of its
`.core` file (the core root; the directory its file paths resolve against is
the fileset root, which defaults to the same). A Stealth core lives in the
Booley Directory (the Stealth core root) but names files of the Project, so
FuseSoC fails with `Cannot find <path>`. FuseSoC has no option to root a
core's files elsewhere, and a copy of the Project into the Booley Directory
would be stale and large.

## Decision

- **Booley runs FuseSoC through its own launcher** (`booley.fusesoc.launcher`)
  for every run: a script run by path with `python -P`, so its directory is
  not put on `sys.path`. A local core found under the Stealth core root gets
  its fileset root at the Project Root and keeps its core root. A `provider:`
  core and a core outside the Stealth core root keep FuseSoC's roots.
- **The roots and the option patch are leading command-line options**, not
  environment variables: a recorded command explains itself, and nothing leaks
  into generators or hooks. The rest of the command line is FuseSoC's own.
- **The ignored directories keep a stale copy from replacing a core.** Booley's
  core library plan lists, per library, the directories its own discovery
  skips. The launcher replaces FuseSoC's `CoreManager` for the process with a
  subclass that adds the directories of the closest mapped library root (every
  root's, for a library above them) to each library walk, beside the
  `ignored_dirs` of the user's FuseSoC configuration, and registers no library
  inside one. Setup therefore does not depend on the `FUSESOC_IGNORE` marker,
  which protects FuseSoC runs started by hand. The directories travel in a JSON
  file named by the leading `--ignored-dirs-file` option, because a large
  tree's list can outgrow one argument. Setup writes it outside the Project
  Root and deletes it after the run, whatever the outcome, so a recorded setup
  command names a file that is gone; a preview omits it.
- **The launcher also applies an option patch** to one run: tool options to
  add, authored options to remove, and files or include directories to add,
  by absolute path. It replaces FuseSoC's `Edalizer` for the process with a
  subclass that applies the patch after FuseSoC's own EDAM filters and before
  the backend configures; the Project's cores stay unchanged. A patch alone
  runs the launcher without the roots. Booley confirms the patch in the
  parsed build description and fails the run naming the Target when it is
  absent. The patch is part of the build-reuse key.
- **The rule is a subclass of FuseSoC's `CoreDB`**, its registry of cores. The
  launcher replaces `CoreDB` with it for the process; in-process callers
  assign the subclass to their `CoreManager` instead. Directories are compared
  by identity, not spelling, so a symlinked Booley Directory and a
  case-insensitive file system behave as the plain case.
- **The launcher imports only FuseSoC, the standard library, and its sibling
  simplesat shim**: it runs where `booley` cannot be imported (a Measured
  Commit's environment, a checkout run's preflight). An architecture test
  enforces it.
- **Running `fusesoc` by hand against Stealth cores is unsupported.**

## Consequences

- This is an accepted exception to coding principle 3 (no monkey-patching in
  production code), limited to the launcher process. Contract tests on
  the pinned FuseSoC guard it: a FuseSoC update fails the version test first,
  and a test fails if FuseSoC ever resolves a Stealth core without the
  launcher, which then may no longer be needed. The same holds for the
  `Edalizer` and `CoreManager` replacements and option patching.
- A temporary second exception loads simplesat on Python 3.15 in the launcher
  and in any process that imports `booley.fusesoc`, until simplesat releases
  its fix (#7146).
- A file that exists beside a Stealth core wins in FuseSoC's export, which
  looks in the core root first. Stealth cores must not carry such files.

## Considered options

- **Environment variables for the roots**: they reach generators and hooks, and
  a recorded command no longer says what it ran.
- **Rewriting each core's file paths** into absolute paths before the run: the
  cores on disk would differ from the ones the engineer wrote.
- **The ignored directories inline** as one JSON option: Linux limits one
  argument to 128 KiB and Windows a command line to 32,767 characters.
- **Relying on the `FUSESOC_IGNORE` marker** for setup: it is absent until
  `booley init` and does not cover `build`.
- **A fork of FuseSoC**: Booley would carry and release it.
- **FuseSoC backend arguments** for the patch: FuseSoC splits them at spaces,
  and they cannot remove authored options or add files.
- **An EDAM filter** (`--filter`): it needs a module planted in FuseSoC's
  package and a FuseSoC argument, and runs before the patch point, so a
  later filter could undo the patch.
- **Overlay cores** written into the Project under a renamed VLNV: the
  Project tree would change.
