module clocks (
    input  clk,
    input  en,
    input  sel,
    output f,
    output g
);
  assign f = clk;
  reg hold;
  always @(negedge clk) hold <= en;
  assign g = clk & hold;
endmodule
