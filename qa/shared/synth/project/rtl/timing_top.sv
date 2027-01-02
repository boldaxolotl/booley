// The only logic between registers deeper than one gate is `product_q`'s multiplier.
module timing_top (
    input  logic        clk,
    input  logic [ 7:0] a,
    input  logic [ 7:0] b,
    input  logic        late,
    input  logic        free_in,
    output logic [15:0] product,
    output logic        late_q,
    output logic        free_out
);
  logic [7:0] a_q, b_q;
  logic [15:0] product_q;
  always_ff @(posedge clk) begin
    a_q <= a;
    b_q <= b;
    product_q <= a_q * b_q;
    product <= product_q;
    late_q <= ~late;
  end
  always_ff @(posedge clk) free_out <= free_in;
endmodule
