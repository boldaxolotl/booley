#!/bin/sh
# Native build of this project, run by .github/scripts/ecp5_corpus.py in a sibling of the
# Flow's build directory. SRC is the sources' relative path there.
# Commands: orangecrab-examples verilog/blink/Makefile, without ecppack.
# Changed: sources are named $SRC/..., and nextpnr also gets `--seed 1 --report report.json`.
set -eu
yosys -p "read_verilog $SRC/verilog/blink/blink.v; synth_ecp5 -json netlist.json"
nextpnr-ecp5 --seed 1 --report report.json --json netlist.json --25k --package CSFBGA285 --lpf "$SRC/verilog/orangecrab_r0.2.1.pcf"
