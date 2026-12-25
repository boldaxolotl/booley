# Usage

This guide shows how to use Booley day to day. You don't need any experience
with AI coding agents to follow it.

**Contents**

1. [Read this first](#read-this-first)
2. [First, verify your setup](#first-verify-your-setup)
3. [Developer Agent sessions](#developer-agent-sessions):
    [first session](#open-your-first-developer-agent-session),
    [what to ask for](#what-you-can-ask-for), [skills](#booley-skills),
    [good prompts](#write-a-useful-prompt),
    [long runs and results](#long-runs-and-results),
    [dashboard](#the-dashboard), [parallel work](#several-agents-at-once),
    [reviewing changes](#what-the-developer-agent-is-allowed-to-do),
    [editing instructions](#editing-project-instructions),
    [waveforms](#viewing-waveforms)
4. [Worktrees](#worktrees)
5. [Reporting problems and feedback](#when-booley-itself-misbehaves)

Every command is listed in [CLI-REFERENCE.md](CLI-REFERENCE.md).

## Read this first

This guide picks up after installation and project setup. It assumes that
`booley init` and the `booley-setup` skill have both finished. If they haven't,
install Booley using [INSTALL.md](INSTALL.md), then follow
[SETUP.md](SETUP.md).

**What Booley does.** Booley lets a Developer Agent, such as Claude Code or
Codex, run your project's EDA tools. The Developer Agent is more than a chatbot: it
can read and edit files, run commands, and call Booley while it works. You
describe what you want in plain language, and the Developer Agent picks the right Booley
Flow or Specialist and runs it. You are still responsible for reviewing its reasoning, its
code, and the hardware results.

Booley offers two kinds of capability:

- **Flows** (`sim`, `lint`, `synth`, `fpga`, `mutation`) run EDA tools, or
  your tests, in a fixed, predictable way. No AI is involved.
- **Specialists** (`reviewer`, `coverage_analyst`) are small AI capabilities
  that each do one focused job. See
  [Specialists](FLOW_REFERENCE.md#specialists).

Both run inside the **Sandbox**, a Docker container that holds the EDA tools
and keeps the Developer Agent away from the rest of your computer.

**Where you type.** This guide uses three places:

| Place | What goes there | Example |
| --- | --- | --- |
| **Host terminal** | Commands on your own computer, outside Docker | `booley host doctor`, `booley session up` |
| **Container terminal** | Commands inside the Sandbox: a Booley UI thread's terminal, or `booley session enter` on the host | `booley measure`, `git diff` |
| **Developer Agent chat** | Plain-language requests and skills that start with `/` | *"Run lint and explain every finding"* |

Command blocks go in the terminal named in the text around them. Sentences in
*italics* are prompts for the Developer Agent chat. Skills such as
`/booley-heal` also go in the Developer Agent chat, not in a terminal.

Booley uses some terms with exact meanings. When one is unfamiliar, look it up
in the glossary linked from the [context map](../../GLOSSARY-MAP.md).

## First, verify your setup

Run these in a **host terminal**. They check that Booley works and show what it
can see:

```bash
booley host doctor     # host check: install, Docker, Sandbox Image, Sandbox setup
booley targets         # every Target Booley can see, grouped by core
booley cheat           # available quick-reference sections
```

Don't continue until `booley host doctor` shows no failures or warnings.

- If `booley` is not found, go back to the
  [installation instructions](INSTALL.md).
- If Doctor reports a failure or warning, or says Booley's version changed,
  type `/booley-heal` in a Claude Code or Codex chat. It fixes what it safely
  can and tells you exactly what you need to do yourself. After a version
  change it also walks you through the
  [upgrade review](DOCTOR.md#upgrade-review).
- For a quick overview of Booley, start with `booley cheat`. It lists the
  available sections; print the ones you need, for example
  `booley cheat --metrics` or `booley cheat --commands --project-files`.
- In a container terminal, `booley doctor` checks the configuration, Targets,
  EDA tools and agent setup. `booley doctor --deep` goes further and runs
  short real simulations, lints, and syntheses. Run it in a container terminal
  on the main checkout (your Project folder).
- Booley also runs plain Doctor by itself: when the container starts, about once
  a week, and after configuration changes. It never blocks work; new problems
  show up in the next Flow result. When it says a deep check is **due** (after a
  Booley or Sandbox Image update), run `booley doctor --deep`. See
  [DOCTOR.md](DOCTOR.md#automatic-checks).

## Developer Agent sessions

### Open your first Developer Agent session

1. Open [Booley UI](SANDBOX.md#entering-the-sandbox) and start a thread on the
   main checkout (your Project folder). If the agent can't sign in, run
   `booley auth --status` in a container terminal and follow its advice.

2. Type this first request into the chat:

    > Check whether Booley is ready in this session. List the available
    > Targets and explain what each one is for.

    The agent asks Booley for this and summarizes what it found.

3. If the agent listed a simulation Target, pick one and run it:

    > Run the `<target>` simulation.

    Replace `<target>` with a name from the agent's list.

That's a complete session. You don't need to read the rest of this guide
before you keep going. Just ask for what you want.

### What you can ask for

Simulation is only one of Booley's Flows. Your Project has a Target for
each kind of run Project Setup configured; ask the agent which ones you have.

| Flow or Specialist | What it does | Try asking | Guide |
| --- | --- | --- | --- |
| `sim` | Builds and runs your tests and reports which pass, optionally with coverage on Verilator Targets | *"Debug the backpressure test failure on the `sim_heavy` target."* | [FLOW-SIM.md](FLOW-SIM.md), [TESTS.md](TESTS.md), [COVERAGE.md](COVERAGE.md) |
| `lint` | Checks RTL for mistakes without simulating it and lists the findings | *"Run lint and explain every finding."* | [FLOW-LINT.md](FLOW-LINT.md) |
| `synth` | Quick ASIC area and timing estimate while you iterate on RTL | *"Compare synth area between these two commits: ..."* | [FLOW-SYNTH.md](FLOW-SYNTH.md) |
| `fpga` | Implements the design for an FPGA and reports resources and timing; needs AMD Vivado installed on a Linux x86-64 host | *"Run FPGA implementation and tell me whether timing is met."* | [FLOW-FPGA.md](FLOW-FPGA.md) |
| `mutation` | Plants small bugs in your RTL and checks that your tests catch them | *"Check whether the FIFO tests catch injected bugs."* | [FLOW-MUTATION.md](FLOW-MUTATION.md) |
| `reviewer` | AI code review with one focus: bugs, protocol, spec, security, style, optimization, or testbench quality | *"Run a security review on the control unit module."* | [REVIEWER.md](REVIEWER.md) |
| `coverage_analyst` | Explains a coverage report and suggests what to test next | *"Explain the coverage gaps from the last run."* | [COVERAGE.md](COVERAGE.md#analyzing-a-coverage-record) |

You don't need to know Flow names, flags, or where reports go. Give the agent
the goal and any limits, and it works out the details. Options and results
shared by all Flows are in [FLOW_REFERENCE.md](FLOW_REFERENCE.md); which EDA
tools each Flow supports is in [SUPPORTED-EDA-TOOLS.md](SUPPORTED-EDA-TOOLS.md).

The agent also adds modules and tests for you, updating the `.core` file and
`.booley/config/tests.toml`; see [TARGETS.md](TARGETS.md) and
[TESTS.md](TESTS.md).

### Booley skills

Skills are guided workflows you start by typing their name in the Developer
Agent chat:

| Skill | Use it when |
| --- | --- |
| `/booley-setup` | Setting up a Project (runs in your agent chat on the host) |
| `/booley-heal` | Doctor reports problems, or a Flow stopped working |
| `/booley-feedback` | Reporting a Booley bug, confusion, praise, or an idea |

`booley cheat --skills` prints the same list.

### Write a useful prompt

Brief the Developer Agent the way you would brief an engineer joining the task:

- what you want to learn or change,
- the Target or module, if you know it,
- any limits,
- what evidence you want to see.

For example:

> The `ready` signal sometimes remains low after reset on the `sim_full`
> Target. Reproduce the failure, inspect the waveform, and explain the likely
> cause. Show me the evidence and propose a fix.

If the agent heads the wrong way, don't start over. Tell it which assumption
was wrong or what evidence you want next.

### Long runs and results

Every Flow or Specialist run is a **Job**. The agent starts it and waits for the
result, which can take seconds for lint and much longer for big simulations or
synthesis. Runs start first come, first served, each once its estimated memory
fits the Memory Budget. Until then a run waits, and so does every later
run, so a small run can wait behind a larger one even when memory looks
free. A run that seems stuck may just be waiting its turn. To size the budget,
see [Jobs & concurrency](CONFIG.md#jobs--concurrency-jobs).

The agent tells you the verdict and the paths to the report and logs. Reports
and logs stay in the Booley Directory, never in your RTL
([where](FLOW_REFERENCE.md#cleaning-up-reports)). `booley resources` shows
peak memory and run time per Target. How to read a result:
[FLOW_REFERENCE.md](FLOW_REFERENCE.md#reading-results).

### The dashboard

The Dashboard is a web page of one worktree's Jobs, the long runs of Flows and
Specialists. Open it to see what runs there, what waits and how each run ended,
or to start a built-in Flow or Specialist yourself.

1. Click **Booley Dashboard** in Booley UI's top bar. The page opens in the
   preview panel; the Sandbox already serves it.
2. Pick the worktree: the main checkout or one of your Booley UI threads'
   worktrees. Each has its own page. With no Booley UI worktree, the page opens
   the main checkout.

The page shows the running and queued Jobs, and the finished ones with links to
each report, Job log, artifacts, Specialist transcripts, and traced simulation
waveforms ([Viewing waveforms](#viewing-waveforms)). Click **Run** in the
Dashboard's top bar to launch any enabled built-in Booley Flow or Specialist in
that worktree after reviewing its equivalent CLI command and warnings, or copy
the command to run it yourself.
Jobs started from **Run** or typed as `booley flow` or `booley specialist` in
a container terminal are Standalone Jobs, owned by `you`, and are admitted
against the same Memory Budget.

Each Job has a short handle that carries its kind, as in `J-SIM25`, `J-SYN34`,
`J-MEAS3` for a `booley measure` run or `J-MUT7` for a Mutation Flow run.

### Several agents at once

Agents that share a checkout overwrite each other's edits. Start each parallel
task as its own Booley UI thread on a new worktree, and the thread's Booley tool
calls run in it. Read-only threads,
such as one that only explains code or runs reviews, can share the main
checkout. What a worktree gets, and how to prepare one you made
yourself, is in [Worktrees](#worktrees).

### What the Developer Agent is allowed to do

Inside the container, the Developer Agent **never asks for permission** before acting.
That is deliberate: the container itself is the safety boundary. It can only
see your project, and its only network access is to the AI provider. Booley
does not change your Claude Code or Codex settings outside the container.

**Always review changes yourself.** Use `git diff` in a container terminal and
run the relevant checks. Asking the agent to explain its diff helps, but it
doesn't replace your own review.

> **Tip: let the Developer Agent commit; you push.** Let the Developer Agent commit its own work;
> it writes good commit messages. It **can't** push to GitHub or any other
> server, because the container blocks that network access. So: let it commit,
> review the commits, then push them yourself from a terminal outside the
> container.

Logs of the Flow and Specialist calls made through Booley's tool server are
saved under `common/job_logs/` in the Main Booley Directory
(`.booley/common/job_logs/` in the main checkout), for threads on a worktree
too. Chat transcripts live in the Developer Agent CLI's own session storage.

### Editing Project instructions

The Developer Agent's project instructions live in one file:
`.booley/config/AGENTS.md`. The `AGENTS.md` and `CLAUDE.md` in your project
root are just links to that file, so editing any of them changes the same text.
Booley creates the links and keeps them out of Git. Where Windows does not allow
links (Developer Mode off), Booley copies the file instead: edit
`.booley/config/AGENTS.md`, then, in a Git repository, rerun `booley init` to
refresh the copies. If your repository tracks its own root `AGENTS.md` or
`CLAUDE.md`, Booley leaves it alone.

To save your edits, commit the real file (`git add .booley/config/AGENTS.md`).

### Viewing waveforms

When a simulation with tracing fails, the Developer Agent reads the waveform on
its own with `bwave` and can also open a scoped waveform view for you in Booley
UI's preview panel.

Ask the Developer Agent for the signals and time window you want to see, for
example *"show the FIFO handshake signals around the failure"*. It opens the
scoped Waveform Viewer in Booley UI's preview panel or gives you a link to open
there. Waveform links open only in that panel, because the Sandbox serves them;
a host browser tab can't open them.

To reopen a traced simulation later, click **Waveform** on its finished Job
card in the Dashboard to open a default view of its top-level signals.

Inside the Waveform Viewer:

- **Shortcuts:** press `?` or click **?** in the header to list the main
  keys and mouse gestures. `Escape` closes the list.
- **Zoom:** scroll wheel, the **+**, **−**, and **Fit** buttons, or the `+`,
  `-`, `0`, and `f` keys. Zooming in or out keeps the cursor in place while it
  is in view, to the nearest tick and as far as the ends of the trace allow.
  Otherwise the wheel zooms around the pointer, and the keys and buttons around
  the center of the view. To zoom to a time interval, drag across the time ruler
  (not from the cursor's triangle), or hold `Shift` and drag across the
  waveform; `Escape` cancels the drag.
- **Pan:** drag across the waveform, or press the Left and Right arrow keys
  (hold `Shift` for a larger step), `Home`, and `End`.
- **See where you are:** the scroll bar under the waveform stands for the
  whole trace. Its thumb is the part you see, and its marks show the Cursor and
  the Markers. Drag the thumb to pan, or click the bar to center the view there.
- **Inspect values:** click on the waveform to place the cursor and read exact
  values at that time. To move it, drag its line, or its triangle in the time
  ruler; `Escape` cancels the drag.
- **Jump to a change:** select one row, then press `.` for its next change or
  `,` for its previous one, or right-click and choose **Next edge** or
  **Previous edge**. The Cursor moves from where it is (or from the window's
  edge when none is placed), and the view pans when the change is off screen.
- **Find a value:** select one row, then click **Find value** in the header, or
  right-click and choose **Find value…**, to open a find box. Type a Verilog
  value such as `'hFF` or `8'd255`, or `x` or `z` for any value with an X or Z
  bit. A bare number is read as decimal. `Enter` finds the next occurrence and
  `Shift`+`Enter` the previous one, moving the Cursor and panning as a jump
  does; `Escape` closes the box. A value that cannot be read is explained next
  to the box.
- **Mark times:** `Shift`-click the waveform to place a marker, named `M1`,
  `M2`, and so on. Drag a marker's flag above the waves to move it, or
  right-click the flag and choose **Remove Marker**. With the cursor placed,
  the line under the waves shows each marker's time from the cursor; hover
  one for the exact tick difference.
- **Resize columns:** drag the borders between the signal names, the Value
  column, and the waveform. The viewer remembers the widths in this browser.
- **Add or remove signals:** the **Signals** panel starts collapsed. Click
  **Add signals** in the header to open it, then click a signal to add or remove
  it. Click **Add signals** again to collapse the panel.
- **Share the view:** after any zoom, pan, cursor, marker, signal, radix, or
  color change, **View changed** in the header opens the view as it is now; the
  copy button beside it copies its link to share.
- **Remove rows:** click a row's name or value to select it (`Shift`-click for
  a range, `Ctrl`-click or `Cmd`-click to add or drop one), then press
  `Delete` or `Backspace`, or right-click and choose **Remove**. `Escape`
  clears the selection. The view keeps at least one row.
- **Radix and color:** select rows as above, then right-click and choose a
  radix (**Hex**, **Decimal**, or **Binary**) or a color (**Default**, **Red**,
  **Blue**, or **Green**) for all of them. A check marks the value every
  selected row already has. **Default** removes the color.
- **Move rows:** select rows as above, then press `Alt`+Up or `Alt`+Down, or
  right-click and choose **Move up** or **Move down**. A row at a group's edge
  moves into or out of that group; a group left with no rows disappears.

The underlying trace is a standard FST file, so you can also open it in an
external viewer such as GTKWave or Surfer.

## Worktrees

A **worktree** is a second checkout of your Project where a separate Developer
Agent can work without touching your files, for example one for each task you
run in parallel; see [Several agents at once](#several-agents-at-once).
A Booley UI thread started on a new worktree gets one in `t3-worktrees/` in the
Main Booley Directory (`.booley/t3-worktrees/` by default), on a branch Booley
names. Run the commands below in a container terminal.

### Preparing a worktree

A new worktree has no Booley Directory of its own and uses the main checkout's
configuration until it is prepared. Booley prepares each worktree you start
from Booley UI before the thread's first turn; if that fails, the thread does
not start. A worktree that a Developer Agent starts, or one made with `git
worktree add`, is not prepared, and Booley's tools tell the agent so until this
is run in it:

```bash
booley worktree prepare [PATH]
```

`PATH` is any folder in the worktree (default: the current directory). The
worktree gets the Booley Directory (the `.booley/` folder): nothing when Git
tracks it, otherwise a **Snapshot**, a copy of the Booley Directory's
configuration (`config/`: settings, `cores/`, and hooks).

Then the Project's `post-setup` hook (`.booley/config/hooks/post-setup.sh`,
`.py`, or no suffix), if it has one, runs in the worktree. Its output is shown
and saved to `common/worktrees/.logs/<folder>.log` in the Main Booley Directory
(`.booley/common/worktrees/.logs/<folder>.log` in the main checkout), where
`<folder>` is the worktree's folder name. If the hook fails, Booley removes
what the run created and exits nonzero. After the hook, Prepare links the
worktree's root `AGENTS.md` and `CLAUDE.md` to the guidance file in the
worktree's own Booley Directory, if it has one. Running the command again keeps
what exists, repairs those links, and runs the hook again. Git submodules are
not filled in.

Outside a Booley Project the command does nothing and exits 0. It refuses the
main checkout.

### Removing a worktree

Deleting the last thread that uses a worktree in Booley UI deletes the
worktree. To remove one made with Git, run `git worktree remove <worktree>`
from the main checkout or another worktree. On Linux and macOS, run
`chmod -R u+w <worktree>` first if the worktree holds a build a Simulation
Record kept: that build is read-only, and the removal stops halfway with
"Permission denied".

Nothing copies anything out first. Deleting a worktree deletes the Flow reports
and build trees kept in it, and uncommitted edits in its Booley Directory. Its
commits stay on its branch, but commits made on a detached HEAD belong to no
branch: create a branch for them first. Copy out a report you still need before
you delete the worktree.

## When Booley itself misbehaves

Maybe a Flow failed with no useful message, a doc describes a setting that
doesn't exist, or a message looks like a crash when nothing crashed. Type
**`/booley-feedback`** in the Developer Agent chat while the problem is still
on screen. It collects Booley version, OS, and Sandbox details, checks Booley's
own code before blaming it, omits private project names and paths, and drafts a
GitHub issue for you to review. Booley never submits or sends feedback
automatically.

Review and edit the draft, then either
[open a Booley issue on GitHub](https://github.com/boldaxolotl/Booley/issues/new),
which is public, or email it privately to the maintainer at
[boldaxolotl@proton.me](mailto:boldaxolotl@proton.me).

It doesn't have to be a bug. Confusing behavior, praise, complaints, wishes, or
"this wasn't worth the setup cost" are all worth one sentence to
`/booley-feedback`.
