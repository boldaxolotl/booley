create_clock -name clk -period 10.0 [get_ports clk]
set_input_delay -clock clk 0.2 [get_ports d*]
set_output_delay -clock clk 0.0 [all_outputs]
