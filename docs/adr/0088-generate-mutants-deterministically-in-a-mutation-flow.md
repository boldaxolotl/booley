# Generate Mutants deterministically in a Mutation Flow

Status: accepted

## Context

LLM-proposed Mutants are not reproducible or comparable across runs, and cost
model tokens. So mutation testing is a Booley Flow, `booley flow mutation`, with
a rule-based generator, no model and no agent CLI.

## Decision

### Generation

- **Parser-backed rules.** pyslang parses Verilog and SystemVerilog in the
  Sandbox; VHDL is out of scope. Regex injection is rejected: it cannot tell an
  operator from a comment, nor give the source span a stable ID needs.
- **A fixed Mutation Operator table**, not configurable, so scores stay
  comparable: relational, equality, arithmetic, bitwise and logical swaps,
  condition negation or forcing, constant and reset-value changes, off-by-one
  selects, and deleted assignments or `case` items. The blocking/nonblocking
  swap is excluded: its Mutants are mostly equivalent or racy.
- **Forbidden sites:** no change may keep a loop from ending, nothing mutates
  inside an unbounded loop or a `case` label, and selects and deletions never
  touch port connections. Forcing a loop condition to false stays allowed.
- **Facts come from the Target's own elaboration** (tops, parameters, defines,
  includes); testbench files are context, never mutated. If the Target cannot
  elaborate whole, each scope file elaborates alone, and the run reports why
  and that Mutants may duplicate. Uninstantiated units use default parameters
  and keep width-dependent swaps.
- **Cheap equivalence drops only.** Equal-result `+`/`-` swaps are not
  generated. On Verilator, a Mutant whose generated C++ equals the baseline's
  or a kept Mutant's is dropped; a differing one never is. There is no SAT
  filter and there are no waivers: the pass threshold absorbs the rest.
- **A Mutant that does not build is replaced** in selection order, like an
  equivalent one. Replacement stops once build failures reach `--count`, and a
  run that keeps no Mutant is an error.

### Identity and selection

- A Mutant's ID hashes its operator, file, position in its design unit,
  original text and replacement, so edits elsewhere do not change it.
- Selection ranks candidates by a hash of (seed, Mutant ID) and takes one
  operator at a time. Seeded-RNG sampling by position was rejected: any added
  or removed candidate shifts every later pick.
- With `--count auto`, the count scales with the square root of source lines,
  bounded and capped by the Flow timeout.
- The default scope is the Target's own RTL, without testbench, vendored or
  generated files.
- Each result records scope file hashes, generator and pyslang versions, seed,
  count, and the Verilator version where used. The same inputs give the same
  Mutants only for one generator version, which changes with the operator table,
  site rules, ID recipe or selection rule. Target build options stay outside the
  identity.

### Verdicts

- By default 80 % of the scored Mutants must be detected, absorbing equivalent
  Mutants. An explicit `--min-detected` is never changed, and the report notes
  that survivors may be equivalent.
- Each test times out at a multiple of the baseline duration, with a floor and
  cap, as there is no cycle limit. A timeout counts as detected and is reported
  separately. An inconclusive verdict is an infrastructure error.

## Rejected alternatives

- **YosysHQ MCY / Yosys `mutate`:** it mutates the netlist, maps poorly to
  source lines, reshuffles after edits and duplicates Booley's runner.
- **AVL `avl-mutation-testing`:** position-based IDs renumber on any edit, and
  it owns a cocotb + Verilator flow while Booley supports more.
- **Keeping the LLM creator behind a flag:** two generators, one not
  reproducible. Generation is a pure function of its inputs, with no lock.
- **Per-Mutant waivers and a bounded SAT filter:** the 80 % threshold needs no
  new machinery.

## Consequences

- Mutation scores are reproducible and cost no model tokens. Specialist Source
  Isolation does not concern mutation testing: no LLM reads the sources.
