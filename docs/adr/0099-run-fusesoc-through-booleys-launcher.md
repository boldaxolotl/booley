# Run FuseSoC through Booley's launcher

Status: accepted (2026-12-02)

Decided in [#6366](https://github.com/boldaxolotl/booley/issues/6366).

## Context

A Flow sometimes needs one FuseSoC run to differ from the Project's cores: a
tool option added or an authored one removed (tracing, coverage), or a file or
include directory added (a bridge, a dump module). FuseSoC cannot add files or
remove authored options from its command line, and editing or copying the cores
would change what the engineer wrote.

## Decision

- **Booley runs every FuseSoC command through its launcher**
  (`booley.fusesoc.launcher`), a script run by path with `python -P`, so its
  directory is not put on `sys.path`.
- **The launcher applies an option patch** to one run: tool options to add,
  authored options to remove, and files or include directories to add, by
  absolute path. It replaces FuseSoC's `Edalizer` for the process with a
  subclass that applies the patch after FuseSoC's own filters of the build
  description (EDAM) and before the backend configures; the Project's cores
  stay unchanged.
- **The patch is a leading command-line option**, not an environment variable:
  a recorded command explains itself, and nothing leaks into generators or
  hooks. The rest of the command line is FuseSoC's own.
- **Booley confirms the patch** in the parsed build description and fails the
  run naming the Target when it is absent. The patch is part of the
  build-reuse key.
- **The ignored directories keep a stale copy from replacing a core.** The
  launcher replaces FuseSoC's `CoreManager` with a subclass that adds the
  directories Booley's own discovery skips to each library walk, beside the
  user's FuseSoC `ignored_dirs`, and registers no library inside one. Setup
  thus does not depend on the `FUSESOC_IGNORE` marker, which protects FuseSoC
  runs started by hand. The list travels in a JSON file named by the leading
  `--ignored-dirs-file` option, because a large tree's list can outgrow one
  argument. Setup writes it outside the Project Root and deletes it after the
  run, so a recorded setup command names a file that is gone; a preview omits
  it.
- **The launcher imports only FuseSoC, the standard library, and its sibling
  simplesat shim**: it runs where `booley` cannot be imported (a Measured
  Commit's environment, a checkout run's preflight). An architecture test
  enforces it.

## Consequences

- This is an accepted exception to coding principle 3 (no monkey-patching in
  production code), limited to the `Edalizer` and `CoreManager` replacements
  in the launcher process. Tests on the pinned FuseSoC guard it: a FuseSoC
  update fails the version test first, and real runs check that the patch
  reaches the build description.
- A temporary second exception loads simplesat on Python 3.15 in the launcher
  and in any process that imports `booley.fusesoc`, until simplesat releases
  its fix (#7146).

## Considered options

- **Environment variables for the patch**: they reach generators and hooks, and
  a recorded command no longer says what it ran.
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
- **Overlay cores** written into the Project under a renamed core name
  (VLNV): the Project tree would change.
