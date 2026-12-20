# Contributing to Booley

For anyone changing Booley itself, human or agent: the development
environment, the most useful contributions, and how a change reaches `main`.
Read the [README](../../README.md) first;
[ARCHITECTURE.md](ARCHITECTURE.md),
[CODING_PRINCIPLES.md](CODING_PRINCIPLES.md),
[DOCS_PRINCIPLES.md](DOCS_PRINCIPLES.md),
[`.github/ci/README.md`](../../.github/ci/README.md) (CI policy),
[`AGENTS.md`](../../AGENTS.md), and the
[glossary map](../../GLOSSARY-MAP.md) own the rest.

You can port a commercial EDA tool (the highest priority), improve the
framework (architecture review, custom MCP tools, Specialists, tests, fixes), or
improve the experience without code (bug reports, docs, setup feedback,
requests). A code change starts with [Getting set up](#getting-set-up).

## Getting set up

Booley needs Python 3.11 or later.

```bash
git clone https://github.com/boldaxolotl/Booley.git
cd Booley
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"     # editable install plus test and lint tools (pytest, Ruff, Pyright)
pytest                      # tests/ serially; pass a path or -k for a fast subset
```

Native B-Wave tests skip until you build the binary
([Agent source-development checks](#agent-source-development-checks)).

CI installs with `-c .github/ci/constraints.txt`, a committed file that pins
every dependency version. The plain install above always works; to reproduce
CI's exact versions, add the flag:
`pip install -e ".[dev]" -c .github/ci/constraints.txt`. After changing
dependencies in `pyproject.toml`, regenerate the file:

```bash
uv pip compile pyproject.toml --all-extras --universal --python-version 3.11 -o .github/ci/constraints.txt
```

### Building a candidate wheel

To test an installed Booley made from your checkout, commit first (Sandbox
Image verification rejects `+dirty` stamps and dirty checkouts), then from the
checkout root, with the editable environment active:

```bash
python3 -m pip install build
rm -rf build/ dist/
(
    set -e
    trap 'rm -f src/booley/_build_commit.py' EXIT
    PYTHONPATH=src python3 -P -c 'from pathlib import Path; from booley.runtime.images.build_stamp import BuildProfile, write_build_stamp; write_build_stamp(Path.cwd(), profile=BuildProfile.RUNTIME_IMAGE)'
    python3 -P -m build --wheel
)
```

Clearing `build/` avoids packing stale modules. To check the wheel without
touching your editable install:

```bash
wheel=$(ls dist/booley_rtl-*.whl)
wheel_env=$(mktemp -d)
python3 -m venv "$wheel_env/venv"
"$wheel_env/venv/bin/python" -m pip install "$wheel"
(cd "$wheel_env" && "$wheel_env/venv/bin/booley" --version)
rm -rf -- "$wheel_env"
```

Host commands such as `booley bootstrap` refuse this throwaway environment:
each machine has one host installation, which owns the skills under `~/.agents`
and `~/.claude`, and only a wheel in a persistent environment qualifies. To
make your candidate wheel that installation, install it in a persistent
environment and run `booley bootstrap --update --source-checkout <checkout>`
from it, and set `BOOLEY_SOURCE_CHECKOUT=<checkout>` for Project image builds.
Host Bootstrap needs `ensurepip` or `virtualenv`; on Debian and Ubuntu, install
`pythonX.Y-venv`. For isolated testing, see the
[QA Host runbook](../../qa/shared/qa-host/RUNBOOK.md).

### Agent source-development checks

Agents don't use the `.venv` workflow above. They run the read-only Agent
Readiness Check, `.github/scripts/agent_readiness.py`, at the points
[`AGENTS.md`](../../AGENTS.md) names; its output lists each command. It never
installs Booley and runs commands from a shared tools-only environment against
the active worktree's source. Rules the output doesn't spell out:

- The default `python` test profile skips `native_bwave` tests.
  `--test-profile full` adds them and must collect all of `tests/`, unfiltered;
  a skipped native test counts as a failure.
- Native tests use this checkout's `crates/bwave/target/debug/bwave` only.
  Readiness never builds it, and rebuilding it during a run invalidates the run.
- Readiness output contains local paths; don't publish it.

## The #1 priority: port commercial EDA tools

Booley's biggest gap is **EDA tool coverage**. The open-source stack
(Verilator, Icarus, Verible, Yosys, OpenROAD) runs in the Sandbox Image; the
one supported commercial EDA tool is **AMD Vivado 2025.2**, a
[Host-Provisioned Sandbox EDA Tool](../GLOSSARY.md#execution). Synopsys,
Cadence, and Siemens tools are not supported yet. **The maintainer has no
license for them**, so porting one from a licensed installation is the most
valuable contribution. The last column says whether Edalize 0.6.8, the version
Booley pins, already has a node for its flow API:

| Vendor | EDA tool | Edalize |
|---|---|---|
| Synopsys | **VCS** (sim) | Flow-API node |
| Synopsys | **SpyGlass** (lint), **Design Compiler** (synth) | Legacy API only |
| Synopsys | **Verdi** (waveform/debug), **Fusion Compiler** | None |
| Cadence | **Xcelium** (sim) | Flow-API node |
| Cadence | **Genus** (synth) | Legacy API only |
| Cadence | **HAL** (lint) | None |
| Siemens | **Questa / ModelSim** (sim) | Legacy API only (`modelsim`) |
| Siemens | **Questa Lint / AutoCheck** (lint) | None |

**Lint is the cheapest high-value port:** the `lint` Flow already turns the
findings of Verilator and Verible into one verdict. Formal EDA tools
(**JasperGold**, Questa Formal, VC Formal) check properties and need a new
Booley Flow with its own verdict shape, not a `lint` EDA tool; **Jasper
Superlint** could fit under `lint`. CDC/RDC apps (SpyGlass CDC, Questa CDC)
also need their own Flow.

Booley never distributes proprietary code: an integration drives the EDA tool's
own CLI inside the Sandbox. Booley doesn't trust Project configuration with
host access: it cannot supply host paths, commands, mounts, or arbitrary
environment values. So a commercial integration needs a reviewed, built-in
provisioning and licensing policy like Vivado's: a host-owned [EDA Installation
Registration](../GLOSSARY.md#configuration), a [Project
Grant](../GLOSSARY.md#configuration), and one fixed read-only mount point
(Vivado's is `/opt/booley-eda/vivado`). Only the host source path the
administrator registers may vary.

### How a port works: two moving parts

A port is almost always these two steps, in order.

**1. Invocation: does FuseSoC/Edalize already drive it?**

Edalize runs the EDA tool. Booley uses its **flow API**, where each EDA tool is
a node in a flow such as `sim` or `lint`; a **legacy-API** backend must be
ported to a flow-API node first. The Verible node Booley ships
(`src/booley/data/edalize/verible.py`) is the worked example, and Edalize's
legacy
[SpyGlass backend](https://github.com/olofk/edalize/blob/main/edalize/spyglass.py)
gives SpyGlass a head start.

- **Edalize has a flow-API node:** wire the Target's `flow_options.tool` value
  ([TARGETS.md](../user/TARGETS.md)) through the built-in Booley Flow. The
  `fpga` Flow always builds with Vivado.
- **Edalize has no node:** contribute one upstream first. Booley has no
  Project-defined escape hatch for host commands.

Either way, the provisioning, licensing, security, Doctor, and end-to-end
validation policy above applies; a node is necessary but not enough.
[SUPPORTED-EDA-TOOLS.md](../user/SUPPORTED-EDA-TOOLS.md) shows how Vivado is
set up; built-in Flows live in `src/booley/flows/`.

**2. Interpretation: Booley needs the result parsing.**

Getting the EDA tool to run is half the port. The other half turns its raw
output into a structured verdict plus metrics, written per EDA tool:

- **Simulators:** see the adapters in
  [`src/booley/flows/sim/backends/`](../../src/booley/flows/sim/backends/).
  Users can't select a new one until the full runtime policy and licensed
  end-to-end evidence land with it.
- **Synthesis, timing, implementation:** parse vendor reports into QoR (quality
  of results: area, timing, power); see `src/booley/flows/fpga/` and
  `src/booley/flows/synth/`.
- **Waveform tools** (such as Verdi with FSDB) would feed B-Wave, Booley's
  waveform debug tool: the harder, more valuable end.

Build parsers against **real logs from a licensed run**; a parser checked only
against made-up output is provisional.

### Before you start a port

- **Open an issue first** naming the EDA tool, your license and host
  situation, and whether Edalize covers invocation. The maintainer can't
  reproduce your environment, so a port is a collaboration.
- **IP rule: don't commit proprietary output.** Vendor logs, reports, and
  VCD/FSDB headers can leak design and EDA-tool internals. Commit a
  *synthetic* fixture in the tool's output format.

## Other welcome contributions

- **Architecture review:** say what in [ARCHITECTURE.md](ARCHITECTURE.md) is
  wrong and why; an argued issue beats a tidy-up PR.
- **Custom MCP tools and Custom Flows:** see [MCP-TOOLS.md](MCP-TOOLS.md).
- **Bug reports and feedback:** tell the `/booley-feedback` skill in your own
  project; no GitHub account or PR needed
  ([USAGE.md](../user/USAGE.md#when-booley-itself-misbehaves)). Saying whether
  Booley earned its setup cost helps decide what gets built next.
- **Docs:** corrections, gaps, and clearer onboarding.

## Development basics

- **Run the tests before opening a PR**; design and test rules are in
  [CODING_PRINCIPLES.md](CODING_PRINCIPLES.md).
- **One concern per PR**, within the size caps of
  [coding principle 18](CODING_PRINCIPLES.md#18-pull-requests-stay-small).
- **Add a changelog fragment** in `changelog.d/` for a user-visible change;
  never edit `CHANGELOG.md` ([rules](../../changelog.d/README.md)).
- **Pyright exclusions** live in `[tool.pyright] exclude`; **test timeouts** in
  `tests/timeout_headroom.py` and `tests/conftest.py`.
- **Register** Sandbox-only tests in `tests/sandbox_only.py`
  ([why](../../.github/ci/README.md#sandbox-only-tests)) and OS-specific tests
  in `tests/os_specific.py`
  ([why](../../.github/ci/README.md#os-specific-tests)).
- **Keep assertions out of `contextlib.suppress`**;
  `.github/scripts/check_suppressed_assertions.py` enforces it.

## Feature Flags and releases

[ADR 0095](../adr/0095-gate-major-features-behind-feature-flags.md) sets the
policy for what a patch release may carry and when a Feature Flag is needed.

To gate a feature:

1. Register it in `FEATURE_FLAGS` in `src/booley/config/feature_flags.py` with
   a name, a one-line summary, and the tracking issue.
2. Gate a CLI command in `GATED_COMMANDS`, an MCP tool in `GATED_MCP_TOOLS`,
   and a packaged skill in `GATED_SKILLS`.
   For any other surface (a CLI option or a configuration key), call
   `feature_enabled(name)` where the surface is built, in the change that first
   gates it.
3. Keep the generated references flag-off. Write no user doc for the feature
   until the PR that deletes the flag.
4. In tests, use the `feature_flags` fixture. To try the feature, add
   `[features]` with `enable = ["<name>"]` to a Project's `booley.toml`, and
   run the command from inside that Project.

## Writing docs

Follow [DOCS_PRINCIPLES.md](DOCS_PRINCIPLES.md). A docs PR gets the label
`docs-premerge` or `docs-postreview`
([doc-change-classes.md](agents/doc-change-classes.md)).

Docs the Developer Agent reads in the Sandbox ship inside the package: edit
only the sources listed in `SHIPPED_DOCS` in `src/booley/runtime/images/packaged_docs.py`,
never a rendered copy under `src/booley/data/docs/`. Its module docstring
explains the render and the link rules.

## From branch to `main`

Branch, pull request, and merge-queue rules are in
[`AGENTS.md`](../../AGENTS.md) and [merge-queue.md](agents/merge-queue.md);
fork PRs need no setup
([confidential-content.md](agents/confidential-content.md)). Merging doesn't
publish: a release is a versioned commit on `main` tagged `v*`.

Questions? Open an issue, especially if it starts with "I have a licensed copy
of…".
