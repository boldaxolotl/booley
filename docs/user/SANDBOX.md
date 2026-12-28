# Sandbox

The Sandbox is the Docker container where Booley works on a Project. The
Developer Agent, every Booley Flow, and every Specialist run inside it, one
container per Project folder. It runs as a non-root user, without your home
directory, SSH keys, or Docker socket, and by default its network access is
limited to a short allowlist. So an agent mistake stays inside the container
instead of reaching your machine; read the
[known escape](#known-sandbox-escape-through-shared-git-metadata) before you
treat it as a security boundary.

Everyday use needs none of this page: `booley init` and the `booley-setup`
skill configure the Sandbox, and `booley session up` starts it with Booley UI,
the web interface it serves. Come here to enter the Sandbox from a terminal,
see what Booley UI keeps and what the Sandbox turns off in it, add Python
packages or EDA tools to the image, use a licensed EDA tool from the host,
change host-wide network or session limits, or apply a settings change or a
Booley upgrade.

The Developer Agent can read PDFs in every Sandbox, such as a datasheet or a
specification you put in the Project: it extracts their text or looks at their
pages as images.

## Known Sandbox escape through shared Git metadata

The Project's Git metadata is writable from inside the Sandbox. A Developer
Agent can plant Git configuration or hooks that later run as you when Git runs
on the host, from your shell, your editor, or Booley itself. Stopping the
Sandbox does not remove them. A planted object-store symlink can also redirect
host Git writes outside the Project. This is
[issue #1529](https://github.com/boldaxolotl/Booley/issues/1529); a fix is
scheduled for reconsideration on **31 DEC 2026**, not promised for that date.

Doctor does not detect the tampering, and `booley host doctor` can itself
trigger it. A clean Doctor run or a clean diff is not a security clearance: Git
configuration and hooks don't show up in the diff.

Until it is fixed, after untrusted agent work:

- Inspect Git only inside an already-running Sandbox.
- Avoid host Git on that checkout, including your editor's automatic Git
  integration and Booley commands that call Git (`booley init`,
  `booley session refresh`, `booley host doctor`). No host Booley command
  is known to be safe there.
- Don't approve host execution of Project files such as workspace tasks or
  `.envrc`.
- For a stronger boundary, use a disposable VM or a separate machine without
  valuable credentials or data.

## Entering the Sandbox

Run the `booley session` commands on the host, after `booley init`:

- `booley session up` creates or starts the Sandbox and prints a pairing link
  to Booley UI. Open it in a browser on the host within 5 minutes to pair that
  browser. The link holds a one-time token, so treat it like a password.
- `booley session pair` prints a new link, for a second browser or after
  Booley UI's pairing page shows "Invalid pairing token" (the link was already
  used or is older than 5 minutes).
- `booley session up --no-ui` starts no Booley UI, for scripted Sandboxes. It
  doesn't stop one that already runs: run `session down` first.
- `booley session status` reports whether the Sandbox is running, stopped, or
  absent, or has a pending recovery, and whether Booley UI and the
  [Dashboard](USAGE.md#the-dashboard) run.
- `booley session enter` opens a shell inside the Sandbox, starting it if
  needed; `booley session enter -- <command>` runs one command and exits.
- `booley session down` stops and removes the Sandbox.
  [What survives `session down`](#what-survives-session-down) lists what Booley
  UI keeps for the next `up`.
- `booley session refresh` rebuilds only what changed and recreates the
  Sandbox. It is safe to rerun after a failure and doesn't touch tracked
  files; when it reports pending file changes, run `booley init`.

Booley UI lists the Project under its `[project].name` from
[`booley.toml`](CONFIG.md#booleytoml). Booley sets that name again each time
the Sandbox starts, so a name you give the Project in Booley UI lasts only
until then.

A Booley UI thread's terminal is a
[container terminal](USAGE.md#read-this-first): it runs inside the Sandbox, so
type in-Sandbox commands there. Ending a `session enter` command, with
`Ctrl-C` or by closing the shell, stops everything it started, background
processes included, except a Flow or Specialist started from the Dashboard:
that Standalone Job keeps running until it finishes or the Sandbox stops.
`session down`, `session up --rebuild`, and a `session refresh` that replaces
the Sandbox also stop any `booley flow` or `booley specialist` run typed in a
container terminal; each first prints a warning naming every Standalone Job it
stops.

## Project settings (`[sandbox]`)

The Project's `booley.toml` `[sandbox]` table shapes that Project's
container:

```toml
[sandbox]
memory = "8g"                                  # container memory limit; unset = no limit
# swap = "2g"                                  # swap beyond memory; default a quarter of memory
# image = "booley-sandbox-riscv"               # Sandbox Image to use, see Custom sandbox image
# pip_requirements = ["sim-requirements.txt"]  # Python packages to bake into the image
# mount_host_skills = true                     # also load your own agent skills
# mask_paths = ["private/notes"]               # directories the agent must not see
```

`memory` sets the [Memory Budget](CONFIG.md#jobs--concurrency-jobs) that
admits Jobs.

`swap` is the swap the Sandbox may use beyond `memory`. Unset, it is a quarter
of `memory`, but no more than the swap your Docker host has: `memory = "12g"`
allows 3 GiB of swap. `swap = "0"` gives a Sandbox no swap, and `swap` has no
effect without `memory`. The debug shell uses the same limits, with 4 GB of
memory when `memory` is unset. Without swap the Memory Budget is smaller; see
[CONFIG.md](CONFIG.md#jobs--concurrency-jobs).

Every `[sandbox]` change takes effect when you
[apply it](#applying-sandbox-changes).

### Hiding directories (`[sandbox].mask_paths`)

List directories, relative to the Project Root, that the Developer Agent must
not read: reference answers, a competing implementation, private notes. Each
one appears empty and read-only inside the Sandbox; the files on the host are
untouched. Paths must be relative with no `..`, and you can hide a
subdirectory of `.booley/` but not `.booley` itself. If any entry is invalid,
`booley init` reports it and hides nothing.

Masking hides the working tree only. A file committed to Git is still
readable from Git history, so keep files you want hidden out of the
repository.

### Host skills (`[sandbox].mount_host_skills`)

The Sandbox carries Booley's own `booley-*` skills. Set
`mount_host_skills = true` (default `false`) to also give the agent your
personal skills from `~/.claude/skills` (Claude Code) and `~/.agents/skills`
(Codex). Each is mounted read-only; symlinked skills work. Booley's built-in
skills win a name clash, and so does `~/.claude/skills` over
`~/.agents/skills`. Adding, removing or re-linking a skill is a change to
apply, like any setting.

### Python dependencies (`[sandbox].pip_requirements`)

The Sandbox has no package index access while Flows run, so a Project's Python
packages (cocotb BFMs, test helpers) are baked into its image:

1. Put the pins in a plain requirements file in the repository, for example
   `sim-requirements.txt`. If the upstream project keeps them in `tox.ini`,
   `setup.py`, or a CI workflow, copy them out.
2. List the file in `booley.toml`. Paths are relative to the Project Root, and
   nothing is discovered automatically; if a listed file is missing, Booley
   stops with an error.

    ```toml
    [sandbox]
    pip_requirements = ["sim-requirements.txt", "python/tb/requirements.txt"]
    ```

3. [Apply the change](#applying-sandbox-changes). Booley builds a
   Project image on top of the selected base and switches to it; you don't set
   `image`. The file is read only at build time, so apply again after each
   edit.

**What is left out.** Booley skips these lines and warns about each one:

- Lines that need files outside the requirements: editable installs (`-e`),
  includes (`-r`, `-c`), and local or `file:` paths. Install those at runtime
  instead.
- Pins on `fusesoc`, `edalize`, and Booley itself. Booley manages these, and
  an older pin would break its Flows.

Every other pin wins over the base image, including `cocotb`, and Booley prints
a notice for each version it changes.

<details markdown>
<summary>With a cocotb testbench</summary>

The base image ships cocotb 2.x with `cocotbext-axi` and `cocotbext-uart`. A
testbench that needs cocotb 1.x or other BFMs bakes its own stack:

- **Copy the project's full pinned test stack.** Module-level imports such as
  `cocotb_test.simulator` run when cocotb loads the testbench, so one missing
  package stops it loading at all.
- **Add `setuptools`** if anything fails on a missing `distutils`: the Sandbox
  runs Python 3.14, which has none, and packages such as `cocotb-test` 0.2.0
  still import it.
- **Check the exact import** the testbench uses in a container terminal, since
  `import cocotb_test` can succeed while `import cocotb_test.simulator` fails:

    ```bash
    python -c "import cocotb_test.simulator, cocotb; print(cocotb.__version__)"
    ```

The first `booley flow sim` after the rebuild is your test of the combination:
a pin can't fix a cocotb that doesn't work with the image's Verilator (imports
succeed but simulation hangs). See
[Cocotb Targets](FLOW-SIM.md#cocotb-targets-python-testbenches).

</details>

## Custom sandbox image

To add tools that must exist in every container before anything runs, such
as an extra EDA tool, write a Dockerfile at `.booley/common/docker/Dockerfile`
in the main checkout and [apply the change](#applying-sandbox-changes).
Every worktree uses that one copy, and it is not committed:

```dockerfile
FROM booley-sandbox
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends my-tool \
    && rm -rf /var/lib/apt/lists/*
USER agent
```

- `FROM` must name the image the Project selects: `booley-sandbox` by
  default, `booley-sandbox-riscv` when `[sandbox] image` selects it. With a
  different `FROM`, `init` reports the mismatch and ignores the file.
- End as the unprivileged `agent` user. Switch to `root` only to install
  packages, then switch back.
- For a multi-stage Dockerfile, or one whose `FROM` uses a build argument, add
  a `# booley:parent=<image>` line naming the Booley image it builds on, so
  Booley knows when to rebuild.

Booley names and selects the built image itself, never edits your Dockerfile,
and rebuilds the image when the Booley base image underneath it changes.

To add tools on top of `pip_requirements`, edit the `.booley/common/docker/Dockerfile`
that Booley generates for it. Booley stops regenerating a file once you edit
it; to take over a generated file without editing it, add a `# booley:keep`
line.

**An image you manage yourself.** If `[sandbox].image` names an image Booley
doesn't know, Booley neither builds nor updates it; applying changes to it
[takes different steps](#applying-sandbox-changes).

For per-checkout preparation, such as building firmware, use
[worktree setup hooks](CONFIG.md#worktree-setup-hooks-booleyconfighooks)
instead of the image.

<details markdown>
<summary>With the RISC-V image</summary>

RISC-V CPU projects compile firmware before simulating. Select the RISC-V
image, and stack a [custom Dockerfile](#custom-sandbox-image) on it with
`FROM booley-sandbox-riscv` if you need more:

```toml
[sandbox]
image = "booley-sandbox-riscv"
# pip_requirements = ["requirements.txt"]   # still works; builds on the RISC-V image
```

It adds to the base Sandbox:

- a RISC-V GCC (newlib, multilib for rv32 and rv64) under both the
  `riscv64-unknown-elf-` and `riscv32-unknown-elf-` prefixes;
- `srec_cat` (srecord) and `dtc` (device-tree compiler);
- Spike, the upstream reference instruction-set simulator, for comparing
  against your core;
- the ratified RISC-V specifications for offline use in `$BOOLEY_RISCV_DOCS`
  (`/opt/riscv-docs`): the unprivileged and privileged ISA manuals, the debug
  specification, and the ELF psABI.

Booley downloads the image that matches your Booley version; a failed
download is an error. Exact versions are in
[SUPPORTED-EDA-TOOLS](SUPPORTED-EDA-TOOLS.md#versions-in-the-sandbox-image),
disk space in [INSTALL](INSTALL.md#host-bootstrap).

</details>

## Commercial EDA provisioning

A licensed EDA tool can't ship in the Sandbox image, so Booley can mount one
installed on the host instead: read-only, at `/opt/booley-eda/vivado`, and the
tool runs inside the Sandbox. Today this covers only **Vivado 2025.2 on a
Linux x86-64 host**: not on Windows, macOS, or Arm.

A host administrator registers the installation and grants it to one Project
folder; `booley.toml` only asks for it, and never holds license servers,
license file paths, or license environment variables.

Run these commands on the host, outside the Sandbox:

1. Install Vivado 2025.2.
2. Register the installation, pointing at its release root (the directory
    that holds `Vivado/bin/vivado`):

    ```bash
    booley eda installation register vivado-2025.2 --kind vivado --source /tools/Xilinx/2025.2
    ```

3. Grant it to the Project. A Grant is tied to the Project's exact path: a
    moved or copied Project needs a new one.

    ```bash
    booley eda grant add /path/to/project --kind vivado --installation vivado-2025.2
    ```

4. Ask for it in the Project's `booley.toml`:

    ```toml
    [eda.vivado]
    provisioning = "host"   # default "image"
    ```

5. [Apply the change](#applying-sandbox-changes).

`booley projects` lists every Project on this machine with its Grants. If
Vivado will not start, run `booley host doctor`.
Flow options and optimization profiles are in [FLOW-FPGA.md](FLOW-FPGA.md).

**Floating licenses are experimental.** `booley eda license register` records a
FlexNet license server, and `booley eda grant add --license-profile` gives the
Project access to it. This path has not been tested against real paid-seat
checkouts, so don't rely on it yet.

## Host configuration (`config.toml`)

Settings for every Project on this machine live in
`~/.config/booley/config.toml` (or `$XDG_CONFIG_HOME/booley/config.toml`).
The file is optional; without it you get these defaults:

```toml
[sandbox]
idle_timeout_seconds = 7200   # stop a Sandbox after 2 hours with no use
max_sessions = 4              # running Sandboxes allowed on this Docker daemon
egress_allowlist = []         # extra hostnames Sandboxes may reach
egress = "proxy"              # "proxy" or "unproxied"
```

These keys are host-only: `booley.toml` rejects them, and Booley stops on an
unknown key or an invalid value.

- **`idle_timeout_seconds`**: a Sandbox stops after this long with no Booley
  activity, no open Booley UI page and no terminal session in it. A Job started
  from the Dashboard counts as activity while it is running or queued.
- **`max_sessions`**: counts every Booley Sandbox on the Docker daemon, across
  all Projects. At the limit, starting another one fails with a list of the
  running Sandboxes; Booley never stops existing work to make room. Free a
  slot with `booley session down`, or raise the limit.
- **`egress = "proxy"`** (default): Sandboxes reach the network only through
  Booley's proxy, which allows the Claude and OpenAI API and login hosts plus
  the hostnames in `egress_allowlist` and their subdomains. Each entry is a
  bare hostname such as `pypi.org`: no scheme, path, port, IP address, or
  wildcard. The list is shared: every hostname on it is reachable from every
  Project's Sandbox.
- **`egress = "unproxied"`**: Sandboxes get direct network access, including
  to services on the host's Docker gateway address. It can't be combined with a
  non-empty `egress_allowlist`.

After editing the file, run `booley bootstrap`. A changed `egress` also needs
[each Project's Sandbox recreated](#applying-sandbox-changes); until
then a running Sandbox keeps its previous mode.

To switch `egress` without editing the file, run
`booley bootstrap --egress unproxied` (or `proxy`). It records the mode,
bootstraps, and lists the running Sandboxes to recreate; add `--check-only` to
preview the change.

## Agent CLI logins in the Sandbox

Every Sandbox offers both [Agent CLIs](CONFIG.md#agent-clis-agent), Claude
Code and Codex. Each one bills under its own
[`auth`](CONFIG.md#pinning-what-bills-agent-auth). Under `subscription`,
the Sandbox never reads or copies host logins; sign each CLI in once per
Sandbox inside Booley UI (not its Welcome setup): click the thread details
icon at the top right, then the arrow next to **Booley Dashboard**, and choose
**Sign in to Claude** or **Sign in to Codex**. Then click the link in the
terminal, which opens in your own browser; for Claude, paste the code it gives
you back into the terminal. The login and session history stay across restarts
and rebuilds. Codex sign-in uses a device code, so first enable device-code
login in your ChatGPT security settings, or ask your workspace admin to allow
it. Under `api_key`, keys come from your shell
environment or, for Codex, from `booley auth --cli codex`. After you export a
different set of credential variables or first run `booley auth --cli codex`,
[apply the change](#applying-sandbox-changes) before the Sandbox starts
again.

Booley's tools and skills work in both CLIs, so a plain `claude` or `codex` in
a container terminal has them.

After changing `auth`,
[apply the change](#applying-sandbox-changes). Changing `auth` changes
which API keys the Sandbox receives and which sign-in actions Booley UI offers,
and the agent inside can edit `booley.toml`, so review `[agent]` edits before
you apply them.

## Git credential helpers in the Sandbox

Any process in the Sandbox, the Developer Agent included, can ask a Git
credential helper in the Sandbox's system or global gitconfig for your Git
logins. Doctor names each helper and how to remove or
[waive](DOCTOR.md#doctor-waivers-doctor-waiverstoml) it.

## Booley UI in the Sandbox

Booley UI (built on open-source [T3 Code](https://github.com/pingdotgg/t3code))
runs inside the Sandbox. Booley reaches it through a relay on the host that
listens on `127.0.0.1` only, so only a browser on this machine can open it. A
paired browser stays paired across `session up` unless another process has
taken the relay's port.

### What survives `session down`

- **Threads and browser pairings** live in a Docker volume, one per Project.
  [`booley projects forget --purge <project>`](CLI-REFERENCE.md#projects-on-this-machine--host)
  removes it.
- **Booley UI's worktrees** are in `.booley/t3-worktrees/` of the Project's
  main checkout on the host. They stay plain Git worktrees if the volume is
  lost, usable from a container terminal.
- **Booley UI's logs** in that volume are capped: each time Booley UI starts,
  the oldest are deleted until at most 200 MB remain.

### What Booley's policy turns off

Booley UI runs under a managed policy:

- Telemetry, remote connections and update checks are off.
- Threads run only with
  [Claude or Codex](#agent-cli-logins-in-the-sandbox).
- A thread's runtime mode is capped at `auto`, below **Full access**. In Codex
  threads, the Sandbox itself provides filesystem and network isolation instead
  of Codex's nested sandbox, while approval checks remain active.
- **Start from remote** is off by default for a new thread you start, but not
  for a scheduled task; see
  [Starting a worktree from the remote](#starting-a-worktree-from-the-remote).

Booley mounts the policy read-only, so the Developer Agent cannot change it.

### Starting a worktree from the remote

> **Warning: don't create a scheduled task with Booley UI's default settings.**
> A new scheduled task starts every run in a new worktree with
> **Start from remote** on. Under the default egress proxy, unless the proxy
> allows your remote's host, every run then fails as described below. Booley
> cannot prevent this: the managed UI policy can neither turn scheduled tasks
> off nor change this default. Before you save a task, turn
> **Start from remote** off, or allow the remote's host.

A thread or scheduled task that works in a new worktree starts it from a base
branch. Booley UI's **Start from remote** switch picks which copy of that
branch: on, Booley UI first fetches it from your remote; off, it takes the
branch as it is in your local repository.

- **A thread you start** has the switch off. You can turn it on for that
  thread before you send its first message.
- **A scheduled task** has the switch on when you create it.
- **A thread's agent** cannot start a worktree from the remote.

Under the default [egress proxy](#host-configuration-configtoml), the Sandbox
reaches your remote only if the proxy allows the remote's host. Otherwise,
with the switch on, Booley UI reports "Worktree setup failed" at
"Fetch base branch", and the thread or the scheduled run never starts. Fix it
in one of two ways:

- Turn **Start from remote** off. A thread keeps the setting it was sent
  with, so start a new thread with the switch off; for a scheduled task,
  edit the task.
- If Git reaches the remote over HTTPS, add the remote's host, such as
  `github.com`, to
  [`egress_allowlist`](#host-configuration-configtoml). For an SSH remote,
  turn the switch off.

### Booley UI tools turned off in the Sandbox

Booley UI gives every agent thread a set of tools of its own: starting threads,
delegating, rendering HTML, the preview browser, and more. In the Sandbox,
Claude and Codex threads that Booley UI starts cannot use the following tools.
If Claude reports `No such tool available` for one of them, or Codex reports
`The Booley Sandbox turns off the T3 Code tool`, this is why. The tools are
those for scheduled tasks, linking machines, moving a thread, managing UI
projects, devices, secrets, external tool servers, and Booley UI feedback.
Booley
[handles Agent CLI sign-in and API keys](#agent-cli-logins-in-the-sandbox)
itself, so the secrets tool is off.

### Opening files in a host editor

Booley UI's **Open in VS Code** button is disabled in the Sandbox. Use your own
editor on the host instead: open the Project Root, or a thread's worktree under
`.booley/t3-worktrees/` in the Project's main checkout. After untrusted agent
work, first read the advice on the
[known escape](#known-sandbox-escape-through-shared-git-metadata).

## Applying Sandbox changes

A Sandbox keeps the settings, Booley version, and the Flows, Specialists, and
custom MCP (Model Context Protocol) tools it started with. After a change, run
these on the host:

| Change | Image Booley builds | Image you manage |
|---|---|---|
| Sandbox settings: `[sandbox]` or `[agent]` in `booley.toml`, a [custom Dockerfile](#custom-sandbox-image), `egress` in [`config.toml`](#host-configuration-configtoml), an [EDA Grant](#commercial-eda-provisioning) | `booley session refresh` | `booley session down`, `booley init --seed`, `booley session up` |
| Booley upgrade, after you [upgrade on the host](INSTALL.md#upgrade) | `booley session refresh` | Rebuild your image with the new Booley wheel, then `booley session down`, `booley init --seed`, `booley session up` |
| `[flows.<name>].enabled`, `[specialists.<name>].enabled`, or [custom MCP tools](CONFIG.md#custom-mcp-tools) | `booley session down`, then `booley session up` | The same |
| `[flows.fpga].enabled` with `[eda.vivado]` and a Vivado Grant | As a Sandbox settings change | As a Sandbox settings change |
| Other `config.toml` keys | `booley bootstrap` | `booley bootstrap` |

- Until you recreate the Sandbox after an upgrade, Doctor in it warns
  `upgrade.runtime-stale`. After the upgrade, type `/booley-heal` in a Claude
  Code or Codex chat in the new Sandbox; it runs the
  [upgrade review](DOCTOR.md#upgrade-review).
- `booley session refresh` leaves the running Sandbox's Flows, Specialists, and
  custom MCP tools unchanged when nothing else changed (it prints
  `kept: already current`); that is why they need `down` then `up`.
- An image you manage is one `[sandbox].image` names but Booley doesn't build;
  `booley session refresh` refuses it, and `booley init --seed` rewrites the
  container settings without building an image. See
  [Custom sandbox image](#custom-sandbox-image).
- Until you apply a settings change, a running Sandbox keeps working, but
  `booley session up` and `booley session enter` don't start a stopped one;
  after an image change they start it from the old image. On Windows, also run
  `booley session refresh` after each daylight-saving change (see
  [Windows support](INSTALL.md#windows-support)).

---

Found a problem with the Sandbox?
[Open an issue on GitHub](https://github.com/boldaxolotl/Booley/issues/new) or
email [boldaxolotl@proton.me](mailto:boldaxolotl@proton.me).
