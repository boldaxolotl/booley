# Commercial EDA (booley-setup reference)

Load this when Step 0: the repository's flows use a commercial EDA tool (today
Vivado) or the user asks for the `fpga` Flow; read the Step 0 section before the
`fpga` verdict. Later Steps: plan row 14 selects host-provisioned EDA. It
extends `steps/0-plan.md` (row 14), `steps/2-project-config.md` (`fpga` Targets)
and `steps/4-doctor.md` (deep FPGA).

## Step 0: license reachability and row 14

- **License reachability.** A licensed-EDA-tool Flow is only real if the
  administrator can register an approved License Profile and its fixed server
  answers. The Sandbox must receive licensing only through Booley's
  policy-owned relay; Project configuration cannot supply a license endpoint.
  If the approved server is unreachable indefinitely, that flow is red, not
  yellow: a working wrapper is worth nothing without a license the EDA tool can
  check out.

14. **Commercial EDA authority** — for host-provisioned Vivado: the registered
    installation, optional License Profile, exact Project Grant, approved test
    window, and who confirms the policy works. Never plan a host command path.

## Host-authority bootstrap

Run this section on the host only when approved plan row 14 selects a
host-provisioned EDA installation. The plan must already name the opaque
registration, canonical installation root, exact Project Root, and whether an
approved License Profile is available.

First put the provisioning request in `.booley/config/booley.toml`; for the
current policy:

```toml
[eda.vivado]
provisioning = "host"
```

Then run the host-owned authority commands from the Project Root. The Grant is
the single source of truth selecting the planned Installation Registration:

```console
booley eda installation register vivado_2025_2 \
  --kind vivado --source /path/to/Xilinx/2025.2
booley eda grant add /canonical/project/root \
  --kind vivado --installation vivado_2025_2
booley init --seed
booley host doctor
```

If the administrator has approved a fixed floating-license topology, register
it before the Grant and add `--license-profile <name>` to `grant add`:

```console
booley eda license register <name> \
  --server-ipv4 <literal-ipv4> --server-hostid <server-hostid> \
  --lmgrd-port <fixed-port> --vendor-port <fixed-port>
```

Do not invent those values from Project files. When the approved paid-site
inputs are unavailable, omit the License Profile and record floating licensing
as an experimental, unverified limitation. After the authority and `booley host
doctor` are clean, create the issued Sandbox and move into it as item 3 of the
[execution phase](../SKILL.md#execution-phase-after-an-approved-plan) says, then
continue the rest of this step there; in a one-step run, the skill to invoke
again is `booley-setup 2`.

## Step 2: fpga Targets and seats

- **`fpga` Targets:** `flow: generic`, `flow_options: {tool: vivado, …}`;
  `xdc` is a typed fileset, `top` is `toplevel`, and the board `part` plus
  `out_of_context` live in Target `flow_options`. **No `hooks:`** (see the
  validator rules below).

**No `fpga` hooks.**
 A Target classified by its `fpga` name axis (or an
  unprefixed vendored Target using the `tool: vivado` fallback) must not declare
  a `hooks:` block. Commercial provisioning is a fixed, reviewed Booley policy;
  Project-supplied imperative hooks are not part of that policy.
  Resolution-time `generators` are fine for `fpga` (they run inside the
  Sandbox).

## Step 4: FPGA in deep Doctor

- **FPGA**: plain Doctor runs the marked FPGA Targets through the real setup and
  source-inspection path and probes Vivado. Deep Doctor runs a full
  implementation on each marked Target, which can take a long time; tell the
  user before launching it, and fix a failure like any other deep failure.
