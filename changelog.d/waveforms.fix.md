- **B-Wave stores.** Fixed `bwave build` dropping value changes when a VCD writes
  one signal in both scalar and vector form, such as `b1 !` then `0!`
  ([#8090](https://github.com/boldaxolotl/booley/issues/8090)). Fixed stores that
  other FST readers read with missing values or wrong times, or could not open
  ([#8092](https://github.com/boldaxolotl/booley/issues/8092)). Rebuild an
  existing store to get both fixes. `bwave find --first`, `--last`, `--before`
  and `--after` now return the earliest or latest match across all matched
  signals ([#8258](https://github.com/boldaxolotl/booley/issues/8258)).
- **Waveform Viewer.** Fixed overlapping time-ruler labels, and dragging the
  Cursor by its line or triangle panning or zooming instead of moving it.
