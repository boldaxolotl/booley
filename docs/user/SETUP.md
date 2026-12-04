# Setup

This guide connects Booley to a specific RTL project. Before you start, finish
[Install](INSTALL.md), including Host Bootstrap, and sign in to your Claude Code
or Codex CLI on the host.

Setup has two parts:

1. **Project Initialization** (`booley init`) makes your codebase a Booley
   Project. It is a plain CLI command that you run in a host terminal; no agent
   is involved.
2. The **`booley-setup` skill** completes design-aware Project Setup. Your
   Claude Code or Codex agent runs it: it starts in your chat on the host and
   finishes in Booley UI. Host Bootstrap already installed it, and this guide
   hands off to it (see [The `booley-setup` skill](#the-booley-setup-skill)
   below).

Two paths, one sequence: Install, `booley init`, then `/booley-setup` on the
host (`/booley-setup new` for a new IP). They differ only in the skill mode:

- **A new IP, from scratch.** The easy path. Every flow is green by
  construction with the built-in Booley Flows, so you skip the feasibility triage
  entirely: `/booley-setup new` asks the design choices and writes a working,
  wired-together starter project, and drives it to a green
  `booley doctor` (Booley's built-in health check, explained at
  [Step 4](#porting-an-existing-project-plan-then-execute)).
- **An existing RTL project (a port).** The harder path: a per-flow feasibility
  triage and hand-authored config (a `.core` is usually a mechanical
  restatement of the filelists you already have). See [Ports](#ports) for
  open-source IPs that have gone through this path.

Both paths begin with host-side Project Initialization, then use their own skill mode.
[Project files](#project-files) lists the files setup writes and where each is
documented, and [Projects on this machine](#projects-on-this-machine--host)
covers listing and forgetting Projects. See also
[FLOW-SIM.md](FLOW-SIM.md#passfail-sentinels-and-cycle-counts)
for sentinels (the log-pattern strings that decide a simulation's pass/fail
verdict) and [SANDBOX.md](SANDBOX.md#commercial-eda-provisioning) for EDA
provisioning.

> An agent session can follow this file too. The [context map](../../GLOSSARY-MAP.md)
> points to the definition of any Booley term you hit here.

## Ports

Booley has been set up end to end on these open-source designs, using their
upstream RTL and testbenches with no source restructuring and almost no
testbench edits:

| Design | What it is | Upstream build | Public Booley project |
|---|---|---|---|
| [PicoRV32](https://github.com/YosysHQ/picorv32) | Small RV32 CPU core | Makefile | [booley-prj-picorv32](https://github.com/boldaxolotl/booley-prj-picorv32) |
| [Caliptra](https://github.com/chipsalliance/caliptra-rtl) | Hardware root of trust: SoC with a RISC-V core and firmware | Verilator testbench and firmware scripts | [booley-prj-caliptra](https://github.com/boldaxolotl/booley-prj-caliptra) |
| [Ibex](https://github.com/lowRISC/ibex) | RV32 CPU core | FuseSoC | — |
| [biRISC-V](https://github.com/ultraembedded/biriscv) | Dual-issue RV32 CPU core | Makefiles | — |
| [OpenC910](https://github.com/XUANTIE-RV/openc910) | Out-of-order RV64GC core, 415 K LOC | Vendor test runner | — |
| [verilog-pcie](https://github.com/alexforencich/verilog-pcie) | PCIe interface IP | cocotb under pytest | — |
| [taxi](https://github.com/fpganinja/taxi) | 10G Ethernet MAC | cocotb under pytest | — |

**Use the public projects as references.** Each one is a complete Booley
Directory (the `.booley/` that setup produces) published as its own
repository. When you set up your own design, compare your
[`booley.toml`](CONFIG.md), [`.core` files](TARGETS.md), and
[`tests.toml`](TESTS.md) with theirs. PicoRV32 is the small one; Caliptra shows a large SoC with firmware
tests.

The upstream build systems have nothing in common, which is the useful part:
the real requirement is just RTL that some EDA tool can already build. If your
project clears that bar, the [`booley-setup`](#the-booley-setup-skill) skill can
adapt it.

## Initialize the Project · host

**For an existing project, commit or stash your changes first** (a fresh clone
is best).

<details markdown>
<summary>On Windows</summary>

If the checkout has CRLF line endings, which is common with Git for Windows,
the Linux container sees every file as modified. Init converts them to LF and
turns off Git's line-ending conversion for the repository
(`core.autocrlf=false`, `core.eol=lf`); it refuses to convert on a dirty tree.
Don't fix it by hand: `git checkout -- .` keeps the CRLF endings. See
[Windows support](FEATURES.md#windows-support).

</details>

The command is the same for both paths:

```bash
cd your-rtl-project            # an existing project, or an empty repo for a new IP
booley init
```

For a new IP, start from an empty repo (`mkdir my_ip && cd my_ip && git init`).
When init finds no RTL, its closing advice points you at `/booley-setup new`.

Init asks which default Agent CLI (`claude` or `codex`) this project uses;
press Enter to accept `claude`. It records the auth policy (`subscription` or
`api_key`) itself from the credentials it finds for each CLI; see
[Sign-in and billing](#sign-in-and-billing). Pass either choice as a flag to
skip the detection or the question:

```bash
booley init --provider codex --auth subscription
```

The choice is recorded in the `[agent]` table of `.booley/booley.toml`, as
`default` and `auth`. The flag spells the policy `api-key`; the file spells it
`api_key`. Re-running init keeps an explicit value; to
change it later, edit that table (see [CONFIG.md](CONFIG.md)).

`booley init` is safe to re-run. It never overwrites a hand-edited
`.booley/docker/{Dockerfile,requirements.txt}` (one missing its
`# AUTO-GENERATED` header or carrying `# booley:keep`). Project
Initialization walks through:

1. Creates `.booley/` with starter config files
2. Records your default Agent CLI and auth policy
3. Checks credentials for each Agent CLI the Project allows
4. Prepares the Project's Sandbox Image: the Docker image your agent and EDA
   tools run in, built on top of Booley's base image
5. Installs Booley's Git hooks
6. Prints any follow-up advice

`booley init --check-only` reports what init would change and changes nothing.
It exits 0 when everything is current, 1 when work is pending or a required
`api_key` CLI has no key, and 2 when the check cannot finish or the
environment is invalid. A required Agent CLI is the default, or one a
`[models]` entry runs a Specialist on; another `api_key` CLI in `clis` without
a key gets a warning only. `subscription` sign-in is checked inside the
Sandbox, not on the host.

### Sign-in and billing

The Developer Agent runs on an Agent CLI, Claude Code (the default) or Codex,
and Booley bills it through a **subscription** or an **API key**. Init
detects which one each CLI has and records it in `.booley/booley.toml`:

```toml
[agent]
default = "claude"      # or "codex"
auth = "subscription"   # or "api_key"
```

Init records `subscription` for a CLI that has only a login and `api_key` for
one that has only a key (a Claude OAuth token counts as a login, a Codex
`booley auth` token as a key). When a CLI has both, it asks (Enter picks
`subscription`); without a terminal it records `subscription` and says so.
With neither, it records `subscription` and prints how to sign in.

Init records the choice so `booley doctor` can check it. A missing `auth` bills
the subscription, and an exported API key is ignored. With a recorded choice,
`booley doctor` fails when the default Agent CLI's credential is missing instead
of quietly using another one (for another allowed CLI it only warns, unless a Specialist runs on it). A Project that also runs a Specialist on the other Agent CLI can
bill each CLI differently. All values are in
[CONFIG.md](CONFIG.md#pinning-what-bills-agent-auth).

`booley doctor` fails for each listed CLI whose `auth` is missing or
`"auto"`, naming the value init would record. Set it in `booley.toml`, or re-run
`booley init` to record it for you.

To see which login each Agent CLI your Project allows would use, run
`booley auth --status` in a container terminal inside the Sandbox (or from a
host shell: `booley session enter -- booley auth --status`); add `--cli <name>`
to see one. On the host, `booley auth --status` checks `api_key` CLIs and
defers `subscription` CLIs to the Sandbox.

Where each credential comes from:

| Agent CLI | Subscription | API key |
|---|---|---|
| `claude` | Claude Pro/Max/Team/Enterprise (sign in inside the Sandbox via **Sign in to Claude** in Booley UI) | `ANTHROPIC_API_KEY` |
| `codex` | ChatGPT subscription (sign in inside the Sandbox via **Sign in to Codex** in Booley UI) | `OPENAI_API_KEY` |

- **Subscription:** usage counts against your plan. Each Project's Sandbox
  signs in on its own inside Booley UI (**Sign in to Claude** or **Sign in to
  Codex**), and its login persists in the Sandbox's state volume across
  restarts and rebuilds. Codex sign-in uses a device code, so enable
  device-code login in your ChatGPT security settings (or ask your workspace
  admin to allow it). When you hit a Claude rate limit, Booley waits and
  retries a Specialist call if the limit resets soon; if the reset is too far
  off, the call stops with a usage-limit error. A Codex call stops and must be
  invoked again after the limit resets.
- **API key:** you pay per token.

With `auth = "api_key"`, export `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` before
you run `booley init`, which reads the key from your shell. So does a command
that creates or rebuilds the Sandbox (`booley session up`,
`booley session enter` or `booley session refresh`). Once the Sandbox holds the
key, later commands that reuse the Sandbox don't need it exported.

To save a Codex API key without exporting it in every shell, run
`booley auth --cli codex` on the host, paste the key, set
[`[agent.auth] codex = "api_key"`](CONFIG.md#pinning-what-bills-agent-auth),
and run `booley session refresh`. The saved key lives in `~/.config/booley/`,
outside every project, so it can't be committed by accident; an already-running
Sandbox picks it up after `booley session down` and `booley session up`.

### What `/booley-setup new` asks and writes

> **New IP from scratch only.** Porting an existing project? Skip to
> [The `booley-setup` skill](#the-booley-setup-skill).

`/booley-setup new` runs on the host after plain `booley init`. It asks the
design choices below, explains the trade-offs, and writes the starter project
with your answers. A choice you leave to the default takes the default, and the
skill tells you which defaults it used:

| Choice | Options |
| --- | --- |
| Simulator EDA tool | Verilator (default) / Icarus |
| Testbench style | SystemVerilog (default) / cocotb |
| Lint | Verilator with all warnings (`-Wall`) and Verible style lint (default both) / either one alone |
| Flows to enable | ASIC synthesis (default on), FPGA (default off, give the part) |
| ASIC synthesis mode | `physical` (default) / `logical` |
| Keep Booley out of git history | off (default) / on |

cocotb works with Verilator or Icarus.

Physical synthesis (Yosys + OpenROAD) gets a generated 10 ns SDC; logical
synthesis (Yosys area only) needs no SDC.

What lands, wired together and ready to run:

- `rtl/my_ip.sv`: a small parameterized counter standing in for your design
- `tb/tb_my_ip.sv` (or `tb/test_my_ip.py` for cocotb): a self-checking
  testbench with two tests, following the shipped TB style guides
- `my_ip.core`: one Target per enabled flow (`sim_my_ip`, `lint_my_ip` with
  Verilator and `-Wall`, `lint_my_ip_style` with Verible, and optionally
  `synth_my_ip` (plus SDC in physical mode), `fpga_my_ip` + XDC)
- `.booley/booley.toml` and [`tests.toml`](TESTS.md), populated rather than
  skeletons

<details markdown>
<summary>In stealth mode</summary>

Choosing Stealth writes `[stealth] enabled = true` and puts the design and
Doctor selftest cores under `.booley/cores/`, so the design core lives at
`.booley/cores/my_ip.core`. See [STEALTH.md](STEALTH.md).

</details>

The starter follows a completed plain `booley init`. It keeps the `[agent]`
table init wrote and doesn't ask for the provider or auth again. If an older
Booley's init left an empty inner `.booley` git repository and a `/.booley` git
exclusion, the starter removes them so you can commit `.booley/` normally. If
that inner repository already has commits, `/booley-setup new` stops and changes
nothing; choose Stealth to keep the hidden layout, or move the inner
repository's history away first.

The scaffold refuses to run in a repo that already contains `.core` or RTL
files, or any configuration beyond what plain init wrote. That's a porting
job, so use `/booley-setup` there. Once the scaffold is written,
`/booley-setup new` takes it from here — see
[greenfield mode](#a-new-ip-greenfield-mode).

When initialization finishes, use the **`booley-setup`** skill.
[Host Bootstrap](INSTALL.md#host-bootstrap) deployed it into your Claude Code
or Codex installation. **Stay on the host**: invoke it in your Claude Code or
Codex chat at the Project Root.

---

## The `booley-setup` skill

Setup proper is driven by the skill. You invoke it **on the host** first; it
tells you when to start the Sandbox. Then
[open the Project in Booley UI](#open-the-project-in-booley-ui--host) and
invoke it again in a thread on the main checkout to finish.

> **Use the most capable model you have** (`/model` in Claude Code). A weaker
> one tends to skip decisions and cost you round-trips.

```text
/booley-setup           # port: phase-detects, plans if no approved plan yet, else executes
/booley-setup new       # a new IP: greenfield mode
/booley-setup <N>       # runs just step N (0-7), to re-run or resume one
```

**Setup asks whether to keep Booley out of your git history.** Yes turns on
[Stealth Mode](STEALTH.md#stealth-mode), which keeps Booley's files out of
your repository and rejects commit messages that name AI tools. No, the
default, leaves Booley's setup in your repository for colleagues to share.

### Porting an existing project: plan, then execute

The skill runs eight steps. Steps 0–4 set the project up, and you're done when
Doctor passes in Step 4. Steps 5–7 follow: an optional cross-check, a report,
and cleanup. The skill stops for your approval only once, after Step 0.

- **0 · Plan · host.** The agent reads your repository and checks, for each
  Flow (simulation, lint, ASIC synthesis, FPGA), whether Booley can run it:
  green (works as is), yellow (possible, but something is missing, such as a
  timing constraints file), or red (not supported, such as a VHDL-only design).
  It then settles every choice the later steps need. It asks you only a few
  questions and proposes defaults for the rest, which you can accept in one
  go. It writes the result to `.booley/SETUP-PLAN.md` and stops for your
  approval.
- **1 · Environment · host.** Applies the plan's sandbox-image decision if it
  made one (`booley init` re-run), then hands you into the Sandbox:
  [open the Project in Booley UI](#open-the-project-in-booley-ui--host).
- **2 · Project config.** The [`.core` Target(s)](TARGETS.md),
  [`tests.toml`](TESTS.md), and [`booley.toml`](CONFIG.md).
- **3 · AGENTS.md.** A concise Project-level guidance file for Developer Agents.
- **4 · Doctor.** `booley doctor` is Booley's built-in health check: it audits
  your config, `.core` Targets, toolchain, and sandbox and reports on each
  check, with a fix hint for each failure. `--deep` goes further and
  runs live sim/lint/synthesis smoke tests and FPGA implementations against the
  real EDA tools. Fix every
  `FAIL`, then run `--deep` and fix those too. Setup is done when both pass.
- **5 · Parity · optional.** Cross-check Booley against the native build system
  when the approved plan selects one.
- **6 · Findings.** Report and triage findings from the setup run.
- **7 · Cleanup.** Remove the setup run's scratch root (`minimal`), or keep it (`diagnostic`).

Steps 2–4 run in the container and follow the approved plan without asking
again. A test
that needs a non-RTL build step (per-case firmware, vector staging) is
declared as [`[flows.sim].pre_run_commands`](FLOW-SIM.md#pre-sim-commands-flowssimpre_run_commands)
during project config.
Each step is also a standalone how-to file in the skill's `steps/` directory if
you'd rather write it by hand.

Once `booley doctor` (and `--deep`) is green, you're set up: start
[your first task](#your-first-task).

### A new IP: greenfield mode

After `booley init`, run `/booley-setup new` on the host, in your Claude Code or
Codex chat at the Project Root. It asks the design choices in one batched round
(IP name, simulator, testbench style, lint Targets, flows, synthesis mode, and
whether to keep Booley out of git history, each with a recommended answer),
then writes a working,
green-by-construction project. So there's no feasibility triage and no config
to author.

When the scaffold is written, the skill tells you to start the Sandbox.
[Open the Project in Booley UI](#open-the-project-in-booley-ui--host) and run
`/booley-setup new` again in a thread on the main checkout. It finds its
recorded answers and does not re-ask. Because the scaffold already wrote the
config (Step 2) and the project adopts the built-in Booley Flows, it skips
config authoring and runs:

- **The Doctor check (Step 4).** Run `booley doctor`, then `booley doctor
  --deep`, and fix until both are clean with no warnings. Record a deliberate
  project constraint in [`doctor-waivers.toml`](DOCTOR.md#doctor-waivers-doctor-waiverstoml)
  instead of ignoring the warning. Don't stop at a green plain `doctor`: the
  deep smokes prove the wiring.
- **AGENTS.md (Step 3), optional.** The Project-level guidance file from the
  sequence above. A scaffolded project typically wants only this beyond the
  Doctor check.
- **Setup report (Step 6).** Summarizes what each Flow actually delivered
  versus what you asked for.

Then replace the counter in `rtl/my_ip.sv` with your design and grow the
testbench, keeping the generated wiring as the pattern. Refresh
`.booley/selftest/sim/bad-overlay/<top>.sv` under your selected Booley Directory
to match the current interface, keeping it buildable and behaviorally failing
the selected smoke Test. Re-run the Doctor check
whenever the shape of the project changes (new Target, new flow, new
constraints). From there, start [your first task](#your-first-task).

## Open the Project in Booley UI · host

Booley UI is the web interface the Sandbox serves (built on open-source
[T3 Code](https://github.com/pingdotgg/t3code)). You talk to Developer Agents
in its threads, and the [Dashboard](USAGE.md#the-dashboard) opens in its
preview panel.

1. In a host terminal at the Project Root, run `booley session up`. It creates
   or starts the Sandbox and prints a pairing link.
2. Open the link in a browser on this machine within 5 minutes. Booley UI opens
   with your Project in its project list. The link holds a one-time token, so
   treat it like a password; `booley session pair` prints a new one, for
   example for a second browser, or if Booley UI shows "Invalid pairing token"
   because the link was used or expired.
3. Start a thread on the main checkout and choose Claude or Codex. During
   Setup, this is where you run `/booley-setup` again.

For the other `booley session` commands, see
[the Sandbox guide](SANDBOX.md#entering-the-sandbox).

### Your first task

First commit what Setup wrote, along with your own changes: a new worktree
starts from your last commit.

Start each task in its own thread on a new worktree. Booley creates the
worktree and its branch and prepares it before the thread's first turn, so
agents working in parallel never overwrite each other. Then type the task, for
example:

> Run the `<target>` simulation.

Replace `<target>` with one of your simulation Targets.

[Worktrees](WORKTREES.md) says what a new worktree gets, and
[Usage](USAGE.md#what-you-can-ask-for) what else to ask for.

## Projects on this machine · host

`booley projects` manages the list of Projects Booley knows on this computer,
and what each one holds in Docker:

```bash
booley projects                          # list known Projects and their EDA Grants
booley projects discover <dir>...        # find existing Projects under these directories
booley projects forget <project>         # forget a Project and list what it still holds in Docker
booley projects forget --purge <project> # also remove its unused images and state volumes
```

Each successful host `booley init` remembers its Project Root. `booley projects`
marks each one `present`, `missing`, or `uninitialized`.

`discover` scans only the directories you name and doesn't follow symlinks.
It stops at each Project it finds, so it doesn't crawl that Project's RTL and
build trees; to import a Project nested inside another, name its path directly.

`forget` releases the Project's Sandbox Image tag and cleans up its older
unused Sandbox Images. It then lists what the Project still holds in Docker,
with sizes: images, agent state volumes (a copy of the agent's login and
history), Booley UI's state volume (its threads and browser pairings),
containers, and networks. These stay until you add `--purge`, which
removes the unused ones, even for a Project already forgotten or deleted.
To use a forgotten Project again, run `booley init` in it.

Purging deletes Booley UI's threads and pairings, but not its worktrees: they
stay as plain Git worktrees in `t3-worktrees/` of the main checkout's Booley
Directory.

<details markdown>
<summary>With host-installed licensed tools</summary>

`forget` refuses while the Project still has a live Grant (see
[Commercial EDA provisioning](SANDBOX.md#commercial-eda-provisioning)).

</details>

For images left over from earlier forgets, run `booley projects prune-keepers`,
then rerun it with the `--confirm <digest>` it prints. Images marked
`unrecorded` are kept; remove one with `docker image rm <id>` once no other
Project uses it.

A deleted Project that Booley no longer remembers can leave a Sandbox record
on this machine; `booley doctor` shows it as a note. `booley projects
prune-stamps` lists them; add the deleted folders, `booley projects
prune-stamps <root>...`, to remove them. The images and state volumes stay
(`forget --purge` is the choice that removes them too).

## Project files

These files configure a Booley Project. Setup writes `booley.toml`, the
`.core` files, `tests.toml` and `AGENTS.md`. All but the `.core` files and the
host `config.toml` live in the Booley Directory, `.booley/` at the top of your
repository.

| File | What it holds | Reference |
|---|---|---|
| `booley.toml` | Project settings: which Flows and Specialists run, Job limits, Agent CLIs and billing, models, and each Flow's options | [CONFIG.md](CONFIG.md) |
| `*.core` | Targets: which files, top module, parameters and EDA tool each Flow builds with. They can sit anywhere in the repository, or in `.booley/cores/` in [Stealth Mode](STEALTH.md) | [TARGETS.md](TARGETS.md) |
| `tests.toml` | The Tests of each simulation Target, their Test Variants and seeds | [TESTS.md](TESTS.md) |
| `AGENTS.md` | Project guidance for Developer Agents | [Step 3](#porting-an-existing-project-plan-then-execute) |
| `doctor-waivers.toml` | Doctor warnings you accept, each with a reason | [DOCTOR.md](DOCTOR.md#doctor-waivers-doctor-waiverstoml) |
| `docker/Dockerfile`, `docker/requirements.txt` | The Project's Sandbox Image. `booley init` generates them; edit them to add tools | [SANDBOX.md](SANDBOX.md#custom-sandbox-image) |
| `hooks/` | Scripts that prepare the main checkout at Sandbox start and each new worktree | [CONFIG.md](CONFIG.md#worktree-setup-hooks-booleyhooks) |
| `mcp_tools/` | The Project's own tools for the Developer Agent | [CONFIG.md](CONFIG.md#custom-mcp-tools) |
| `~/.config/booley/config.toml` | Host settings shared by every Project on this machine | [SANDBOX.md](SANDBOX.md#host-configuration-configtoml) |

## See also

- [INSTALL.md](INSTALL.md): host prerequisites, CLI installation, and Host Bootstrap.
- [CONFIG.md](CONFIG.md): `booley.toml` reference and advanced setups
  (custom MCP tools and worktree setup hooks).
- [TARGETS.md](TARGETS.md): `.core` files and Targets.
- [`tests.toml`](TESTS.md): Tests, Test Variants and seeds.
- [SANDBOX.md](SANDBOX.md): custom Sandbox image and commercial EDA tools.
- [SUPPORTED-EDA-TOOLS.md](SUPPORTED-EDA-TOOLS.md): which EDA tools Booley drives, at
  which boundary. The reference the skill's plan step checks against.
- [USAGE.md](USAGE.md): day-to-day use and Developer Agent sessions.
- [CLI-REFERENCE.md](CLI-REFERENCE.md): CLI reference.
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md): the few problems Booley can't
  report by itself.
