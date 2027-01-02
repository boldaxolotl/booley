// One intended structure per module; waivers match `waived_*` only; `multi_top`'s matches nothing.
module waived_latch (input logic en, input logic d, output logic q);
  always_latch if (en) q = d;
endmodule

module unwaived_latch (input logic en, input logic d, output logic q);
  always_latch if (en) q = d;
endmodule

module waived_loop (input logic en, output logic y);
  assign y = ~(y & en);
endmodule

module unwaived_loop (input logic en, output logic y);
  assign y = ~(y & en);
endmodule

module waived_top (input logic en, input logic d, output logic q, output logic y);
  waived_latch u_latch (.en, .d, .q);
  waived_loop u_loop (.en, .y);
endmodule

module latch_top (input logic en, input logic d, output logic q);
  unwaived_latch u_latch (.en, .d, .q);
endmodule

module loop_top (input logic en, output logic y);
  unwaived_loop u_loop (.en, .y);
endmodule

module multi_top (input logic a, input logic b, output logic y);
  assign y = a;
  assign y = b;
endmodule
