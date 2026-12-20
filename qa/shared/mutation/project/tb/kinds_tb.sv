// Testbench for the kinds Targets (Icarus and Verilator). `+test=full` sweeps every
// input of `kinds_top` and checks each output against a reference written here.
module kinds_tb;
  logic        [3:0] m = 0, k = 0;
  logic signed [3:0] s = 0;
  logic        [2:0] nsel = 0;
  logic              p = 0, c = 0;
  wire         [3:0] inv, masked, seeded;
  wire signed  [3:0] neg, sra;
  wire signed  [5:0] ext;
  wire         [1:0] mode;
  wire         [7:0] cat, dup;
  wire               nz, par, nall, either, tog;
  string test_name;

  kinds_top dut (
      .m(m), .k(k), .s(s), .nsel(nsel), .p(p), .c(c),
      .inv(inv), .neg(neg), .nz(nz), .par(par), .nall(nall), .either(either),
      .sra(sra), .ext(ext), .mode(mode), .cat(cat), .dup(dup), .masked(masked),
      .seeded(seeded), .tog(tog)
  );

  // Report one mismatch and stop with a non-zero exit code.
  task automatic check(input bit ok, input string what);
    if (!ok) begin
      $display("[SIM_RESULT] FAILED");
      $fatal(1, "mismatch: %s", what);
    end
  endtask

  initial begin
    if (!$value$plusargs("test=%s", test_name)) test_name = "full";
    // `m` and `k` feed the unary, reduction, cast, concatenation and mask outputs.
    for (int i = 0; i < 256; i++) begin
      {m, k} = 8'(i);
      #1;
      check(inv === ~m, "inv");
      check(nz === (m == 4'd0), "nz");
      check(par === ^m, "par");
      check(nall === (m != 4'hF), "nall");
      check(ext === {{2{m[3]}}, m}, "ext");
      check(cat === {m, ~k}, "cat");
      check(dup === {m, m}, "dup");
      check(masked === m, "masked");
      check(mode === 2'd2, "mode");
      check(seeded === 4'd6, "seeded");
    end
    // `s` and `nsel` feed the negation and the arithmetic shift; `nsel[2]` must not matter.
    for (int i = 0; i < 128; i++) begin
      {nsel, s} = 7'(i);
      #1;
      check(neg === 4'(-s), "neg");
      check(sra === (s >>> nsel[1:0]), "sra");
    end
    for (int i = 0; i < 4; i++) begin
      {p, c} = 2'(i);
      #1;
      check(either === (p | c), "either");
      check(tog === (p ^ c), "tog");
    end
    $display("[SIM_RESULT] PASSED");
    $finish;
  end
endmodule
