#!/bin/sh
# Native build of this project, run by .github/scripts/ecp5_corpus.py in a sibling of the
# Flow's build directory. SRC is the sources' relative path there.
# Commands: orangecrab-examples verilog/usb_acm_device/Makefile, without ecppack.
# Changed: sources are named $SRC/..., and nextpnr also gets `--seed 1 --report report.json`.
set -eu
U=$SRC/verilog/usb_acm_device
{
    for name in edge_detect serial usb_fs_in_arb usb_fs_in_pe usb_fs_out_arb usb_fs_out_pe usb_fs_pe \
        usb_fs_rx usb_fs_tx_mux usb_fs_tx usb_reset_det usb_serial_ctrl_ep usb_uart_bridge_ep usb_uart_core; do
        echo "read_verilog $U/blocks/usbserial/usb/$name.v"
    done
    echo "read_verilog $U/usb_acm_device.v"
    echo "synth_ecp5 -top usb_acm_device"
    echo "write_json netlist.json"
} >synth.ys
yosys -s synth.ys
nextpnr-ecp5 --seed 1 --report report.json --json netlist.json --25k --package CSFBGA285 --lpf "$SRC/verilog/orangecrab_r0.2.1.pcf"
