// Only registers: 64 in `area_big`, 4 in each of the four `area_small` instances.
module area_big (
    input  logic       clk,
    input  logic [7:0] d,
    output logic [7:0] q
);
  logic [7:0][7:0] pipe;
  always_ff @(posedge clk) begin
    pipe[0] <= d;
    for (int i = 1; i < 8; i++) pipe[i] <= pipe[i-1];
  end
  assign q = pipe[7];
endmodule

module area_small (
    input  logic       clk,
    input  logic [3:0] d,
    output logic [3:0] q
);
  always_ff @(posedge clk) q <= d;
endmodule

module area_top (
    input  logic        clk,
    input  logic [ 7:0] d,
    input  logic [15:0] s,
    output logic [ 7:0] q,
    output logic [15:0] r
);
  area_big u_big (.clk, .d, .q);
  for (genvar i = 0; i < 4; i++) begin : g_small
    area_small u_small (.clk, .d(s[4*i+:4]), .q(r[4*i+:4]));
  end
endmodule
