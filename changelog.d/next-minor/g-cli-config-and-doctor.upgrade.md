- **Removed CLI flags, legacy names, Doctor checks, and MCP changes.**
  - **Host vs. Sandbox Doctor:** `booley doctor` runs only in the Sandbox; use
    `booley host doctor` on the host or `booley session enter -- booley doctor`.
  - **CLI flags:** Use `-C`/`--project` (not `--project-root`/`-p`/`--work-dir`),
    `--timeout <duration>` in seconds (not `--timeout-ms`), `booley cheat
    --project-files` (not bare `--project`), `booley flow sim --mode
    elab-only`/`elab-only-standalone` (not `--elab-only`/`--build-only`/
    `--standalone`), and `booley projects [--json]` (not `booley eda grant
    list`).
  - **Legacy names:** `asic_synthesize`, `fpga_impl`, and `simulate` fail
    everywhere (use `synth`, `fpga`, `sim`,
    [#7381](https://github.com/boldaxolotl/Booley/issues/7381)). `bwave` v0.1
    mode flags (`--list`, `--wave`, `--at`, etc.) are removed (use subcommands
    `list`, `wave`, `value --at`, `signal`, `list --tree`,
    [#7382](https://github.com/boldaxolotl/Booley/issues/7382)).
  - **Config and images:** `booley feedback` CLI / Findings Log removed (use
    `/booley-feedback` in chat; delete `[feedback]`,
    [#6852](https://github.com/boldaxolotl/Booley/issues/6852));
    `[project].protected_inputs` is refused (delete it,
    [#7486](https://github.com/boldaxolotl/booley/issues/7486)); `booley
    projects prune-keepers` and `booley-issued-*:session` keeper tags removed
    (prune with `docker image rm`); symlinks inside `.booley/docker/` are
    refused ([#6765](https://github.com/boldaxolotl/booley/issues/6765)); images
    without schema-1 labels rebuild once
    ([#7372](https://github.com/boldaxolotl/booley/issues/7372)).
  - **Doctor and MCP:** Retired static-source Doctor checks
    (`sim.pass-sentinel-missing`, `sim.trace-unavailable`,
    `sim.trace-dump-undeclared`, `core.icarus-sv-mode-missing`,
    `core.interface-toplevel`, `core.security-scope-advisory`; remove stale
    waivers, [#6762](https://github.com/boldaxolotl/booley/issues/6762),
    [#6981](https://github.com/boldaxolotl/booley/issues/6981)). `booley cheat`
    no longer splices project-local MCP tools, MCP no longer hot-reloads custom
    tool schemas (restart server/Sandbox after schema/config edits), and
    oversized (>64 KB) `synth`/`fpga` MCP responses return `reports: [],
    truncated: true` with `artifacts` file paths
    ([#6866](https://github.com/boldaxolotl/Booley/issues/6866)).
