# Booley: keep the hierarchy of each module named in [[synth_waivers]].
set_property -quiet KEEP_HIERARCHY TRUE [get_cells -hierarchical -quiet -filter {ORIG_REF_NAME == absent || REF_NAME == absent}]
set_property -quiet KEEP_HIERARCHY TRUE [get_cells -hierarchical -quiet -filter {ORIG_REF_NAME == al || REF_NAME == al}]
set_property -quiet KEEP_HIERARCHY TRUE [get_cells -hierarchical -quiet -filter {ORIG_REF_NAME == al_attr || REF_NAME == al_attr}]
set_property -quiet KEEP_HIERARCHY TRUE [get_cells -hierarchical -quiet -filter {ORIG_REF_NAME == icg || REF_NAME == icg}]
set_property -quiet KEEP_HIERARCHY TRUE [get_cells -hierarchical -quiet -filter {ORIG_REF_NAME == inc_a || REF_NAME == inc_a}]
set_property -quiet KEEP_HIERARCHY TRUE [get_cells -hierarchical -quiet -filter {ORIG_REF_NAME == prim_lat || REF_NAME == prim_lat}]
set_property -quiet KEEP_HIERARCHY TRUE [get_cells -hierarchical -quiet -filter {ORIG_REF_NAME == ring_ro || REF_NAME == ring_ro}]
set_property -quiet KEEP_HIERARCHY TRUE [get_cells -hierarchical -quiet -filter {ORIG_REF_NAME == ro_wrap || REF_NAME == ro_wrap}]
