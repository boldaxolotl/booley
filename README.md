# Booley

**The open-source Agentic Development Environment (ADE) for RTL design and verification**

[![Tests](https://github.com/boldaxolotl/Booley/actions/workflows/test.yml/badge.svg)](https://github.com/boldaxolotl/Booley/actions/workflows/test.yml)
[![PyPI](https://img.shields.io/pypi/v/booley-rtl)](https://pypi.org/project/booley-rtl/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Try the demo](https://img.shields.io/badge/demo-try_in_your_browser-0b5a43)](https://gw.booley.dev/demo)

Booley combines the speed of agentic workflows with strict, deterministic EDA
checks and thorough reviews by engineers and LLMs. Agents get every tool
hardware design needs, safely sandboxed. You get a control panel to orchestrate
them and design metrics taken from the EDA tools' reports, not from an agent's
summary.

**Website:** [booley.dev](https://booley.dev/) for the full feature tour, docs,
and blog.

## What it does

- **Sandboxed agents.** Agents run in the Booley Sandbox, a container that sees
  only your project, with internet access limited to the LLM provider. You can
  leave one running unattended on a long task; it can't touch the rest of your
  machine.
- **One command per job.** Simulate, synthesize, lint, build for FPGA: one short
  command each, for agents and humans, the same whichever EDA tool runs
  underneath (built on open-source
  [FuseSoC](https://github.com/olofk/fusesoc)). Booley reads the numbers out of
  the tool's reports, so no agent spends tokens on ad-hoc scripts or misreads a
  log.
- **Many agents at once.** Run several Claude Code and Codex agents side by side
  in Booley UI, a web interface in your browser built on open-source [T3
  Code](https://github.com/pingdotgg/t3code). Each agent works in its own git
  worktree and branch, so they never overwrite each other.
- **Memory-aware scheduling.** A built-in scheduler learns how much memory each
  simulation or synthesis run needs and starts as many together as your machine
  can hold. Several agents can launch EDA tools at once without running the
  machine out of memory.
- **Design metrics with limits.** Set limits on area, timing, coverage, lint
  findings, cycle counts or mutation score. One command measures a commit
  against all of them and writes a report, so a change that cuts area but halves
  Fmax fails instead of slipping through.
- **Waveform queries.** The agent asks questions of real simulation traces
  ("when did `data_o` equal `0xDEADBEEF`?") and can open a scoped waveform view
  for you in Booley UI. Without these queries, an agent can't read a waveform
  file and has to reason about a complex bug from the code alone, which is
  error-prone.
- **Mutation testing.** Booley plants small bugs in the RTL and counts how many
  the testbench catches. The resulting mutation score gives the agent a number
  to improve its testbench against.
- **Independent reviewers.** AI reviewers that didn't write the code follow
  guides written by hardware engineers, covering common RTL bugs, style rules
  and typical optimization opportunities. They catch bugs and rule violations
  that deterministic EDA tools can't.

## Quick Start

Two ways in, ordered by how much you want to invest:

1. **[Demo](#demo).** Try Booley on a small RISC-V CPU in your browser, with
   nothing to install.
2. **[Your own project](#your-own-project).** Full integration on your own RTL.

### Demo

**[Open the demo](https://gw.booley.dev/demo)** and sign in with GitHub. You get
a machine of your own for up to 90 minutes, with Booley UI open on the PicoRV32
RISC-V core and an agent on a sponsored model. [About the
demo](https://booley.dev/demo/) has the limits, how to use your own API key, and
what Booley keeps.

To run the same project on your machine, [install Booley](#installation), then
follow [its README](https://github.com/boldaxolotl/booley-prj-picorv32#readme).

### Your own project

After you [install Booley](#installation):

1. Run `booley init` in your RTL repository to make it a Booley Project.
2. Run `/booley-setup` in your Claude Code or Codex chat. It plans the setup
   with you, gives you a link to sign in to your agent in Booley UI, and
   finishes the setup.
3. Commit what setup wrote. Then start a thread on a new worktree in Booley UI
   and give the agent its first task.

The [Setup guide](https://booley.dev/docs/setup/) has every step.

## Installation

Booley runs on Windows and Linux (macOS is not supported) for SystemVerilog
or Verilog designs. It needs Python 3.11+, Git, Docker, a Claude Code or Codex
CLI, and a web browser. With
[pipx installed](https://pipx.pypa.io/latest/how-to/install-pipx.html):

```bash
pipx install booley-rtl
booley bootstrap
```

The [Install guide](https://booley.dev/docs/install/) has the full
requirements, upgrade steps, and what `booley bootstrap` does.

**Next:** [try the demo](#demo) or [set up your own project](#your-own-project).

## Supported EDA Tools

Current integrations:

- **Simulate / elaborate** — Verilator, Icarus Verilog; cocotb testbenches supported
- **Lint** — Verilator, Verible
- **ASIC synthesis** (PPA estimate, not tape-out) — logical Yosys or physical Yosys + OpenROAD
- **Waveform debug** — `bwave` queries and scoped waveform views in Booley UI's
  preview panel
- **FPGA implementation** — AMD Vivado
- **Coming soon** — Synopsys VCS, Cadence Xcelium

For exact versions, provisioning, trace support, and platform constraints, see
**[Supported EDA tools](https://booley.dev/docs/supported-eda-tools/)**.

## Documentation

- [Architecture](https://booley.dev/docs/architecture/)
- [Setup](https://booley.dev/docs/setup/)
- [Usage](https://booley.dev/docs/usage/)
- [Metric-Driven Development](https://booley.dev/docs/metric-driven-development/)
- [Flow reference](https://booley.dev/docs/flow-reference/)
- [Supported EDA tools](https://booley.dev/docs/supported-eda-tools/)
- [Limitations](https://booley.dev/#limitations)
- [How Booley is built](https://booley.dev/#how-it-is-built)

## Contributing

Booley is still early, so the most useful contribution is trying it and
reporting what works, what doesn't, and what you want next. Tell
**`/booley-feedback`** in your Developer Agent chat; it collects Booley version
and environment details, omits private project names and paths, and drafts a
GitHub issue for you to review and submit manually. Opinions need no
reproduction, and Booley never sends anything automatically
([feedback guide](https://booley.dev/docs/usage/#when-booley-itself-misbehaves)).

Code and documentation contributions are welcome; see [CONTRIBUTING.md](https://github.com/boldaxolotl/Booley/blob/main/docs/internals/CONTRIBUTING.md). Please keep feedback technical and specific; broader debates about AI's effects on society or employment are outside the project's scope.

For suspected vulnerabilities, follow the private reporting process in [SECURITY.md](https://github.com/boldaxolotl/Booley/blob/main/SECURITY.md) instead of opening a public issue.

## Acknowledgments

Booley stands on a lot of other people's work. Thank you to:

- **[Theo Browne](https://t3.gg) and the team at
  [Ping](https://github.com/pingdotgg)**, for
  [T3 Code](https://github.com/pingdotgg/t3code), the open-source agent
  control plane that powers Booley UI. T3 Code handles the agent
  orchestration: worktree management, one interface across agent CLIs such as
  Claude Code and Codex, terminals, and the preview panel that holds the
  dashboard. Its managed policy lets Booley lock it down for the Sandbox. Thank
  you for building it in the open.
- **The authors of [Edalize](https://github.com/olofk/edalize) and [FuseSoC](https://github.com/olofk/fusesoc)**, and especially their lead maintainer, Olof Kindgren, for the framework that makes Booley's whole idea of a simple, unified CLI-over-EDA interface possible.
- **The author of [vcdvcd](https://github.com/cirosantilli/vcdvcd), Ciro Santilli**, for the VCD-parsing work that seeded the `bwave` idea.
- **The author of [wavepeek](https://github.com/kleverhq/wavepeek)**, another neat waveform-to-CLI EDA tool, for the clean top-level CLI interface that inspired `bwave`'s top-level CLI (the internals started well before wavepeek and are quite different).
- **The authors of [Yosys](https://github.com/YosysHQ/yosys), [Verilator](https://github.com/verilator/verilator), [Icarus Verilog](https://github.com/steveicarus/iverilog), [Verible](https://github.com/chipsalliance/verible), and [sv2v](https://github.com/zachjs/sv2v)**, for the excellent open-source EDA tools that make Booley possible at all.
- **[Matt Pocock](https://www.aihero.dev/)**, for his great agentic software engineering techniques, which shaped how Booley's agents are built and driven.

## License

Apache 2.0. See [LICENSE](https://github.com/boldaxolotl/Booley/blob/main/LICENSE) for details.
