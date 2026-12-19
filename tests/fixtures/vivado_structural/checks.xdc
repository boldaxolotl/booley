# A user constraint disabling every check the trace reads; the trace still runs them.
set_property IS_ENABLED false [get_drc_checks {LUTLP-1 LUTLP-2 MDRV-1}]
