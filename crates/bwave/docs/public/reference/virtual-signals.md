# Virtual signals

Virtual signals are user-defined 1-bit boolean predicates
over existing signals and earlier virtual definitions. They
behave like query-scoped signals: you can `find` on
them, `sample` on them, plot them in `wave`, snapshot
them in `value`, measure with `distance`. They don't
persist into the store: each invocation re-evaluates
them, but the cost is negligible.

Defined via `--virtual "name = expr"` on a supported query
subcommand. Repeatable; definition order controls composition.

## Evaluation and row selection

Every definition is evaluated in declaration order, including
definitions used only as helpers by later Virtual Signals. On
the row-producing commands (`wave`, `value`, and `sample`),
`-s` selects rows from the combined set of stored and Virtual
Signal names. An unselected helper remains available to later
definitions without appearing in output.

With no `-s`, the implicit `*` selects every stored and Virtual
Signal row. Selected stored rows appear in store order, followed
by selected Virtual Signals in definition order. Overlapping
patterns do not duplicate rows.

Each Virtual Signal name must be unique and must not exactly
equal any stored signal's full hierarchical name, including an
alias. Equality is byte-for-byte and case-sensitive; pattern,
suffix, and shortened display-name overlap is not a collision.

## Scope: where `--virtual` works

Accepted on: `wave`, `find`, `sample`, `distance`,
and `value`.

Rejected on: `list`, `signal`, `diff`, `stats`, `stuck`,
and `build`. These commands reject `--virtual` during
argument parsing.

## Grammar

A Verilog-subset expression syntax:

```
expr := unary | binary | atom | '(' expr ')'

unary  := '~' expr     // bitwise not
        | '!' expr     // logical not

binary := expr op expr
   op  := '&' | '|' | '^'                  // bitwise
        | '&&' | '||'                      // logical
        | '==' | '!=' | '<' | '<=' | '>' | '>='   // comparison

atom := '*' signal_ref
      | verilog_literal
      | integer

signal_ref := name
            | name '[' index ']'
            | name '[' msb ':' lsb ']'
```

`*signame` references a stored signal (matching by suffix
or glob) or an earlier Virtual Signal definition (matching
its exact name; bare `earlier_name` also works).

## Bit slicing

Two forms inside `[ ]`:

- **Single index**: `*sig[N]`, the Nth bit (0-indexed,
  LSB first). Width: 1.
- **Range**: `*sig[M:N]`, bits M down to N (Verilog
  MSB:LSB convention; M >= N). Width: M-N+1.

### Unpacked-array fallback

A single-index `*sig[N]` first looks for a literal
signal named `sig[N]` (this is how Verilog VCD encodes
unpacked array entries: `mem[0]`, `mem[1]`, etc.). If no
such signal exists, it falls back to bit-slicing the
multi-bit signal `sig`.

Range syntax (`[M:N]`) always slices; it never falls back
to a literal name.

Examples:

- `*mem[3]`: if signal `mem[3]` exists (unpacked array),
  use it. Otherwise, bit 3 of multi-bit signal `mem`.
- `*data[15]`: bit 15 of signal `data`.
- `*data[15:8]`: bits 15:8 (upper byte) of `data`.

## Values

Values inside a definition are Verilog literals (`'d255`, `'hFF`,
`8'd255`), the same as on the command line. See
`reference/verilog-literals`.

## Comparisons

`==`, `!=`, `<`, `<=`, `>`, `>=` produce 1-bit results.

**Signal-to-signal comparisons require matching
widths**. `*sig_a == *sig_b` errors out if the two
signals are different widths; there is no implicit
zero-extension. Slice one side to match: `*sig_a ==
*sig_b[7:0]`.

A literal that needs more bits than the signal triggers a
warning; see `reference/verilog-literals`.

## Boolean operators

- `&` `|` `^` `~` and `&&` `||` `!` combine boolean
  atoms and always produce a 1-bit result.
- A bare multi-bit signal atom is true when non-zero.
- To compare multi-bit values, use a comparison or slice;
  Virtual Signals do not produce multi-bit results.

For a 1-bit handshake predicate, either works:

```
hsk = *valid & *ready          // bitwise (both 1-bit)
hsk = *valid && *ready         // logical (also 1-bit)
```

For multi-bit reductions, prefer comparisons:

```
nonzero = *data != 'd0          // 1 bit, clear semantics
nonzero = | *data               // (reduction or, NOT supported yet)
```

(Reduction operators are not in the grammar.)

## Parentheses

**Required to mix operators**. There is no operator
precedence beyond unary > binary; mixing two binary
operators without parens is a parse error.

```
// OK
v = (*a & *b) | *c
v = (*sig > 'd10) && (*sig < 'd20)

// PARSE ERROR
v = *a & *b | *c
```

## Worked examples

Handshake firing:

```bash
--virtual "hsk = *valid & *ready"
```

Counter above threshold:

```bash
--virtual "hi = *counter > 'd127"
```

A specific FSM state:

```bash
--virtual "in_recovery = *state == 'd5"
```

MSB of a wide bus:

```bash
--virtual "sign = *data[31]"
```

Multi-bit equality with a literal:

```bash
--virtual "match_magic = *header == 32'hDEADBEEF"
```

Equality between two same-width signals:

```bash
--virtual "echoed = *out_data == *in_data"
```

Slice equality:

```bash
--virtual "page_hit = *addr[12:0] == 13'h0C1C"
```

Composite predicate (note parens):

```bash
--virtual "stall = (*valid & ~*ready) | *busy"
```

Using a virtual signal in another query:

```bash
bwave find sim.fst \
    --virtual "hsk = *valid & *ready" \
    hsk 'h1 --first
```

Composing an earlier Virtual Signal into a later definition:

```bash
bwave find sim.fst \
    --virtual "hsk = *valid & *ready" \
    --virtual "gated_hsk = *hsk & *rstn" \
    gated_hsk "'h1" --first
```

## Errors

Every Virtual Signal definition is parsed and resolved when
the query starts. If any definition fails (unknown signal,
width mismatch, syntax error), B-Wave prints an error to
stderr and exits immediately with code 2 before emitting
query results.

Common failure modes:

- **`virtual signal name 'tb.rstn' conflicts with stored
  signal 'tb.rstn'`**: rename the Virtual Signal; it cannot
  reuse a stored signal's full name.
- **`virtual signal name 'helper' is defined more than
  once`**: give each definition a unique name.
- **`virtual 'v': no signal matches '*foo'`**: typo, scope
  mismatch, forward reference to a later Virtual Signal, or
  an unprefixed literal such as `FF` (write `'hFF`). Verify
  stored signals with `bwave list -s "*foo*"`.
- **`virtual 'v': width mismatch: LHS 'tb.a' is 8-bit,
  RHS 'tb.b' is 16-bit`**: slice one side:
  `*a == *b[7:0]`.
- **`expected signal, got end of expression`**: incomplete
  expression (such as a trailing `&` or `|`).
- **`cannot mix operators without parentheses (e.g. use
  (*a & *b) | *c)`**: add parentheses when mixing different
  binary operators.
