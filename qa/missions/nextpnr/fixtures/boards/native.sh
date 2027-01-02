#!/bin/sh
# Build a board Target the way its upstream Makefile does, then compare nextpnr's
# report with the one the fpga Flow left. Run it in the Sandbox from the Project
# Root, after `booley flow fpga --target <target>`:
#   sh native.sh <target>
# Changed from upstream: a report instead of a bitstream, and the options Booley
# always passes: `--seed 1`, `--timing-allow-fail`, `--<lpf|pcf>-allow-unconstrained`.
# It builds beside the Flow's directory because Yosys's result depends on the
# relative source paths.
set -eu
target=$1
root=$PWD
cd .booley/build/edalize/fpga
rm -rf "native-$target"
mkdir "native-$target"
cd "native-$target"
src=$(echo ../"$target"-fusesoc/*/"$target"/src/*)
# Both builds read the copies FuseSoC made, so first check that these are current.
(cd "$src" && find . -type f) | while read -r file; do
    cmp "$src/$file" "$root/$file"
done
case $target in
fpga_hx8kdemo) # picorv32 picosoc/Makefile, hx8kdemo.asc
    p=$src/picosoc
    yosys -q -p 'synth_ice40 -top hx8kdemo -json netlist.json' \
        "$p/hx8kdemo.v" "$p/spimemio.v" "$p/simpleuart.v" "$p/picosoc.v" "$src/picorv32.v"
    nextpnr-ice40 -q --seed 1 --report report.json --hx8k --package ct256 \
        --timing-allow-fail --pcf-allow-unconstrained \
        --json netlist.json --pcf "$p/hx8kdemo.pcf"
    ;;
fpga_ulx3s_hello) # prjtrellis examples/ulx3s/85k.mk, hello.config
    p=$src/examples/ulx3s
    # Read inside the script, as the Flow does: naming the file as an argument
    # moves the Fmax of this design by 10 %.
    yosys -q -p "read_verilog $p/hello.v; synth_ecp5 -top top -json netlist.json"
    nextpnr-ecp5 -q --seed 1 --report report.json --85k --package CABGA381 \
        --timing-allow-fail --lpf-allow-unconstrained \
        --json netlist.json --lpf "$p/ulx3s_v20.lpf"
    ;;
*)
    echo "unknown board Target: $target" >&2
    exit 2
    ;;
esac
cmp report.json "../$target/report.json"
echo "exact: $target"
