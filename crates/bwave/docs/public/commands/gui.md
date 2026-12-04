# gui

`bwave gui` prints a Waveform Viewer URL served by the Sandbox's Dashboard.
Open that URL with T3 Code's `preview_open` when that MCP tool is offered.
Otherwise, give the engineer the link and say it opens only in
T3 Code's preview panel, because the server listens on the Sandbox's loopback
and the host's browser cannot reach it. To change a view,
repeat the full selection.

`gui` is a command of the Booley wrapper, not of the native binary. Run
`bwave gui --help` for the full flag list.

## Target resolution

`@ALIAS` uses a registered session, an explicit `.fst` or `.vcd` path is used
as-is, a sim directory resolves like `register`, and omitting the target uses
the latest registered trace.

## Composing views

- Omitting `--signals` and `--group` builds a default view of top-level signals.
- `--signals GLOB[%RADIX][@COLOR]` and `--group NAME=GLOB[%RADIX][@COLOR]`
  compose scoped, grouped views (`%b`, `%h`, `%d`; `@red`, `@blue`, `@green`).
- The trace's clock is included automatically unless `--no-clock` is passed.
- `--time START:END` and `--cursor T` take the same time tokens and session
  markers as `query -t` and require `--signals` or `--group`.
- Combined expansion is capped by `--max-signals` and a 256-row ceiling.

To read values directly, use `signal` / `find` / `value` / `stats` / `wave`.
