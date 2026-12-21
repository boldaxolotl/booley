# Cocotb testbenches (booley-setup reference)

Load this when Step 0 finds a cocotb testbench (a Python test module that
imports `cocotb`), or plan row 4 is `cocotb` or `mixed`. It extends
`steps/0-plan.md` (testbench style, rows 2, 5 and 7) and
`steps/2-project-config.md` (Cocotb Targets). Booley's packaged
`refs/cocotb_tb_style_guide.md` (not this skill's `refs/`) covers authoring new
Python testbenches.

## Step 0: feasibility and decisions

**Sentinel archaeology applies to SV/UVM testbenches only.** A Cocotb Target
scores from `results.xml` and ignores `pass_sentinels`/`fail_sentinels` outright
— do not go hunting for pass/fail wording in a Python TB, and record row 5 as
`none — cocotb`. On a cocotb repo the equivalent up-front work is the **pin
set** (row 7): the project's `tox.ini`/`requirements.txt` era decides whether it
runs at all.

**Row 2: Target count.** **Cocotb** — **one Target per test module**, always.
`cocotb_module` is a per-Target flow option, so a second test module is
structurally a second Target: 8 test modules ⇒ 8 sim Targets. This is not
over-authoring, it is the only shape that runs.

**Matrix scaling.** Config variants *multiply* the module count (8 cocotb
modules × 3 define flavors = 24 sim Targets), and every one of them is a `.core`
target and a `tests.toml` section. Only targets explicitly marked in
`flow_options.booley.doctor` join the `doctor --deep` matrix. Do not author the
full matrix at setup: pick the **one baseline flavor** the project actually
verifies today, author that row of the matrix, and record the rest as a deferred
follow-up (adding a flavor later = duplicating the module Targets with its
define set). Name them `sim_<module>` and, only when a second flavor lands,
`sim_<module>_<flavor>`. If the baseline row alone still exceeds ~12 Targets,
make the cut a **grill question** rather than generating them.

## Step 2: Cocotb Targets

### Cocotb Targets

The project's testbench flavor — `sv`, `cocotb`, or `mixed` with a default —
is a **project convention fixed at setup**, not a per-session choice
and was decided in the plan's row 4 (a mandatory grill
question in Step 0); read it from `SETUP-PLAN.md`, don't re-ask. Targets
authored here embody it, and the Developer Agent follows the existing
Target's shape.

A **Cocotb Target** is an ordinary sim Target whose flow options declare the
Python test module. The authoring shape:

```yaml
filesets:
  rtl:
    files:
      - rtl/counter.sv
    file_type: systemVerilogSource
  tb:
    files:
      - tb/test_counter.py: { file_type: user, copyto: test_counter.py }
      # multi-file TBs: copyto preserves the package layout in the build root
      - tb/helpers/util.py: { file_type: user, copyto: helpers/util.py }
    tags: [tb]                     # Source Isolation partition, same as SV

targets:
  sim_cocotb:
    filesets: [rtl, tb]
    toplevel: counter              # what the Python TB attaches to (see below)
    flow: sim
    flow_options:
      tool: icarus                 # v1: icarus or verilator
      cocotb_module: test_counter  # marks this as a Cocotb Target
      iverilog_options: [-g2012]   # SystemVerilog sources need -g2012
      # For verilator, replace iverilog_options with:
      # verilator_options: [--timing, --x-assign, unique, --x-initial, unique]
      timescale: 1ns/1ps
```

Rules that differ from SV Targets:

- **`toplevel` is whatever the Python TB attaches to.** Usually the DUT itself:
  no HDL wrapper, cocotb's `dut` handle IS the toplevel. **But not for
  interface-based designs.** If the DUT carries SystemVerilog interfaces on its
  ports (`taxi_axis_if.snk s_axis_tx`), cocotb's BFMs bind to interface
  *instances* (`AxiStreamBus.from_entity(dut.s_axis_tx)`) — and an instance has
  to be instantiated somewhere, so such projects ship a thin HDL wrapper per
  testbench that declares the interfaces and instantiates the DUT. **That
  wrapper is the `toplevel`**, and it is often named after the test module
  (`toplevel: test_taxi_eth_mac_10g` + `cocotb_module: test_taxi_eth_mac_10g`).
  This works as-is — do not go hunting for a way to make the DUT the toplevel;
  point `toplevel` at the module the TB actually drives. (The same design will
  also need a *flat-port* wrapper for lint/synth — a different wrapper, with
  plain signal ports; see the non-scalar-toplevel-ports determinant in
  `steps/0-plan.md`. Packed-struct ports are *not* this case and need no
  wrapper.)
- **`tests.toml` lists cocotb test IDs** (a plain test's function name; a
  generated test's rendered ID, such as `run_test_tx/ifg=12`; its bare function
  name matches no test and the run comes back inconclusive), and must **not**
  declare a `select` plusarg template — selection is an env-var filter Booley
  builds; a `select` on a Cocotb Target is a setup-time error (see
  TESTS_TEMPLATE.toml's cocotb section). `skip` works unchanged.
- **No sentinels.** The verdict comes from cocotb's `results.xml`; do not add
  `pass_sentinels`/`fail_sentinels` for a Cocotb Target's sake.
- **Image-provisioned only in v1**: the image pins cocotb 2.x
  plus `numpy`, `cocotbext-axi`, `cocotbext-uart` (no network in Booley Flows —
  anything else is vendored in the project tree; note `cocotbext-spi` has no
  cocotb-2.x-compatible release yet). Commercial simulators are unsupported.
- **A project on different pins bakes its own image.** Upstream testbenches
  that use `TestFactory` or `cocotb.utils.get_time_from_sim_steps` are
  **cocotb 1.x** and will not run on the 2.x base image. Point
  `[sandbox].pip_requirements` at the project's own pin set (from its
  `tox.ini` / `requirements.txt`) and re-run `booley init` to build the
  project image. `/booley-docs/SANDBOX.md` → "Python dependencies" says how
  `pip_requirements` bakes the pins. Booley speaks
  both dialects — it probes `cocotb-config --version` and emits `TESTCASE`
  instead of `COCOTB_TEST_FILTER` on 1.x, with no config from you.
  **Bake the FULL pinned stack, not the subset the TB seems to need.**
  Testbenches routinely `import cocotb_test.simulator` and `import pytest` at
  module scope for a pytest entry point Booley never calls (Booley drives the
  simulator itself). They look like trimmable test-*runner* deps, but they
  run at **import** time, so dropping them makes cocotb fail to import the
  testbench at all — and that costs an image rebuild plus a session recreate
  to undo.
- **Seeds.** Booley sets cocotb's seed variable (and passes
  `+verilator+seed+<seed>` on Verilator). Do **not** declare `seed`: it is an
  error on a Cocotb Target.
- **One module per Target.** Multiple test modules require multiple Targets.
- Point new-TB authoring at `refs/cocotb_tb_style_guide.md` (the SV
  `tb_style_guide.md` does not apply to Python testbenches).
