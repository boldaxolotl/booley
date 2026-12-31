#!/bin/sh
# Native build of this project, run by .github/scripts/ecp5_corpus.py in a sibling of the
# Flow's build directory. SRC is the sources' relative path there.
# Commands: the Makefile and Tcl script that `fusesoc run --setup --target=orangecrab_r0.2 servant` writes, without ecppack.
# Changed: sources are named $SRC/..., and nextpnr also gets `--seed 1 --report report.json`.
set -eu
{
    echo "verilog_defaults -push"
    echo "verilog_defaults -add -defer"
    for name in rtl/serv_bufreg.v rtl/serv_bufreg2.v rtl/serv_alu.v rtl/serv_csr.v rtl/serv_ctrl.v rtl/serv_decode.v \
        rtl/serv_immdec.v rtl/serv_mem_if.v rtl/serv_rf_if.v rtl/serv_rf_ram_if.v rtl/serv_rf_ram.v rtl/serv_state.v \
        rtl/serv_debug.v rtl/serv_top.v rtl/serv_rf_top.v rtl/serv_aligner.v rtl/serv_compdec.v servile/servile_rf_mem_if.v \
        servile/servile_mux.v servile/servile_arbiter.v servile/servile.v servant/servant_timer.v servant/servant_gpio.v \
        servant/servant_mux.v servant/servant_ram.v servant/servant.v servant/servant_orangecrab.v; do
        echo "read_verilog $SRC/$name"
    done
    echo "chparam -set memsize 8192 servant_orangecrab"
    echo "verilog_defaults -pop"
    echo "synth_ecp5 -top servant_orangecrab"
    echo "write_json netlist.json"
} >synth.ys
yosys -s synth.ys
nextpnr-ecp5 --seed 1 --report report.json --json netlist.json --package CSFBGA285 --25k --lpf "$SRC/data/orangecrab_r02.lpf"
