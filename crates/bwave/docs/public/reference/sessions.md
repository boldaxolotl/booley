# Sessions

A session is a name, `@<alias>`, that points at a registered trace, so
queries need no file path.

## Using a session

The alias comes **before** the subcommand:

```bash
bwave @dut list -s "*state*"
bwave @dut value --at 500 -s "tb.dut.*"
bwave list                 # no alias: the default session
```

An alias is only resolved in that first position. `gui` and
`markers` are wrapper commands and take the alias after their name, for
example `bwave markers @dut set err_start 1234`.

## Where sessions come from

- A traced `booley flow sim` run registers each traced Target as
  `@<target>`, and the last one as the default session.
- `bwave register FILE --as ALIAS` registers a store by hand. A `.vcd` file
  needs `--build`, which builds the `.fst` store beside it first. The
  `bwave` installed with Booley also takes a sim directory and builds its
  `trace.vcd` for you.

Each checkout, main or worktree, keeps its own sessions, and a new worktree
starts with none. Outside a Project, sessions live in the temporary
directory. The user-facing details are in the Sim Flow docs
(`FLOW-SIM.md`).

Markers set with `bwave markers` are stored per session; see
`reference/markers`.
