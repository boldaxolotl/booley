- **Doctor.** `booley doctor --deep` proves the lint fail path with a built-in bad
  file, so you can remove a `lint_selftest_bad` Target from your Project;
  `booley init --scaffold` no longer writes one. An Agent CLI you don't use is a
  note, not a warning, while the other one is usable. An unset
  `[sandbox].memory` is a note when ASIC synthesis and FPGA are off.
- **`booley init` and `booley bootstrap`.** `booley init` no longer fails while the
  Project's Sandbox is running; it tells you to run `booley session refresh`. It
  no longer stops at a root `AGENTS.md` or `CLAUDE.md` it did not create: it keeps
  a differing file that Git tracks, with a warning, and replaces an untracked one
  with a link to `.booley/config/AGENTS.md`. `booley bootstrap` no longer takes
  over a skill link that points at another Booley checkout.
- **Sessions and image builds.** Commands wait up to about 2 seconds for another
  Booley command before they print a "busy" message. A slow Docker query is
  retried once. Image builds run fewer compiler jobs on a machine with little
  memory per CPU. On Linux and macOS, `booley session enter` ends by the signal
  that interrupted it, so a calling script sees the interruption.
- **Docs.** The [CLI reference](https://booley.dev/docs/cli-reference/) lists every
  public command's options. The user guide is shorter: Features, Specialists and
  Worktrees are folded into other pages, and the old addresses redirect. The site
  publishes `llms.txt` and `llms-full.txt` for agents.
