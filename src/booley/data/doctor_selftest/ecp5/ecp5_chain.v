// Known-answer input for deep Doctor's ECP5 check: exactly 20 flip-flops.
module booley_ecp5_chain (
  input  wire clk,
  input  wire d,
  output wire q
);
  reg [19:0] chain;
  always @(posedge clk) chain <= {chain[18:0], d};
  assign q = chain[19];
endmodule
