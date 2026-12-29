- **Synth Waivers.** A `comb_loop` waiver now accepts a loop that runs through
  several instances inside the waived module, such as a ring oscillator built from
  separate stages ([#8292](https://github.com/boldaxolotl/booley/issues/8292)).
- **Baselines.** `--baseline` for `synth` and `fpga` again reuses a matching stored
  Measurement Run, including one with latches or loops, and works when `GIT_DIR`
  names another repository. `candidate:` and `baseline:` labels appear only in
  runs with `--baseline`.
- **Coverage memory.** Fixed a coverage run holding the whole Memory Budget, with
  every other Job waiting behind it, until some coverage run in the Project had
  merged its coverage ([#8020](https://github.com/boldaxolotl/booley/issues/8020)).
- **Live progress.** Fixed flicker in the progress of `booley flow` on a terminal.
