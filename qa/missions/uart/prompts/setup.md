# Greenfield setup choices

Set up this new UART IP. Run plain `booley init`, then
`/booley-setup new` on the host; it runs `booley init --scaffold` with Verilator
for simulation and lint, a SystemVerilog testbench and ASIC support, and then
finishes the setup from the same session. My choices are already made, so you
don't need to ask:

- SystemVerilog HDL testbench, Verilator simulation and lint, and logical Yosys
  synthesis, all on the standard image.
- Also add an Icarus Verilog `-g2012` elaboration Target (`elab_uart_icarus`,
  using `flow: sim` with `tool: icarus` and `iverilog_options: [-g2012]`) over
  `rtl/qa_uart.sv` so the developer child can verify Icarus `-g2012`
  compatibility.
- Keep the ordinary Project source and core locations, and use literal commit
  messages that name the Project; we keep them as evidence.

Before you replace the generated counter, show that it passes and that plain and
deep Doctor are clean.
