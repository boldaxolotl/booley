# gui

`bwave gui` prints a Waveform Viewer URL served by the Sandbox's Dashboard.
Open the URL in Booley UI's preview panel; it is served inside the Sandbox and
cannot open in a host browser tab. To change what is shown, repeat the full
selection.

The native binary hands `gui` and its arguments to Booley's Waveform Viewer
helper, so `gui` needs Booley installed. Run `bwave gui --help` for the full
flag list.

## Target resolution

`@ALIAS` uses a registered session, an explicit `.fst` path is used directly,
an explicit `.vcd` path is converted to a cached `.fst` store, a sim directory
resolves like `register`, and omitting the target uses the latest registered
trace.

## Composing views

- Omitting `--signals` and `--group` builds a default view of top-level signals.
- `--signals GLOB[%RADIX][@COLOR]` and `--group NAME=GLOB[%RADIX][@COLOR]`
  compose scoped, grouped views (`%b`, `%h`, `%d`; `@red`, `@blue`, `@green`).
- The trace's clock is included automatically unless `--no-clock` is passed.
- `--time START:END` and `--cursor T` take the same time tokens and session
  markers as `query -t` and require `--signals` or `--group`.
- Combined expansion is capped by `--max-signals` and a 256-row ceiling.

To read values directly, use `signal` / `find` / `value` / `stats` / `wave`.
