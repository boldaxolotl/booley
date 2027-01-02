#!/usr/bin/env bash
set -euo pipefail

pdk_root="${1:-/opt/pdk}"
evidence_dir="${2:-}"
liberty="${pdk_root}/cell/lib/NangateOpenCellLibrary_typical_ccs.lib"
tech_lef="${pdk_root}/nangate45/Nangate45_tech.lef"
stdcell_lef="${pdk_root}/nangate45/Nangate45_stdcell.lef"
layer_rc="${pdk_root}/nangate45/Nangate45.rc"

for required in "$liberty" "$tech_lef" "$stdcell_lef" "$layer_rc"; do
  test -r "$required"
done

work="$(mktemp -d)"
# Export partial diagnostics before removing scratch space, preserving the
# probe's status even when an evidence copy fails.
retain_evidence() {
  status=$?
  trap - EXIT
  if test -n "$evidence_dir"; then
    if (( status == 0 )); then
      # Keep successful probes strict: an unmatched required pattern must fail
      # the export, as it did before failure-time retention was introduced.
      shopt -u nullglob
    else
      shopt -s nullglob
    fi
    files=("$work"/check_dut_*.txt "$work"/yosys*.log
      "$work"/log_abc_*.txt "$work"/openroad-*.log
      "$work"/run_openroad-*.tcl "$work"/synth*.ys "$work"/placed-*.v)
    for single in check_dut.txt premap_check_dut.txt; do
      if test -f "$work/$single"; then
        files+=("$work/$single")
      fi
    done
    for directory in abc-control collision-preserve collision-attribute comb-loop tristate repair-off repair-on; do
      if (( status == 0 )) || test -d "$work/$directory"; then
        files+=("$work/$directory")
      fi
    done
    if (( ${#files[@]} )); then
      if ! mkdir -p "$evidence_dir" || ! cp -R -- "${files[@]}" "$evidence_dir"/; then
        echo '::warning::Could not retain all OpenROAD runtime evidence.' >&2
        if (( status == 0 )); then
          status=1
        fi
      fi
    fi
  fi
  rm -rf "$work"
  exit "$status"
}
trap retain_evidence EXIT
mkdir -p "$work/reports"

# Loading the Qt-backed entry point catches runtime-library omissions without
# needing a display server in CI.
QT_QPA_PLATFORM=offscreen openroad -gui -exit -no_init -no_splash /dev/null \
  2>&1 | tee "$work/openroad-gui.log"

cat > "$work/dut.v" <<'VERILOG'
module dut(input wire clk, input wire [3:0] data_i, output reg data_o);
  always @(posedge clk)
    data_o <= (data_i[0] & data_i[1]) | (data_i[2] ^ data_i[3]);
endmodule
VERILOG

cat > "$work/openroad_dut.v" <<'VERILOG'
module dut(input wire clk, input wire [7:0] data_i, output wire [7:0] data_o);
  wire buffered_data;
  wire [7:0] unused_qn;
  wire \u_core.acc[7] , inverted_state, next_state;
  BUF_X1 u_probe_buffer (.A(data_i[0]), .Z(buffered_data));
  DFF_X1 u_probe_register_0 (.D(buffered_data), .CK(clk), .Q(data_o[0]), .QN(unused_qn[0]));
  DFF_X1 u_probe_register_1 (.D(data_i[1]), .CK(clk), .Q(data_o[1]), .QN(unused_qn[1]));
  DFF_X1 u_probe_register_2 (.D(data_i[2]), .CK(clk), .Q(data_o[2]), .QN(unused_qn[2]));
  DFF_X1 u_probe_register_3 (.D(data_i[3]), .CK(clk), .Q(data_o[3]), .QN(unused_qn[3]));
  DFF_X1 u_probe_register_4 (.D(data_i[4]), .CK(clk), .Q(data_o[4]), .QN(unused_qn[4]));
  DFF_X1 u_probe_register_5 (.D(data_i[5]), .CK(clk), .Q(data_o[5]), .QN(unused_qn[5]));
  DFF_X1 u_probe_register_6 (.D(data_i[6]), .CK(clk), .Q(data_o[6]), .QN(unused_qn[6]));
  DFF_X1 u_probe_register_7 (.D(data_i[7]), .CK(clk), .Q(\u_core.acc[7] ), .QN(unused_qn[7]));
  INV_X1 u_probe_output (.A(\u_core.acc[7] ), .ZN(data_o[7]));
  DFF_X1 u_probe_source (.D(inverted_state), .CK(clk), .QN(inverted_state));
  INV_X1 u_probe_level (.A(inverted_state), .ZN(next_state));
  DFF_X1 u_probe_sink (.D(next_state), .CK(clk));
endmodule
VERILOG

cat > "$work/dut.sdc" <<'SDC'
create_clock -name clk -period 10.0 [get_ports clk]
set_input_delay 0.2 -clock clk [get_ports {data_i[*]}]
set_output_delay 0.2 -clock clk [get_ports {data_o[*]}]
SDC

PYTHONPATH=/booley-source/src python - "$work" "$liberty" "$tech_lef" "$stdcell_lef" "$layer_rc" <<'PY'
import sys
from pathlib import Path

from booley.flows.synth.backends.openroad.timing import OpenRoadPdk, write_openroad_script
from booley.flows.synth.backends.pipeline import SynthSpec
from booley.flows.synth.backends.yosys.core import build_yosys_script
from booley.flows.synth.backends.yosys.tristate import write_tristate_map
from booley.flows.synth.mode import SynthMode
from booley.flows.synth.timing import StaTimingConfig

work, liberty, tech_lef, stdcell_lef, layer_rc = map(Path, sys.argv[1:])


def write_yosys_script(path: Path, script: str) -> None:
    path.write_text("\n".join(script.split("; ")) + "\n", encoding="utf-8")


def probe_spec(design: str, liberty_path: Path, abc_recipe: str | None) -> SynthSpec:
    """Minimal sv2v-frontend spec: the probe only renders the script text."""
    return SynthSpec(
        design_name=design,
        sources=(),
        inc_dirs=(),
        defines=(),
        params={},
        liberty=liberty_path,
        liberty_found=True,
        flatten=False,
        abc_recipe=abc_recipe,
        frontend="sv2v",
        timing=StaTimingConfig(mode=SynthMode.LOGICAL),
    )


yosys_script = build_yosys_script(
    probe_spec("dut", liberty, "balanced"),
    sources=[work / "dut.v"],
    inc_dirs=[],
    work_dir=work,
    tristate_buffer=write_tristate_map(liberty, work),
)
write_yosys_script(work / "synth.ys", yosys_script)
undriven_script = yosys_script.replace(
    "read_liberty -lib -nooverwrite -setattr booley_check_library",
    "add -wire intentional_undriven 1; add -assert intentional_undriven; "
    "read_liberty -lib -nooverwrite -setattr booley_check_library",
)
write_yosys_script(work / "synth-undriven.ys", undriven_script)

abc_control_dir = work / "abc-control"
abc_control_dir.mkdir()
abc_control_script = build_yosys_script(
    probe_spec("dut", liberty, "balanced"),
    sources=[work / "dut.v"],
    inc_dirs=[],
    work_dir=abc_control_dir,
    tristate_buffer=write_tristate_map(liberty, abc_control_dir),
)
abc_control_script = abc_control_script.replace(
    " -dont_use FA_X1 -dont_use HA_X1", ""
)
write_yosys_script(abc_control_dir / "synth.ys", abc_control_script)

collision_liberty = work / "collision.lib"
collision_liberty.write_text(
    """library(test) {
  cell(BUF_X1) {
    area: 1;
    pin(A) { direction: input; }
    pin(Z) { direction: output; function: \"A\"; }
  }
}
""",
    encoding="utf-8",
)


def write_collision_case(label: str, design_name: str, rtl: str) -> None:
    run_dir = work / label
    run_dir.mkdir()
    source = run_dir / "dut.v"
    source.write_text(rtl, encoding="utf-8")
    script = build_yosys_script(
        probe_spec(design_name, collision_liberty, None),
        sources=[source],
        inc_dirs=[],
        work_dir=run_dir,
        tristate_buffer=write_tristate_map(collision_liberty, run_dir),
    )
    write_yosys_script(run_dir / "synth.ys", script)


write_collision_case(
    "collision-preserve",
    "collision_preserve",
    "module BUF_X1(input A, output Z); assign Z = A; endmodule\n"
    "module collision_preserve(input A, output Z); "
    "BUF_X1 u_buf(.A(A), .Z(Z)); endmodule\n",
)
write_collision_case(
    "collision-attribute",
    "collision_attribute",
    "(* booley_check_library = 1 *) module marker(input A, output Z); "
    "assign Z = A; endmodule\n"
    "module collision_attribute(input A, output Z); "
    "marker u_marker(.A(A), .Z(Z)); endmodule\n",
)

# A real combinational loop: the pre-mapping check must count it even though
# the final check, run after mapping to black-box Liberty cells, cannot.
comb_loop_dir = work / "comb-loop"
comb_loop_dir.mkdir()
(comb_loop_dir / "dut.v").write_text(
    "module dut(input wire en, input wire x, output wire y);\n"
    "  wire a, b;\n"
    "  assign a = ~(b & en);\n"
    "  assign b = a | x;\n"
    "  assign y = b;\n"
    "endmodule\n",
    encoding="utf-8",
)
write_yosys_script(
    comb_loop_dir / "synth.ys",
    build_yosys_script(
        probe_spec("dut", liberty, "balanced"),
        sources=[comb_loop_dir / "dut.v"],
        inc_dirs=[],
        work_dir=comb_loop_dir,
        tristate_buffer=write_tristate_map(liberty, comb_loop_dir),
    ),
)

# Tristate drivers: a two-driver inout pad and an internal bus. The pad must
# map to the liberty's tristate-buffer cell and the bus must become logic.
# Both driver pairs sit in one module: with flatten off (this probe's spec),
# drivers in different instances on one net stay a multi-driven finding.
tristate_dir = work / "tristate"
tristate_dir.mkdir()
(tristate_dir / "dut.v").write_text(
    "module dut(input wire clk, input wire en, input wire [1:0] x, "
    "input wire [1:0] z, inout wire [1:0] pad, output reg [1:0] q);\n"
    "  wire [1:0] bus;\n"
    "  assign pad = en ? x : 2'bz;\n"
    "  assign pad = en ? 2'bz : z;\n"
    "  assign bus = en ? x : 2'bz;\n"
    "  assign bus = en ? 2'bz : z;\n"
    "  always @(posedge clk) q <= bus;\n"
    "endmodule\n",
    encoding="utf-8",
)
write_yosys_script(
    tristate_dir / "synth.ys",
    build_yosys_script(
        probe_spec("dut", liberty, "balanced"),
        sources=[tristate_dir / "dut.v"],
        inc_dirs=[],
        work_dir=tristate_dir,
        tristate_buffer=write_tristate_map(liberty, tristate_dir),
    ),
)

pdk = OpenRoadPdk(tech_lef=tech_lef, stdcell_lef=stdcell_lef, layer_rc=layer_rc)
for label, repair_timing in (("repair-off", False), ("repair-on", True)):
    run_dir = work / label
    report_dir = run_dir / "reports"
    report_dir.mkdir(parents=True)
    write_openroad_script(
        "dut",
        liberty,
        work / "openroad_dut.v",
        (work / "dut.sdc",),
        pdk,
        report_dir,
        run_dir,
        StaTimingConfig(
            mode="physical",
            utilization_pct=20.0,
            repair_timing=repair_timing,
            placement_density=0.65,
        ),
        target="synth_dut",
        source_sdc_paths=(work / "dut.sdc",),
    )
    (work / f"run_openroad-{label}.tcl").write_text(
        (run_dir / "run_openroad.tcl").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
PY

yosys -q -s "$work/synth.ys" > "$work/yosys.log" 2>&1
grep -Fq "Found and reported 0 problems." "$work/check_dut.txt"
grep -Fq "Found and reported 0 problems." "$work/premap_check_dut.txt"
if grep -F "used but has no driver" "$work/check_dut.txt"; then
  exit 1
fi
if grep -E '^(Warning:|ERROR:)' "$work/yosys.log"; then
  exit 1
fi
test -s "$work/log_abc_dut.txt"
if grep -E 'Warning:|ERROR:' "$work/log_abc_dut.txt"; then
  exit 1
fi
cp "$work/check_dut.txt" "$work/check_dut_driven.txt"
cp "$work/log_abc_dut.txt" "$work/log_abc_dut_driven.txt"

yosys -q -s "$work/abc-control/synth.ys" > "$work/abc-control/yosys.log" 2>&1
grep -Fq 'ABC: Warning: Detected 2 multi-output cells (for example, "FA_X1").' \
  "$work/abc-control/log_abc_dut.txt"

yosys -q -s "$work/synth-undriven.ys" > "$work/yosys-undriven.log" 2>&1
grep -Fq 'Warning: Wire dut.\intentional_undriven is used but has no driver.' \
  "$work/check_dut.txt"
cp "$work/check_dut.txt" "$work/check_dut_undriven.txt"
cp "$work/log_abc_dut.txt" "$work/log_abc_dut_undriven.txt"

yosys -q -s "$work/collision-preserve/synth.ys" \
  > "$work/collision-preserve/yosys.log" 2>&1
grep -Fq "Found and reported 0 problems." \
  "$work/collision-preserve/check_collision_preserve.txt"
grep -Fq "module BUF_X1" "$work/collision-preserve/synth_collision_preserve.v"
grep -Fq "assign Z = A;" "$work/collision-preserve/synth_collision_preserve.v"

if yosys -q -s "$work/collision-attribute/synth.ys" \
  > "$work/collision-attribute/yosys.log" 2>&1; then
  echo "reserved-attribute collision unexpectedly succeeded" >&2
  exit 1
fi
grep -Fq "Assertion failed" "$work/collision-attribute/yosys.log"
test ! -e "$work/collision-attribute/synth_collision_attribute.v"

yosys -q -s "$work/comb-loop/synth.ys" > "$work/comb-loop/yosys.log" 2>&1
PYTHONPATH=/booley-source/src python - "$work/comb-loop" <<'PY'
import sys
from pathlib import Path

from booley.flows.synth.flow import SynthMetrics
from booley.flows.synth.warnings import parse_synth_diagnostics

run_dir = Path(sys.argv[1])


def require(condition, message):
    # An explicit exit, not assert: python -O must not turn the check off.
    if not condition:
        sys.exit(f"comb-loop check failed: {message}")


final_check = (run_dir / "check_dut.txt").read_text(encoding="utf-8")
diagnostics = parse_synth_diagnostics(
    {
        "yosys": (run_dir / "yosys.log").read_text(encoding="utf-8"),
        "premap_check": (run_dir / "premap_check_dut.txt").read_text(encoding="utf-8"),
        "final_check": final_check,
    }
)
require(diagnostics.structural.complete, "structural evidence is incomplete")
require(
    diagnostics.structural.comb_loops == 1,
    f"expected 1 loop, counted {diagnostics.structural.comb_loops}",
)
# Loop warnings are informational: the Synth Waiver verdict fails each unwaived
# loop, not the warning's disposition. Other warnings (for example from ABC)
# do not matter here.
loop_groups = [
    group
    for group in diagnostics.warnings.representatives
    if group.category == "combinational_loop"
]
require(
    bool(loop_groups) and all(group.disposition == "informational" for group in loop_groups),
    "loop warnings are not all informational",
)
# With no Synth Waiver the counted loop is unwaived, so the run fails.
metrics = SynthMetrics(comb_loops=diagnostics.structural.comb_loops)
require(metrics.unexpected_comb_loops == 1, "the loop is not unwaived")
require(metrics.has_critical, "an unwaived loop does not fail the run")
PY

yosys -q -s "$work/tristate/synth.ys" > "$work/tristate/yosys.log" 2>&1
if grep -E '^(Warning:|ERROR:)' "$work/tristate/yosys.log"; then
  exit 1
fi
grep -Fq "Found and reported 0 problems." "$work/tristate/check_dut.txt"
grep -Fq "Found and reported 0 problems." "$work/tristate/premap_check_dut.txt"
grep -Fq "TBUF_X1" "$work/tristate/stat_dut.txt"
if grep -F '$_TBUF_' "$work/tristate/synth_dut.v"; then
  exit 1
fi

run_openroad() {
  local label="$1"
  local run_dir="$work/$label"
  (
    cd "$run_dir"
    openroad -exit run_openroad.tcl 2>&1 | tee "$work/openroad-${label}.log"
  )
  grep -Fq "BOOLEY_STAGE: global_placement" "$work/openroad-${label}.log"
  grep -Fq "BOOLEY_STAGE: detailed_placement" "$work/openroad-${label}.log"
  grep -Eq 'Design area [0-9.]+ u?m\^2' "$work/openroad-${label}.log"
  grep -Eq '\[INFO RSZ-0026\] Removed [1-9][0-9]* buffers\.' \
    "$work/openroad-${label}.log"
  if grep -E '^\[WARNING ' "$work/openroad-${label}.log"; then
    exit 1
  fi
  test -s "$run_dir/openroad_dut.v"
  if grep -F "u_probe_buffer" "$run_dir/openroad_dut.v"; then
    exit 1
  fi
  cp "$run_dir/openroad_dut.v" "$work/placed-${label}.v"
}

run_openroad "repair-off"
run_openroad "repair-on"
grep -Fq "BOOLEY_STAGE: repair_timing" "$work/openroad-repair-on.log"

# Top-N timing reports (default N = 10): the CSVs list several worst-first
# paths, the first one matches the worst-slack marker, and the text report
# lists every CSV endpoint. It is capped to the same paths: the CSV count plus
# a few near ties (the cap carries a 1e-6 rounding margin).
# The worst paths are named from the real STA objects: the Q net, the QN net of a
# register without one, the cell name without either, and an output port.
PYTHONPATH=/booley-source/src python - "$work" <<'PY'
import re
import sys
from pathlib import Path

from booley.flows.synth.backends.openroad.reporting import parse_openroad_results

work = Path(sys.argv[1])
log = (work / "openroad-repair-on.log").read_text(encoding="utf-8")
reports = work / "repair-on" / "reports"


def require(condition, message):
    # An explicit exit, not assert: python -O must not turn the check off.
    if not condition:
        sys.exit(f"top-N timing report check failed: {message}")


named = [
    (path.kind, path.start, path.end, path.levels)
    for path in parse_openroad_results(log, None).worst_paths
]
require(
    named
    == [
        ("reg2reg", "inverted_state", "u_probe_sink", 1),
        ("overall", "u_core.acc[7]", "data_o[7]", 1),
    ],
    f"worst paths are {named}",
)

for csv_name, text_name, marker in (
    ("overall.csv.rpt", "overall.rpt", "STA_WORST_SLACK_NS"),
    ("pre_repair.csv.rpt", "pre_repair.rpt", "STA_PRE_REPAIR_WORST_SLACK_NS"),
):
    rows = (reports / csv_name).read_text(encoding="utf-8").splitlines()
    slacks = [float(row.rsplit(",", 1)[1]) for row in rows]
    require(2 <= len(slacks) <= 10, f"{csv_name} lists {len(slacks)} paths")
    require(slacks == sorted(slacks), f"{csv_name} is not worst first: {slacks}")
    logged = re.search(rf"^{marker}: (\S+)$", log, re.MULTILINE)
    require(logged and float(logged.group(1)) == slacks[0], f"{marker} is not row 1")
    text = (reports / text_name).read_text(encoding="utf-8")
    listed = text.count("slack (")
    require(
        len(slacks) <= listed <= len(slacks) + 2,
        f"{text_name} lists {listed} paths for {len(slacks)} CSV rows",
    )
    for row in rows:
        endpoint = row.split(",")[1]
        require(endpoint in text, f"{text_name} misses CSV endpoint {endpoint}")

hold_path = reports / "hold.rpt"
require(hold_path.is_file(), "hold.rpt was not written")
hold_text = hold_path.read_text(encoding="utf-8")
require("Path Type: min" in hold_text, "hold.rpt lacks 'Path Type: min'")
require("Path Type: max" not in hold_text, "hold.rpt contains 'Path Type: max'")
hold_listed = hold_text.count("slack (")
require(2 <= hold_listed <= 12, f"hold.rpt lists {hold_listed} paths")
hold_slacks = [
    float(m)
    for m in re.findall(r"^\s*([-+]?\d+(?:\.\d+)?)\s+slack \(", hold_text, re.MULTILINE)
]
require(
    len(hold_slacks) == hold_listed,
    f"hold.rpt parsed {len(hold_slacks)} slacks for {hold_listed} entries",
)
require(hold_slacks == sorted(hold_slacks), f"hold.rpt is not worst first: {hold_slacks}")
PY
