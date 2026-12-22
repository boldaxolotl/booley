# Install

This guide installs the Booley CLI on your machine and prepares the host with
Host Bootstrap. Do it once per machine. To connect Booley to an RTL project
afterwards, follow [Setup](SETUP.md).

## Requirements

Booley supports Windows and Linux (Ubuntu 26.04 tested); macOS is not
supported. Designs must be SystemVerilog or Verilog: VHDL and UVM are not
supported. You need:

- Python 3.11+
- [Git 2.37.2+](https://git-scm.com/downloads/)
- [Docker](https://www.docker.com/), with about **4 GB** free for the image
  (**6 GB** with the RISC-V toolchain) plus room for build artifacts
- A web browser on this machine for Booley UI, the web interface the Sandbox
  serves.
- An agent CLI on the host PATH with credentials configured for Project Setup:
  [Claude Code](https://code.claude.com/docs/en/setup) (`claude`, the default)
  or [Codex](https://developers.openai.com/codex/cli) (`codex`)

<details markdown>
<summary>On Windows</summary>

A fresh Windows has no Python, only Microsoft Store shortcuts named `python`
and `py`. Install Python first, for example with
`winget install Python.Python.3.13`, then open a new terminal. You need no
Ubuntu and no EDA tools on Windows; see
[Windows support](#windows-support).

</details>

## Install Booley

With [pipx installed](https://pipx.pypa.io/latest/how-to/install-pipx.html),
install Booley and run Host Bootstrap:

<!-- booley-smoke:install -->
```bash
pipx install booley-rtl
booley bootstrap
```
<!-- /booley-smoke:install -->

Check that `booley --version` works.

## Upgrade

To upgrade an existing install:

<!-- booley-smoke:upgrade -->
```bash
pipx upgrade booley-rtl
booley bootstrap --update
```
<!-- /booley-smoke:upgrade -->

Then recreate each Project's Sandbox and run the upgrade review; see
[Applying Sandbox changes](SANDBOX.md#applying-sandbox-changes).

## Host Bootstrap

Host Bootstrap (`booley bootstrap`) prepares this machine once for every Booley
Project. It checks Git, Docker, and your agent CLI, installs Booley's skills for
Claude Code and Codex, and downloads or builds the Sandbox Image. It does not
touch any Project; you connect one later in [Setup](SETUP.md).

Run it again with `--update` after every upgrade. Other useful options:

- `booley bootstrap --check-only` reports pending work without changing
  anything, and exits 1 when work is pending.
- `booley bootstrap --force` refreshes Booley's host resources. It keeps your
  caches and files.

**Disk space.** When Booley builds an image locally, for example a Project's
own Dockerfile or pip requirements, it needs up to 40 GiB of free Docker space
during the build (47 GiB with RISC-V). The finished image takes about 4 GB
(6 GB with RISC-V). Booley checks first and stops with an estimate if Docker is
too full; it never deletes images, caches, or your data. Set
`BOOLEY_SKIP_IMAGE_DISK_PREFLIGHT=1` on one command to skip the check.

**Memory.** A local image build that compiles EDA tools from source needs
about 2 GiB of memory per compiler job. Verilator always compiles with 4
jobs. The other compile steps run one job per CPU, but no more jobs than the
memory Docker sees allows at 2 GiB each, and at least one; with less memory
they use fewer jobs and take longer. On Windows, that memory is the memory of
Docker Desktop's WSL2 VM.

**Build time.** A local image build can take over an hour.
Booley stops a build after 7200 seconds (2 hours); set
`BOOLEY_IMAGE_BUILD_TIMEOUT` to a larger number of seconds to allow more.

<details markdown>
<summary>On Windows</summary>

A local image build can take longer on Windows. See
[Windows support](#windows-support).

</details>

**Host settings.** Machine-wide Sandbox settings, such as
`egress = "unproxied"` (no egress proxy), live in
`~/.config/booley/config.toml`. Run `booley bootstrap --egress unproxied` to
record it (the only edit Booley makes to that file), or write the file yourself
and run Host Bootstrap again. See
[Host configuration](SANDBOX.md#host-configuration-configtoml).

## Windows support

Most open-source EDA tools are built for Linux, and building Verilator or Yosys
on Windows is a project of its own. Booley runs from a native Windows checkout
with Docker Desktop: every EDA tool runs inside the Sandbox, so you don't build
them on Windows or install Ubuntu. A WSL-hosted checkout is an optional
advanced workflow, not a requirement.

EDA runs can be slower than on Linux, because the container reads your
checkout through a Windows bind mount, and local image builds take longer.
The `fpga` Flow doesn't run on Windows: it needs a Vivado installed on a Linux
host; see
[Commercial EDA provisioning](SANDBOX.md#commercial-eda-provisioning).

## Next

- Set up your own project: [Setup](SETUP.md) takes you through Project
  Initialization, the `booley-setup` skill, and your first thread in Booley UI.
- Or start from a Project already set up for Booley, the
  [PicoRV32 demo](https://github.com/boldaxolotl/booley-prj-picorv32#readme).
