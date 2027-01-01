#!/bin/sh
# Native build of this project, run by .github/scripts/ecp5_corpus.py in a sibling of the
# Flow's build directory. SRC is the sources' relative path there.
# Commands: icestorm examples/up5k_rgb/Makefile, without icepack and icetime.
# Changed: sources are named $SRC/..., and nextpnr gets `--seed 1 --report report.json`, not `--asc`.
set -eu
E=$SRC/examples/up5k_rgb
yosys -p 'synth_ice40 -top top -json netlist.json' "$E/rgb.v"
nextpnr-ice40 --seed 1 --report report.json --up5k --package sg48 --pcf "$E/rgb.pcf" --json netlist.json
