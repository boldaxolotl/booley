// Plain Verilog that all three frontends read: 16 registers and an adder.
module plain (
    input wire clk,
    input wire [7:0] d0,
    input wire [7:0] d1,
    output reg [7:0] sum
);
  reg [7:0] a_q;
  always @(posedge clk) begin
    a_q <= d0;
    sum <= a_q + d1;
  end
endmodule
