# Setup

To run Flows (simulation, lint, synthesis, and so on), Booley needs to know
facts about your project: its source files, top modules, tests, and EDA tools.
It reads them from configuration files in your repository:
[`.core` files](TARGETS.md), [`tests.toml`](TESTS.md),
[`booley.toml`](CONFIG.md#booleytoml), and a few others. The
[Configuration reference](CONFIG.md) has the details.

Setup is filling in those files for your project and testing the result. You can
do it yourself, but the work is mostly mechanical, so we suggest using the
`booley-setup` agent skill, as this guide does.

To try Booley without setting up a project, use the
[PicoRV32 demo](https://github.com/boldaxolotl/booley-prj-picorv32#readme).

## Before you start

- [Install Booley](INSTALL.md) and sign in to Claude Code or Codex on your
  machine.
- Commit your changes. For a new IP, create an empty Git repository.
- Booley uses your Claude or ChatGPT subscription. To pay with an API key
  instead, [set that up first](CONFIG.md#pinning-what-bills-agent-auth).

## 1. Initialize the project

In a terminal on your machine:

```bash
cd your-rtl-project
booley init
```

This creates `.booley/`, the folder for Booley's settings, and prepares the
image for the **Sandbox**, the Docker container your agent and EDA tools run in.
On Windows, it also converts CRLF line endings to LF.

## 2. Run the setup skill

Open Claude Code or Codex in the project folder, pick the most capable model you
have, and run the skill that fits:

```text
/booley-setup        # you have RTL
/booley-setup new    # you are starting a new IP
```

1. **Answer its questions.** With existing RTL, the agent works out what Booley
   can run on your design, asks what it can't decide alone, and stops for you to
   approve the plan. For a new IP, it asks for your design choices and writes a
   small working project around a counter, which you replace with your design
   later.
2. **Let it work.** The agent starts the Sandbox, fills in the configuration
   files, adds an [`AGENTS.md`](USAGE.md#editing-project-instructions) with
   project instructions for future agents, then runs [Doctor](DOCTOR.md),
   Booley's health check, and fixes what it finds.
3. **Sign in when it asks.** Last, the agent asks whether you're ready to sign
   in. Say yes when you're back at your computer, and it gives you a link to
   Booley UI, Booley's web interface. Open it within 5 minutes. Click the thread
   details icon at the top right, then the arrow next to **Booley Dashboard**,
   and pick **Sign in to Claude** or **Sign in to Codex**. Click the link in the
   terminal and follow the steps, then tell the agent you're done. It then
   checks that agents can reach your models. The Sandbox doesn't use the login
   from your machine.

Setup is done when Doctor reports no failures or warnings. The agent's summary
then lists every file it created or changed. If setup stops partway, run the
command again to resume.

## 3. Give the agent its first task

Commit what setup wrote, because a new worktree starts from your last commit.
Then open Booley UI (`booley session up` prints a link), start a thread on a new
worktree, and type, for example:

> Run the simulation and explain the result.

[Usage](USAGE.md) shows what else to ask for. If something goes wrong, see
[Troubleshooting](TROUBLESHOOTING.md) or
[report a problem](USAGE.md#when-booley-itself-misbehaves).
