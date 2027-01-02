module clocks (
    input  clk,
    input  en,
    input  sel,
    output f,
    output g
);
  assign f = clk;
  assign g = sel ? clk : ~clk;
endmodule
