# Run FuseSoC through Booley's launcher

Status: accepted (2026-12-02)

Decided in [#6322](https://github.com/boldaxolotl/booley/issues/6322), the
first step of [#6321](https://github.com/boldaxolotl/booley/issues/6321).

## Context

A Flow sometimes needs one FuseSoC run to differ from the Project's cores: a
tool option added or an authored one removed (tracing, coverage), or a file or
include directory added (a bridge, a dump module). FuseSoC cannot add files or
remove authored options from its command line, and editing or copying the cores
would change what the engineer wrote.

## Decision

- **A run with an option patch goes through Booley's launcher**
  (`booley.fusesoc.launcher`), a script run by path with `python -P`, so its
  directory is not put on `sys.path`. A run without one starts FuseSoC
  directly.
- **The launcher applies the patch** to that one run. It replaces FuseSoC's
  `Edalizer` for the process with a subclass that applies the patch after
  FuseSoC's own EDAM filters and before the backend configures; added files
  are named by absolute path and the Project's cores stay unchanged.
- **The patch is a leading command-line option**, not an environment variable:
  a recorded command explains itself, and nothing leaks into generators or
  hooks. The rest of the command line is FuseSoC's own.
- **Booley confirms the patch** in the parsed build description and fails the
  run naming the Target when it is absent. The patch is part of the
  build-reuse key.
- **The launcher imports only FuseSoC and the standard library**: it runs
  where `booley` cannot be imported (a Measured Commit's environment, the
  preflight of a checkout run). An architecture test enforces it.

## Consequences

This is an accepted exception to coding principle 3 (no monkey-patching in
production code), limited to the `Edalizer` replacement in the launcher
process. Tests on the pinned FuseSoC guard it: a FuseSoC update fails the
version test first, and real runs check that the patch reaches the build
description.

## Considered options

- **Environment variables for the patch**: they reach generators and hooks, and
  a recorded command no longer says what it ran.
- **A fork of FuseSoC**: Booley would carry and release it.
- **FuseSoC backend arguments** for the patch: FuseSoC splits them at spaces,
  and they cannot remove authored options or add files.
- **An EDAM filter** (`--filter`): it needs a module planted in FuseSoC's
  package and a FuseSoC argument, and runs before the patch point, so a
  later filter could undo the patch.
- **Overlay cores** written into the Project under a renamed VLNV: the
  Project tree would change.
