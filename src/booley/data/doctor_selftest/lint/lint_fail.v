// Known-bad input for deep Doctor's lint fail-path self-test: the missing
// semicolon is a syntax error that Verilator and Verible both reject.
module booley_lint_fail (
  input  wire clk,
  output reg  q
);
  always @(posedge clk)
    q <= ~q
endmodule
