# Draw scoped waveform views from B-Wave data in the preview panel

Status: accepted (2026-12-02)

Decided in [#4373](https://github.com/boldaxolotl/booley/issues/4373), after
[#4358](https://github.com/boldaxolotl/booley/issues/4358) required a
[Waveform Viewer](../../crates/bwave/GLOSSARY.md) once T3 Code is Booley's
user interface.

## Context

A Developer Agent runs `bwave gui` to show an engineer what it found: chosen
signals, groups, radix, colors, a time range and markers. That needs a
Waveform Viewer where the engineer works. T3 Code's preview panel already
shows the Booley Dashboard, a page served in the Sandbox
([ADR 0093](0093-show-jobs-per-worktree-in-the-t3-code-preview-panel.md)).
A [Trace Artifact](../GLOSSARY.md) can be gigabytes, too large to load into
a browser.

## Decision

- **Booley draws the page.** The Dashboard's server also serves a Waveform
  Viewer page, shown in the preview panel. No third-party viewer is bundled,
  so none needs patching, pinning or license redistribution.
- **One data source.** The page draws only what B-Wave returns: the signal
  changes in one time window, thinned to the drawing width. The browser
  never parses a trace, so a large trace draws without loading it, and the
  page shows the same values as the Developer Agent's text queries.
- **URL-addressed views.** The URL carries the trace and the whole selection,
  so a link reopens the same view and nothing has to find an open window.
  Only when that URL would be too long does it name a stored view record
  instead. The record lives as long as its trace, so a link keeps working
  while the trace exists.
- **The Developer Agent opens the view.** `bwave gui` prints the view's
  URL. The agent opens it with T3 Code's `preview_open` when its client
  offers that MCP tool, and otherwise gives the engineer the link: `bwave`
  cannot reach the preview panel, and the agent can.
- **One call, one view.** `--append` is dropped: each `bwave gui` call
  yields one complete view, so its URL alone says what the page shows.
- **Result cards may link a view**, so an engineer can reopen a run's
  waveform from its result while the trace exists. The link is one of those
  a Booley Flow declares for its card (ADR 0093).
- **Behind the `waveform-view` Feature Flag**
  ([ADR 0095](0095-gate-major-features-behind-feature-flags.md)). The flag
  is deleted once scoped views, zoom, pan and a cursor work. Adding a signal
  from the trace's hierarchy in the page follows after: the flag waits for
  what an engineer needs to read the view an agent chose, and a missing row
  can still come from the agent.

## Considered options

- **An MCP App card in the thread** as the way to open a view: a card is
  narrow and scrolls away with the thread. An MCP tool's result may still
  carry one, as ADR 0093's optional extra.
- **A T3 Code script button**: its command is fixed text, so it cannot carry
  the selection the Developer Agent chose, and the engineer has to press
  it.
- **Keeping `--append` as caller history**, adding to the last view this
  caller made: the same command would show different views, from hidden
  state.
- **Keeping `--append` as a live edit** of the open page's selection: it
  needs a channel from `bwave` to an open page, which URL views avoid.
- **VaporView in openvscode-server**: keeps the VS Code stack and a patched
  bundle under the GPL.
- **Surfer's web build or another third-party web viewer**: a young
  dependency, and Booley would still write the scoped-view control.
- **A viewer installed on the host, driven from the Sandbox**: every
  engineer installs one, on every OS.
- **GTKWave over Broadway or noVNC**: clunky interaction.

## Consequences

- Selector resolution (globs, the signal cap, time tokens, markers) stays in
  `bwave gui` and is tested without a browser.
- The page draws exactly the selection it is given, so `bwave gui` never
  reads a viewer's state back to check it.
