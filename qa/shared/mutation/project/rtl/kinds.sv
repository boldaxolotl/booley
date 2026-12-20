// One site per Mutant kind that #3626 and #3635 added inside the six operators:
// unary removal, reduction swap, operand drop, shift signedness, sign cast, enum
// member, concatenation swap, and module-level variable initializer. `full` checks
// every output exhaustively, so each Mutant is detected except the drop of `MASK`,
// which is equivalent.
module kinds (
    input  logic        [3:0] m,
    input  logic        [3:0] k,
    input  logic signed [3:0] s,
    input  logic        [1:0] n,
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
  typedef enum logic [1:0] {IDLE, RUN, DONE} state_t;
  localparam logic [3:0] MASK = 4'hF;
  logic [3:0] seed = 4'd6;

  assign inv = ~m;
  assign neg = -s;
  assign nz = !m;
  assign par = ^m;
  assign nall = ~&m;
  assign either = p || c;
  assign sra = s >>> n;
  assign ext = $signed(m);
  assign mode = DONE;
  assign cat = {m, k};
  // Equal neighbours: no concatenation swap.
  assign dup = {m, m};
  // Dropping `MASK` leaves `m & 4'hF`, which is `m`: Verilator folds both to the
  // same C++, so a Verilator Target drops that Mutant as equivalent.
  assign masked = m & MASK;
  assign seeded = seed;
  // One bit wide, `p + c` equals `p - c`: no `+` -> `-` swap.
  assign tog = p + c;
endmodule
