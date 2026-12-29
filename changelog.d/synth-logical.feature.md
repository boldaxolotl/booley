- **Fast area estimates.** `booley flow synth --synth-mode logical` runs one
  Yosys pass on a physical Target when you only want area. The next physical run
  still reuses its OpenROAD results
  ([#7699](https://github.com/boldaxolotl/booley/issues/7699)).
- **Area by module.** A synthesis run with `--no-flatten` lists up to 10 modules
  with the most area below its result row
  ([#7702](https://github.com/boldaxolotl/booley/issues/7702)).
