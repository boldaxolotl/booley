// `mem/rom.hex` holds word i = i, so the ROM is wires.
module rom_top (
    input  logic       clk,
    input  logic [3:0] d,
    output logic [3:0] q
);
  logic [3:0] addr_q;
  logic [3:0] rom[16];
  // Yosys runs in the Target's `synth` build directory; `copyto` lands in this one (#8661).
  initial $readmemh("../booley_qa_synth_1/synth_rom/rom.hex", rom);
  always_ff @(posedge clk) begin
    addr_q <= d;
    q <= rom[addr_q];
  end
endmodule
