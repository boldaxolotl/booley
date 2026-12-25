- Sped up one-shot `bwave window`, `bwave seek`, and trace metadata decoding
  by streaming raw FST values directly into the thinner/seeker, skipping unused
  scope-tree builds and clock/reset probes on window and seek runs, resolving
  exact signal names in a single pass, and avoiding repeated JSON parses of
  full signal listings.
