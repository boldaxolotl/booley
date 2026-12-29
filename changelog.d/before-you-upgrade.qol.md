- **Before you upgrade.** This patch removes some commands, options and report
  fields. If you upgrade from a version before 0.6.0, install 0.6.0 first and run
  `booley init` and one Flow there: 0.6.1 no longer cleans up what older versions
  left in a Project.
  - **`bwave` on the host.** pip no longer installs a `bwave` command. In the
    Sandbox, `bwave` is now the native binary. Replace
    `bwave query <subcommand>` with `bwave <subcommand>`, `bwave open` with
    `bwave gui`, and retired mode flags such as `--find` with the subcommand of
    the same name. An older Sandbox image must be rebuilt
    ([#8300](https://github.com/boldaxolotl/booley/issues/8300)).
  - **`synth` and `fpga` JSON reports.** The per-Target reports hold only the
    `implementation` object; the duplicate top-level fields are gone. In
    scripts, read `passed` from `status.passed`, `area_kge` and `lut_count` from
    `metrics`, `latches` from `conditions`, and baseline numbers from
    `comparison.baseline.metrics`, all under `implementation`
    ([#7831](https://github.com/boldaxolotl/booley/issues/7831)).
  - **Specialist `--max-turns`.** Removed from every `booley specialist`. Delete
    it from scripts; `--timeout` still limits each model call. The reviewer no
    longer stops at 30 turns on Claude Code
    ([#7736](https://github.com/boldaxolotl/booley/issues/7736)).
  - **`booley coverage convert-waivers`.** Removed. Convert any v1 coverage
    waiver file with 0.6.0 before you upgrade; 0.6.1 refuses it
    ([#7816](https://github.com/boldaxolotl/booley/issues/7816)).
  - **Unknown names in `booley.toml`.** An unknown table or key now fails Doctor,
    and an unknown key in tables such as `[project]`, `[jobs]` or
    `[flows.<name>]` stops the commands that read it. Delete the names Doctor
    lists ([#7817](https://github.com/boldaxolotl/booley/issues/7817)).
  - **Interrupted simulations.** A run started by 0.6.0 or earlier whose build
    finished cannot be resumed. Finish it before you upgrade, or start again with
    the command Booley prints.
  - **Leftover Run Views.** Booley now removes a Run View as soon as its attempt
    ends, and no longer keeps failed ones. When no simulation is running, delete
    the old ones with
    `rm -rf .booley/build/sim-runs .booley/build/simulation-run-locks/retention.lock`
    ([#7821](https://github.com/boldaxolotl/booley/issues/7821)).
  - **Custom MCP endpoints.** `McpToolResult` no longer has `lines_added` and
    `lines_removed`, and `code_modifying` has no effect
    ([#8122](https://github.com/boldaxolotl/booley/issues/8122)).
  - **Leftovers from before 0.6.0.** If you skip 0.6.0, clean up by hand. Move
    `.booley/config/cores/*.core` and the files they need into the RTL repository
    (Doctor fails while they are there). Archive `.booley/.git` before you remove
    it: older measured runs need its commits. Then delete
    `.booley-projected-*.core` files, Booley's Git hooks,
    `.booley/.managed/project-git-hooks.pyz`, any generated
    `.devcontainer/devcontainer.json`, `/.booley` lines in `.git/info/exclude`,
    and `stealth.*` entries in `doctor-waivers.toml`
    ([#6357](https://github.com/boldaxolotl/booley/issues/6357),
    [#7815](https://github.com/boldaxolotl/booley/issues/7815)).
