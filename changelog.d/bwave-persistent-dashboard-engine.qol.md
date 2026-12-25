- Added a persistent `bwave serve` worker pool for the Dashboard's Waveform
  Viewer routes, keeping open FST hierarchies, lookup maps, and bounded
  packed signal streams warm across consecutive pan, zoom, cursor, and jump
  requests while automatically falling back when a binary lacks `serve`.
