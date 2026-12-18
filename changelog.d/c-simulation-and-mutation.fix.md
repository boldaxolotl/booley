- **Simulation, coverage, and mutation.** Fixed coverage runs omitting Cycle
  Counts ([#3574](https://github.com/boldaxolotl/booley/issues/3574)), lingering
  child processes holding stdout open past timeouts/limits, macOS stall monitor
  leaving idle trace converters alive, early-stopped Cocotb traced runs losing
  passed Tests, parallel Simulation Record runs dropping briefly busy memory
  leases, Verilator rebuilding when make-job counts changed, `elapsed_s`
  excluding admission wait or reporting host uptime
  ([#6348](https://github.com/boldaxolotl/booley/issues/6348)), templated
  `run_cwd` isolation in `mutation`
  ([#6403](https://github.com/boldaxolotl/booley/issues/6403)), and stale
  templated run-directory cleanup
  ([#6404](https://github.com/boldaxolotl/booley/issues/6404)).
