- **Job scheduling and OOM handling.** Queued Jobs run FIFO within each priority
  tier so smaller later Jobs do not starve an earlier large Job. OOM-killed Jobs
  fail on the first kill with limit and remedy details instead of retrying
  immediately, and reserve at least 1.5x the killed peak next run. Jobs whose
  checkout or Booley Directory disappears stop within seconds, Ctrl-C stops
  running simulation tools before exiting, and Dashboard handles use
  `J-MEAS<n>` (`measure`) and `J-MUT<n>` (`mutation`).
