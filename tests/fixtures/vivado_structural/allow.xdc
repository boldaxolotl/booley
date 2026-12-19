# A user constraint allowing the loop inside every u_al instance.
set_property ALLOW_COMBINATORIAL_LOOPS TRUE [get_nets -hierarchical -filter {NAME =~ u_al/*}]
