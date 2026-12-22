# Booley: Synth Waiver structural trace, run after synth_design (ADR 0109).
set booley_top [get_property TOP [current_design]]
array set booley_module {}
array set booley_parent {}
foreach booley_cell [get_cells -quiet -hierarchical -filter {IS_PRIMITIVE == 0}] {
    set booley_name [get_property ORIG_REF_NAME $booley_cell]
    if {$booley_name eq ""} {
        set booley_name [get_property REF_NAME $booley_cell]
    }
    set booley_module([get_property NAME $booley_cell]) $booley_name
    set booley_parent([get_property NAME $booley_cell]) [get_property PARENT $booley_cell]
}
proc booley_owner {cell} {
    global booley_top booley_module
    set parent [get_property PARENT $cell]
    if {$parent eq ""} {
        return [list "" $booley_top]
    }
    if {[info exists booley_module($parent)]} {
        return [list $parent $booley_module($parent)]
    }
    return [list $parent ""]
}
set booley_out [open booley_structural_findings.txt w]
puts $booley_out [join [list BOOLEY_STRUCTURAL scope "" "" $booley_top] "\t"]
foreach booley_name [lsort [array names booley_module]] {
    set booley_row [list BOOLEY_STRUCTURAL scope $booley_name $booley_parent($booley_name)]
    puts $booley_out [join [concat $booley_row [list $booley_module($booley_name)]] "\t"]
}
foreach booley_cell [get_cells -quiet -hierarchical -filter {PRIMITIVE_SUBGROUP == LATCH}] {
    set booley_row [list BOOLEY_STRUCTURAL latch [get_property NAME $booley_cell]]
    puts $booley_out [join [concat $booley_row [booley_owner $booley_cell]] "\t"]
}
# A check a user constraint disabled still runs here, then is disabled again.
set booley_disabled {}
foreach booley_check [get_drc_checks {LUTLP-1 LUTLP-2 MDRV-1}] {
    if {![get_property IS_ENABLED $booley_check]} {
        lappend booley_disabled $booley_check
        set_property IS_ENABLED true $booley_check
    }
}
report_drc -quiet -checks {LUTLP-1 LUTLP-2 MDRV-1} -name booley_structural
foreach booley_check $booley_disabled {
    set_property IS_ENABLED false $booley_check
}
set booley_number 0
foreach booley_violation [get_drc_violations -quiet -name booley_structural] {
    incr booley_number
    set booley_kind loop
    if {[get_property CHECK $booley_violation] eq "MDRV-1"} {
        set booley_kind multi_driven
    }
    set booley_cells [get_cells -quiet -of_objects $booley_violation]
    if {[llength $booley_cells] == 0} {
        puts $booley_out [join [list BOOLEY_STRUCTURAL $booley_kind $booley_number "" "" ""] "\t"]
    }
    foreach booley_cell $booley_cells {
        set booley_row [list BOOLEY_STRUCTURAL $booley_kind $booley_number]
        lappend booley_row [get_property NAME $booley_cell]
        puts $booley_out [join [concat $booley_row [booley_owner $booley_cell]] "\t"]
    }
}
close $booley_out
