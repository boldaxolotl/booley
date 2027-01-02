module clocks (
    input  clk,
    input  en,
    input  sel,
    output f,
    output g
);
  assign f = clk;
  reg half;
  always @(posedge clk) half <= ~half;
  assign g = half;
endmodule
