- **Flows on the terminal.** `booley flow` prints one line for each step that
  succeeds and shows tool output only under a step that fails, times out or is
  stopped. The final verdict is colored. Synthesis no longer prints
  `STA_CONSTRAINT_CHECK:` lines, and its note on unconstrained paths gives the
  counts and the log path; the log still has the details.
- **Simulation and coverage.** Parallel simulation starts the Tests that took
  longest in recent runs first, so a regression ends sooner. Coverage runs store
  each raw database once and write no merged Verilator database. They check your
  sources before and after the build, so an edit made while tests simulate no
  longer discards the run.
