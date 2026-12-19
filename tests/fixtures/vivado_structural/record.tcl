# Record booley_structural_findings.txt from design.sv (see README.md).
# rec.tcl, booley_structural_trace.tcl and booley_synth_waivers.xdc sit beside
# this script, written by Booley's enable_structural_trace.
set here [file normalize [file dirname [info script]]]
create_project -force rec [file join $here rec] -part xc7a35tcpg236-1
add_files [file join $here design.sv]
set_property file_type SystemVerilog [get_files design.sv]
set_property include_dirs $here [current_fileset]
set_property top top [current_fileset]
add_files -fileset constrs_1 -norecurse [file join $here allow.xdc]
add_files -fileset constrs_1 -norecurse [file join $here checks.xdc]
source [file join $here rec.tcl]
launch_runs synth_1
wait_on_run synth_1
