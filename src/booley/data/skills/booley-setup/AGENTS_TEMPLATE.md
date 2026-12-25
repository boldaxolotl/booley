# AGENTS.md Minimal Template

Use this concise Project-level `AGENTS.md` structure. Keep only facts that change
RTL work; omit unknown or low-value details.

Write it to canonical `<booley_dir>/config/AGENTS.md`; the Project Root
normally gets generated links.

The RISC-V and worktree bullets are conditional; `steps/2-project-config.md`
says when to keep each. The Metric-Driven Development and Booley docs
bullets are unconditional.

```markdown
# AGENTS.md

Root `AGENTS.md` and `CLAUDE.md` normally link to the canonical Booley Directory
guide; editing either link edits that guide. Stage it with
`git add .booley/config/AGENTS.md` (substitute the configured Booley
Directory). Root links remain ignored.

## Project-Specific Instructions

- Project purpose: <one sentence describing what this Project builds.>
- Source ownership: <which paths are primary source, derived source, tests, specs, read-only dependencies, or submodules.>
- Project gotchas: <human-provided rules a future assistant would otherwise miss.>

## Booley-Specific Instructions

- Project-specific Booley data lives in `.booley/`. Keep handoffs and plans there too (`.booley/common/plans/`, `.booley/common/handoffs/`), never in the RTL source
  tree: they are working notes, not project source, and the Booley Directory's ignore rules keep both
  out of Git.
- Inside the Sandbox, use the registered Booley MCP tools for EDA work. Flows this Project disables are not registered (the usual set is `sim`, `lint`, `synth`, `fpga`, and `mutation`; `sim --mode elab-only` is an Elaboration Check); call `booley_status` or `booley targets` for exact wiring. Find the tools in your MCP tool list, not through `$PATH` or `--help`; if code mode hides them, search `ALL_TOOLS` for `mcp__booley__booley_status`.
- If `booley_status` is absent from the MCP tool list, you are on the host and nothing is broken. Point the user to a T3 Code thread: run `booley session up` on the host, open the pairing link it prints in a browser, and start a thread (or, for a shell in the Sandbox, run `booley session enter` after it); do not substitute raw EDA commands.
- At the start of a thread, call `booley_status` and display its status block. The user opens files in an editor on the host, so name a file by its path relative to the checkout, with `:<line>` when useful, and show changes as `git diff` output. In a worktree thread, also say which worktree it is. On the host, the main checkout is the Project Root and T3 Code worktrees are in `t3-worktrees/` in the Main Booley Directory (`.booley/t3-worktrees/` by default).
- Linking run output: When you point a person at a run's output, link its readable log or Markdown report. JSON reports and manifests are for your own use. When a run has no readable log, summarize the result and link nothing.
- Doctor during task work: verify changes with the relevant Booley Flows and, at most, plain `booley doctor`. `booley doctor --deep` belongs to Project Setup, `/booley-heal`, and Booley version changes; do not run it for task work or handoffs. Report findings your change did not cause (pre-existing, host-owned, or Sandbox provisioning) in the handoff instead of fixing them. Never edit `booley.toml`, `.core` files, or `doctor-waivers.toml` to silence such a finding. If the task itself changes project configuration, Targets, dependencies, or the Sandbox, fix the findings it caused or add a narrow, reviewed waiver for a deliberate constraint, and state that deep verification (`/booley-heal`) is due.
- Metric-Driven Development: before measuring a commit with `booley measure`, read `booley cheat --metrics`; it gives the measuring rules and each Target's metrics.
- Booley docs: in the Sandbox, read the offline copies in `/booley-docs/`, which match the installed Booley version, plus `booley cheat`, `booley <command> --help`, and the Booley MCP tool schemas. On the host, use `booley <command> --help` or `https://booley.dev/llms.txt`; that website tracks Booley's `main` branch and may differ from the installed version.
- RISC-V reference docs (ISA, debug specification, ELF psABI) live at `$BOOLEY_RISCV_DOCS`; start with `INDEX.md` there.
- Booley Specialists for deeper RTL work: `coverage_analyst` and `reviewer`. Check that tests catch planted bugs with the `mutation` Flow (`booley flow mutation --target <sim-target>`).
- Another branch or commit: work in a T3 Code thread's worktree, or make one with `git worktree add` and run `booley worktree prepare` in it before anything else; never copy `.booley/`. Commit Project changes first. Pass `work_dir=<worktree path>` to a Flow to use that checkout; project config still comes from the canonical Booley Directory. For QoR against a past commit, prefer `synth`/`fpga` `--baseline <git ref>`.
```
