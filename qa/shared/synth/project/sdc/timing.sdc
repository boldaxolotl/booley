create_clock -name clk -period 10.0 [get_ports clk]
set_input_delay -clock clk 0.2 [get_ports {a b}]
set_input_delay -clock clk 9.5 [get_ports late]
set_output_delay -clock clk 0.0 [get_ports {product late_q}]
