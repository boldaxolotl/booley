// Top level of the kinds Targets. Its port connections hold one site (`~k`) and two
// connections that are never sites: a bare name and a bit-select.
module kinds_top (
    input  logic        [3:0] m,
    input  logic        [3:0] k,
    input  logic signed [3:0] s,
    input  logic        [2:0] nsel,
    input  logic              p,
    input  logic              c,
    output logic        [3:0] inv,
    output logic signed [3:0] neg,
    output logic              nz,
    output logic              par,
    output logic              nall,
    output logic              either,
    output logic signed [3:0] sra,
    output logic signed [5:0] ext,
    output logic        [1:0] mode,
    output logic        [7:0] cat,
    output logic        [7:0] dup,
    output logic        [3:0] masked,
    output logic        [3:0] seeded,
    output logic              tog
);
  kinds u_kinds (
      .m(m), .k(~k), .s(s), .n(nsel[1:0]), .p(p), .c(c),
      .inv(inv), .neg(neg), .nz(nz), .par(par), .nall(nall), .either(either),
      .sra(sra), .ext(ext), .mode(mode), .cat(cat), .dup(dup), .masked(masked),
      .seeded(seeded), .tog(tog)
  );
endmodule
