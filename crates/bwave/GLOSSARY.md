# B-Wave glossary

This is the canonical vocabulary for B-Wave, for contributors and agents
working on Booley's waveform queries and viewing. Shared Booley concepts such as
**Trace Artifact** and **EDA tool** are defined in the
[shared glossary](../../docs/GLOSSARY.md); detailed commands and behavior belong
in the [B-Wave documentation](docs/public/intro.md).

## Language

**B-Wave**:
The agent-facing query surface for RTL waveform stores. B-Wave owns store
structure inspection, native-reader queryability proof, VCD-to-FST conversion,
explicit-root discovery, and the B-Wave side of FIFO streaming. Simulation owns
attempt freshness and publication of successful waveform evidence as a shared
Trace Artifact.
_Avoid_: waveform viewer, VCD parser, `.bwave` format

**Virtual Signal**:
A named boolean predicate over existing waveform signals.
_Avoid_: computed signal, derived signal, expression

**Marker**:
A named time annotation associated with a waveform.
_Avoid_: bookmark, event, signal

**Waveform Viewer**:
The human-facing GUI for visually exploring a Trace Artifact, distinct from B-Wave's agent-facing query surface.
_Avoid_: waveform renderer, waveform GUI, wave window, B-Wave display

**Cursor**:
The one time in a Waveform Viewer view whose signal values the Value column
shows, carried with the view. Distinct from a **Marker**, which names a time.
_Avoid_: primary cursor, time cursor, playhead

**Bracket**:
The highlighted tick interval a Developer Agent sets on a Waveform Viewer view
to point the engineer at a span of time. Distinct from the view's time window,
the span the viewer draws.
_Avoid_: highlight, region, selection
