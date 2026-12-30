# RTL Style Guide

Single source of truth for coding standards. Used by Reviewer Specialists and Developer Agents.

Project-specific overlays may be supplied by the caller or change-request context.

## 1. Comments

| Rule | Severity |
|------|----------|
| Comments must not contradict code — wrong comment is worse than none | MAJOR |
| Explain *why*, not *what* — no `// increment counter` above `cnt <= cnt + 1` | MINOR |
| No style-choice comments (e.g., "using wire instead of macro for safety") — only comment on functionality | MINOR |
| No stale references to removed signals, modules, or behaviors | MINOR |
| Complex logic, FSM transitions, non-obvious bit manipulation must have comments | MINOR |

## 2. Naming & Magic Numbers

| Rule | Severity |
|------|----------|
| No single-letter signals (except `i`, `j`, `k`), no generic names (`data`, `result`, `temp`) — use domain terms | MINOR |
| Consistent naming within a module — no mixing naming styles for the same kind of signal | MINOR |
| A parameter, signal, or port name must say what it holds or sizes — a width parameter names the quantity it sizes (`PKT_CNT_W` for a packet-counter width, not `TOTAL_W`; `BYTE_IDX_W`, not `IDX_W`), and a port names its content (`pkt_cnt_o`, not `total_o`). Flag any name a reader cannot map to its content without reading the logic | MINOR |
| Scope names to their block — a parent module must not reuse a submodule's block-local name unprefixed for its own constant or signal (a top-level `localparam WIDTH` mirroring submodule `fifo`'s `WIDTH` becomes `FIFO_WIDTH`). Bare `WIDTH`, `DEPTH`, `IDX_W` are fine only inside the block they describe | MINOR |
| No magic numbers — derive constants from existing parameters | MINOR |
| No redundant localparams that duplicate package constants | MINOR |

## 3. Ifdef & Conditional Compilation

| Rule | Severity |
|------|----------|
| No near-identical `ifdef` paths differing only in names/widths/constants — consolidate via parameterization or runtime muxing | MINOR |

## 4. Arithmetic & Synthesis Cost

| Rule | Severity |
|------|----------|
| No `/`, `%`, or `*` with a non-constant operand unless a real divider/multiplier is intended — these infer dividers/multipliers on the critical path and cost area. When an operand is a power of two or compile-time constant, use a shift / mask / shift-add instead (`x >> k`, `x & (2**k-1)`, `(x<<k) ± x`). DSP-mapped multiply is only for deliberate multiplier datapaths (e.g. modular-mul), never index/offset/counter math | MAJOR |

## 5. Port Connections & Empty Lines

| Rule | Severity |
|------|----------|
| Connect every instance port to a named signal, not to an expression. Allowed: a named signal, an unconnected port, a literal, a parameter, a struct or interface member, and a select whose index is constant or a genvar (`data[i*8 +: 8]` with genvar `i` is constant at elaboration). Flag operators, conditionals, concatenations (even of plain named signals), replications, function calls, and selects with a runtime index. Instead, assign the value to a named signal and connect that signal | MINOR |
| Put an empty line before and after every always block (`always`, `always_ff`, `always_comb`, `always_latch`), module instance, and generate block (`for`, `if`, or `case`, with or without the `generate` keyword). A comment directly above a block belongs to it, so the empty line goes above the comment. None is needed between a block and the boundary that encloses it (`begin`/`end`, `module`/`endmodule`, or `generate`/`endgenerate`), or next to a conditional-compilation directive such as `ifdef`. The branches of one `if`/`else` or `case` generate construct count as one block | MINOR |
