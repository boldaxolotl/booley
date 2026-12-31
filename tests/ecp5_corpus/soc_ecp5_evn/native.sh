#!/bin/sh
# Native build of this project, run by .github/scripts/ecp5_corpus.py in a sibling of the
# Flow's build directory. SRC is the sources' relative path there.
# Commands: prjtrellis examples/soc_ecp5_evn/Makefile, without ecppack.
# Changed: sources are named $SRC/..., and nextpnr also gets `--seed 1 --report report.json`.
# The upstream LPF, which the Target does not list, is read from the Project root /work.
set -eu
E=$SRC/examples/soc_ecp5_evn
yosys -p "synth_ecp5 -top top -json netlist.json -top top" \
    "$E/top.v" "$E/pll.v" "$E/attosoc.v" "$E/picorv32.v" "$E/simpleuart.v"
nextpnr-ecp5 --seed 1 --report report.json --json netlist.json --lpf /work/examples/soc_ecp5_evn/ecp5evn.lpf --um5g-85k --freq 50 --package CABGA381
