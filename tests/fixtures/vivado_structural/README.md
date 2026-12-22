# Recorded Vivado structural trace

`booley_structural_findings.txt` is the file the FPGA Flow's post-synthesis
hook wrote for `design.sv`, copied unchanged. The tests in
`tests/flows/fpga/backends/vivado/test_structural.py` parse it, so the parser
is covered without a Vivado license. `booley_structural_trace.tcl` and
`booley_synth_waivers.xdc` are the hook and the constraint that Booley wrote
for the recording. A test fails when Booley would now write either one
differently.

Recorded with Vivado v2025.2 (64-bit), SW Build 6299465, part
`xc7a35tcpg236-1`, on 11 DEC 2026.

## Cases in `design.sv`

| Case | Instance | Expected finding |
| --- | --- | --- |
| Plain, parameterized and nested ring oscillator wrapper | `u_ro0`, `u_ro1`, `u_mid/u_ro` | loop in `ro_wrap` |
| Accidental loop in the top module | none | loop in `top` |
| Ring oscillator wrapper inside an outer loop through the top module | `u_ro2` | loop in `ro_wrap` |
| Outer loop through `u_ro2` and the top module | `u_ro2` and top | loop in `top` |
| Ring whose stages are separate instances, one in a generate block | `u_ring` | loop in `ring_ro` |
| Ring of two sibling instances under the top module | `u_t0`, `u_t1` | loop in `top` |
| Loop allowed by `allow.xdc`, still an alert after synthesis | `u_al` | loop in `al` |
| Loop allowed by an RTL attribute | `u_aa` | loop in `al_attr` |
| Clock gate built from `always_latch` | `u_icg` | latch in `icg` |
| Instantiated `LDCE` | `u_pl` | latch in `prim_lat` |
| Two modules including `lat_body.svh` | `u_ia`, `u_ib` | latch in `inc_a`, latch in `inc_b` |
| Latch in the top module | none | latch in `top` |
| Two nets with two drivers each | none | two `multi_driven` findings in `top` |

The waived modules are `al`, `al_attr`, `icg`, `inc_a`, `prim_lat`,
`ring_ro` and `ro_wrap`, plus `absent`, which no module of `design.sv`
defines; Vivado reports no constraint warning for it. `inc_b` and `mid` are
not waived. `checks.xdc` disables the loop and multiple-driver checks, which
the hook still runs.

## Re-recording

Re-record whenever the hook in
`src/booley/flows/fpga/backends/vivado/structural.py` changes:

1. Copy `design.sv`, `lat_body.svh`, `allow.xdc`, `checks.xdc` and
   `record.tcl` into an empty folder and create an empty `rec.tcl` there.
2. From the repository root, write the hook and the waiver XDC into that
   folder, beside `rec.tcl`:

   ```bash
   PYTHONPATH=src python -c 'import sys; from pathlib import Path
   from booley.flows.fpga.backends.vivado.structural import enable_structural_trace
   enable_structural_trace(Path(sys.argv[1]), "rec",
       ("absent", "al", "al_attr", "icg", "inc_a", "prim_lat", "ring_ro", "ro_wrap"))' <folder>
   ```

3. In that folder run `vivado -mode batch -nojournal -source record.tcl`.
4. Copy `rec/rec.runs/synth_1/booley_structural_findings.txt`,
   `booley_structural_trace.tcl` and `booley_synth_waivers.xdc` here.
