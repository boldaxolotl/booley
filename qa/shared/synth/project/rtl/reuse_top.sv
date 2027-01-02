// 8 registers per tap; LOGIC_TAPS, the header and the define each set a part of TAPS.
module reuse_top #(
    parameter int unsigned LOGIC_TAPS = 2
) (
    input  logic       clk,
    input  logic [7:0] d,
    output logic [7:0] q
);
  `include "reuse_defs.svh"
  localparam int unsigned TAPS = LOGIC_TAPS + HEADER_TAPS + `DEFINE_TAPS;
  logic [TAPS-1:0][7:0] taps;
  always_ff @(posedge clk) begin
    taps[0] <= d;
    for (int unsigned i = 1; i < TAPS; i++) taps[i] <= taps[i-1] + 8'd1;
  end
  assign q = taps[TAPS-1];
endmodule
