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

- **Booley runs FuseSoC through its own launcher** (`booley.fusesoc.launcher`),
  a script run by path with `python -P`, so its directory is not put on
  `sys.path`. A local core found under the Stealth core root gets its fileset
  root at the Project Root and keeps its core root. A `provider:` core and a
  core outside the Stealth core root keep FuseSoC's roots.
- **The roots are leading command-line options**, not environment variables:
  a recorded command explains itself, and nothing leaks into generators or
  hooks. The rest of the command line is FuseSoC's own.
- **The rule is a subclass of FuseSoC's `CoreDB`**, its registry of cores. The
  launcher replaces `CoreDB` with it for the process; in-process callers
  assign the subclass to their `CoreManager` instead. Directories are compared
  by identity, not spelling, so a symlinked Booley Directory and a
  case-insensitive file system behave as the plain case.
- **The launcher imports only FuseSoC and the standard library**: it runs
  where `booley` cannot be imported (a Measured Commit's environment, the
  preflight of a checkout run). An architecture test enforces it.
- **Running `fusesoc` by hand against Stealth cores is unsupported.**

## Consequences

- This is an accepted exception to coding principle 3 (no monkey-patching in
  production code), limited to the launcher process. Contract tests on
  the pinned FuseSoC guard it: a FuseSoC update fails the version test first,
  and a test fails if FuseSoC ever resolves a Stealth core without the
  launcher, which then may no longer be needed.
- A file that exists beside a Stealth core wins in FuseSoC's export, which
  looks in the core root first. Stealth cores must not carry such files.

## Considered options

- **Environment variables for the roots**: they reach generators and hooks, and
  a recorded command no longer says what it ran.
- **Rewriting each core's file paths** into absolute paths before the run: the
  cores on disk would differ from the ones the engineer wrote.
- **A fork of FuseSoC**: Booley would carry and release it.
