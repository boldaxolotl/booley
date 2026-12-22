// One case per structural finding the FPGA Flow traces (see README.md).
module ro_wrap #(parameter int N = 1) (input logic en, output logic o);
  (* keep = "true" *) wire a;
  assign a = (N == 1) ? ~(a & en) : ~(a | en);
  assign o = a;
endmodule
module ro_nand (input logic a, input logic b, output logic y);
  assign y = ~(a & b);
endmodule
module ro_inv (input logic a, output logic y);
  assign y = ~a;
endmodule
// A ring whose stages are separate instances, one in a generate block
module ring_ro (input logic en, output logic o);
  logic s0, s1, s2;
  (* keep_hierarchy = "yes" *) ro_nand u_nand (.a(s2), .b(en), .y(s0));
  (* keep_hierarchy = "yes" *) ro_inv u_inv0 (.a(s0), .y(s1));
  for (genvar i = 0; i < 1; i++) begin : g
    (* keep_hierarchy = "yes" *) ro_inv u_inv (.a(s1), .y(s2));
  end
  assign o = s0;
endmodule
module mid (input logic en, output logic o);
  ro_wrap u_ro (.en(en), .o(o));
endmodule
module al (input logic en, output logic o);
  wire a;
  assign a = ~(a & en);
  assign o = a;
endmodule
module al_attr (input logic en, output logic o);
  (* DONT_TOUCH = "yes", ALLOW_COMBINATORIAL_LOOPS = "TRUE" *) wire a;
  assign a = ~(a & en);
  assign o = a;
endmodule
module icg (input logic clk, input logic en, output logic gclk);
  logic en_l;
  always_latch if (!clk) en_l = en;
  assign gclk = clk & en_l;
endmodule
module prim_lat (input logic g, input logic d, output logic q);
  LDCE #(.INIT(1'b0)) u_ld (.Q(q), .CLR(1'b0), .D(d), .G(g), .GE(1'b1));
endmodule
module inc_a (input logic g, input logic d, output logic q);
`include "lat_body.svh"
endmodule
module inc_b (input logic g, input logic d, output logic q);
`include "lat_body.svh"
endmodule
module top (input logic clk, input logic en, input logic a, input logic b, input logic g,
            input logic d, output logic [16:0] o);
  ro_wrap u_ro0 (.en(en), .o(o[0]));
  ro_wrap #(.N(3)) u_ro1 (.en(en), .o(o[1]));
  mid u_mid (.en(en), .o(o[2]));
  wire t;
  assign t = ~(t & a);
  assign o[3] = t;
  wire xr, xf;
  ro_wrap u_ro2 (.en(xf), .o(xr));
  assign xf = ~(xr ^ b);
  assign o[4] = xr;
  al u_al (.en(en), .o(o[5]));
  al_attr u_aa (.en(en), .o(o[6]));
  icg u_icg (.clk(clk), .en(en), .gclk(o[7]));
  prim_lat u_pl (.g(g), .d(d), .q(o[8]));
  inc_a u_ia (.g(g), .d(d), .q(o[9]));
  inc_b u_ib (.g(g), .d(a), .q(o[10]));
  logic md0, md1;
  assign md0 = a;
  assign md0 = b;
  assign md1 = g;
  assign md1 = d;
  assign o[11] = md0;
  assign o[12] = md1;
  logic tl;
  always_latch if (en) tl = b;
  assign o[13] = tl;
  assign o[14] = 1'b0;
  ring_ro u_ring (.en(en), .o(o[15]));
  logic t0, t1;
  (* keep_hierarchy = "yes" *) ro_inv u_t0 (.a(t1), .y(t0));
  (* keep_hierarchy = "yes" *) ro_inv u_t1 (.a(t0), .y(t1));
  assign o[16] = t0;
endmodule
