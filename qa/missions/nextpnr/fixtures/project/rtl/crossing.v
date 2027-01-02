// One register-to-register path from clock f to clock g, through a multiplier.
// Each clocks_*.v file defines a module clocks that makes f and g from clk.
// Without (* keep *), Yosys renames the nets and no constraint can name them.
module top (
    input clk,
    input en,
    input sel,
    input [3:0] i,
    output reg z
);
  (* keep *) wire f, g;
  clocks u_clocks (
      .clk(clk),
      .en (en),
      .sel(sel),
      .f  (f),
      .g  (g)
  );
  reg [31:0] s;
  always @(posedge f) s <= {s[27:0], i};
  always @(posedge g) z <= ^(s[15:0] * s[31:16]);
endmodule
