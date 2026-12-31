#!/bin/sh
# Native build of this project, run by .github/scripts/ecp5_corpus.py in a sibling of the
# Flow's build directory. SRC is the sources' relative path there.
# Commands: the build_lattice_ecp5_evn.sh and lattice_ecp5_evn.ys that LiteX writes, without ecppack.
# Changed: sources are named $SRC/..., and nextpnr also gets `--seed 1 --report report.json`.
set -eu
{
    echo "verilog_defaults -push"
    echo "verilog_defaults -add -defer"
    echo "read_verilog $SRC/pythondata_cpu_vexriscv/verilog/VexRiscv.v"
    echo "read_verilog $SRC/lattice_ecp5_evn.v"
    echo "verilog_defaults -pop"
    echo 'attrmap -tocase keep -imap keep="true" keep=1 -imap keep="false" keep=0 -remove keep=0'
    echo "synth_ecp5 -top lattice_ecp5_evn"
    echo "write_json netlist.json"
} >synth.ys
yosys -s synth.ys
nextpnr-ecp5 --seed 1 --report report.json --json netlist.json --lpf "$SRC/lattice_ecp5_evn.lpf" --um5g-85k --package CABGA381 --speed 8 \
    --timing-allow-fail
