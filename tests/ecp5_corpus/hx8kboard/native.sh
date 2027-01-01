#!/bin/sh
# Native build of this project, run by .github/scripts/ecp5_corpus.py in a sibling of the
# Flow's build directory. SRC is the sources' relative path there.
# Commands: icestorm examples/hx8kboard/Makefile, without icepack and icetime.
# Changed: sources are named $SRC/..., and nextpnr gets `--seed 1 --report report.json`, not `--asc`.
set -eu
E=$SRC/examples/hx8kboard
yosys -p 'synth_ice40 -top top -json netlist.json' "$E/example.v"
nextpnr-ice40 --seed 1 --report report.json --hx8k --package ct256 --pcf "$E/hx8kboard.pcf" --json netlist.json
