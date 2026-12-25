- Improved Waveform Viewer pan, zoom, cursor, and drag responsiveness by
  projecting cached waveform segments onto the new viewport immediately on
  animation frames, batching Canvas2D strokes and dense hatches, updating
  sidebar and readout DOM nodes in place, and fast-pathing JSON parsing when
  timestamps fit in safe JavaScript integers.
